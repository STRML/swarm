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
    /// Runs a child off the caller's thread and stops it on timeout or task cancellation.
    /// Output goes to scratch files, so a grandchild holding the descriptors cannot stall the read.
    /// The files are owner-only: a login-shell capture writes the whole environment through them.
    static func run(
        executable: String,
        arguments: [String],
        environment: [String: String],
        timeout: TimeInterval
    ) async -> ProcessResult {
        let fm = FileManager.default
        let scratch = fm.temporaryDirectory.appendingPathComponent("headroom-run-\(UUID().uuidString)")
        let outURL = scratch.appendingPathComponent("stdout")
        let errURL = scratch.appendingPathComponent("stderr")
        defer { try? fm.removeItem(at: scratch) }

        let child: Child
        do {
            try fm.createDirectory(
                at: scratch,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            child = try Child(
                executable: executable,
                arguments: arguments,
                environment: environment,
                stdout: outURL,
                stderr: errURL
            )
        } catch {
            return ProcessResult(ending: .launchFailed(error.localizedDescription), stdout: "", stderr: "")
        }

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

        return ProcessResult(
            ending: ending,
            stdout: (try? String(decoding: Data(contentsOf: outURL), as: UTF8.self)) ?? "",
            stderr: (try? String(decoding: Data(contentsOf: errURL), as: UTF8.self)) ?? ""
        )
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
            stdout: URL,
            stderr: URL
        ) throws {
            for url in [stdout, stderr] {
                guard FileManager.default.createFile(
                    atPath: url.path,
                    contents: nil,
                    attributes: [.posixPermissions: 0o600]
                ) else { throw CocoaError(.fileWriteUnknown) }
            }
            process.executableURL = URL(fileURLWithPath: executable)
            process.arguments = arguments
            process.environment = environment
            process.currentDirectoryURL = FileManager.default.temporaryDirectory
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = try FileHandle(forWritingTo: stdout)
            process.standardError = try FileHandle(forWritingTo: stderr)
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
