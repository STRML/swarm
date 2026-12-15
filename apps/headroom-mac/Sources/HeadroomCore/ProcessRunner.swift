import Darwin
import Foundation

struct ProcessResult: Sendable {
    enum Ending: Sendable, Equatable {
        case exited(Int32)
        case timedOut
        case cancelled
        case launchFailed(String)
    }

    let ending: Ending
    let stdout: String
    let stderr: String
}

enum ProcessRunner {
    static let defaultMaxOutputBytes = 4 * 1024 * 1024

    /// Runs a child off the caller's thread and stops it on timeout or task cancellation.
    /// Output goes to unlinked owner-only fds, so a grandchild holding descriptors cannot stall the read
    /// and no directory entries ever remain on disk while secrets are written or on early termination.
    static func run(
        executable: String,
        arguments: [String],
        environment: [String: String],
        timeout: TimeInterval,
        maxOutputBytes: Int = defaultMaxOutputBytes,
        temporaryDirectory: URL = FileManager.default.temporaryDirectory
    ) async -> ProcessResult {
        let outHandle: FileHandle
        let errHandle: FileHandle
        do {
            (outHandle, errHandle) = try makeUnlinkedPair(in: temporaryDirectory)
        } catch {
            return ProcessResult(ending: .launchFailed(error.localizedDescription), stdout: "", stderr: "")
        }

        let child = Child(
            executable: executable,
            arguments: arguments,
            environment: environment,
            stdout: outHandle,
            stderr: errHandle
        )

        let ending = await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<ProcessResult.Ending, Never>) in
                child.launch { continuation.resume(returning: $0) }
                DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                    child.stop(because: .timedOut)
                }
            }
        } onCancel: {
            child.stop(because: .cancelled)
        }

        let stdout = readBounded(fd: outHandle.fileDescriptor, maxBytes: maxOutputBytes)
        let stderr = readBounded(fd: errHandle.fileDescriptor, maxBytes: maxOutputBytes)
        return ProcessResult(ending: ending, stdout: stdout, stderr: stderr)
    }

    /// Creates two 0o600 files inside a 0o700 `mkdtemp` directory and immediately unlinks both files
    /// plus the directory before returning the open descriptors.
    private static func makeUnlinkedPair(in directory: URL) throws -> (FileHandle, FileHandle) {
        let base = directory.path
        let template = base.hasSuffix("/") ? "\(base)headroom-run-XXXXXX" : "\(base)/headroom-run-XXXXXX"
        var buffer = Array(template.utf8CString)
        let created = buffer.withUnsafeMutableBufferPointer { ptr -> Bool in
            guard let baseAddress = ptr.baseAddress else { return false }
            return mkdtemp(baseAddress) != nil
        }
        guard created else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        let dirPath = String(
            decoding: buffer.prefix { $0 != 0 }.map(UInt8.init(bitPattern:)),
            as: UTF8.self
        )
        defer { _ = rmdir(dirPath) }

        let outPath = "\(dirPath)/stdout"
        let errPath = "\(dirPath)/stderr"
        let outFD = open(outPath, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard outFD >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        _ = unlink(outPath)

        let errFD = open(errPath, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard errFD >= 0 else {
            let saved = errno
            _ = close(outFD)
            throw POSIXError(POSIXErrorCode(rawValue: saved) ?? .EIO)
        }
        _ = unlink(errPath)

        return (
            FileHandle(fileDescriptor: outFD, closeOnDealloc: true),
            FileHandle(fileDescriptor: errFD, closeOnDealloc: true)
        )
    }

    private static func readBounded(fd: Int32, maxBytes: Int) -> String {
        guard maxBytes > 0 else { return "" }
        var data = Data()
        var offset: off_t = 0
        var chunk = [UInt8](repeating: 0, count: min(65_536, maxBytes))
        while data.count < maxBytes {
            let want = min(chunk.count, maxBytes - data.count)
            let count = chunk.withUnsafeMutableBytes { buf in
                Darwin.pread(fd, buf.baseAddress, want, offset)
            }
            if count > 0 {
                data.append(chunk, count: count)
                offset += off_t(count)
            } else if count < 0 && errno == EINTR {
                continue
            } else {
                break
            }
        }
        return String(decoding: data, as: UTF8.self)
    }

    /// `Process` is not Sendable; every touch of it happens under the lock.
    private final class Child: @unchecked Sendable {
        private static let killGraceSeconds: TimeInterval = 2

        private let lock = NSLock()
        private let process = Process()
        private var launched = false
        private var stopReason: ProcessResult.Ending?

        init(
            executable: String,
            arguments: [String],
            environment: [String: String],
            stdout: FileHandle,
            stderr: FileHandle
        ) {
            process.executableURL = URL(fileURLWithPath: executable)
            process.arguments = arguments
            process.environment = environment
            process.currentDirectoryURL = FileManager.default.temporaryDirectory
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = stdout
            process.standardError = stderr
        }

        func launch(onEnd: @escaping @Sendable (ProcessResult.Ending) -> Void) {
            lock.withLock {
                process.terminationHandler = { [self] finished in
                    onEnd(lock.withLock { stopReason } ?? .exited(finished.terminationStatus))
                }
                do {
                    try process.run()
                } catch {
                    process.terminationHandler = nil
                    onEnd(.launchFailed(error.localizedDescription))
                    return
                }
                launched = true
                if stopReason != nil { terminate() }
            }
        }

        func stop(because reason: ProcessResult.Ending) {
            lock.withLock {
                guard stopReason == nil, !launched || process.isRunning else { return }
                stopReason = reason
                if launched { terminate() }
            }
        }

        private func terminate() {
            process.terminate()
            let pid = process.processIdentifier
            DispatchQueue.global().asyncAfter(deadline: .now() + Self.killGraceSeconds) { [self] in
                lock.withLock {
                    if process.isRunning { kill(pid, SIGKILL) }
                }
            }
        }
    }
}
