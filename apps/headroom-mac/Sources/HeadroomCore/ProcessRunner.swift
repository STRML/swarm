import Darwin
import Foundation

struct ProcessResult: Sendable {
    enum Ending: Sendable, Equatable {
        /// The child's exit status, or `128 + signal` when a signal ended it.
        case exited(Int32)
        case timedOut
        case cancelled
        case launchFailed(String)
    }

    let ending: Ending
    let stdout: String
    let stderr: String
    /// True when the child wrote more stdout than the cap, so `stdout` is only a prefix.
    var stdoutTruncated = false
}

enum ProcessRunner {
    static let defaultMaxOutputBytes = 4 * 1024 * 1024

    /// Runs a child off the caller's thread, in its own process group, and stops the whole group on
    /// timeout or task cancellation. Output goes to unlinked owner-only fds, so a grandchild holding
    /// descriptors cannot stall the read and no directory entries remain on disk.
    static func run(
        executable: String,
        arguments: [String],
        environment: [String: String],
        timeout: TimeInterval,
        workingDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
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
            workingDirectory: workingDirectory.path,
            stdout: outHandle.fileDescriptor,
            stderr: errHandle.fileDescriptor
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
        return ProcessResult(
            ending: ending,
            stdout: stdout.text,
            stderr: stderr.text,
            stdoutTruncated: stdout.truncated
        )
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
        let outFD = open(outPath, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard outFD >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        _ = unlink(outPath)

        let errFD = open(errPath, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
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

    /// Reads one byte past the cap so an overflow is reported instead of passing as the whole output.
    private static func readBounded(fd: Int32, maxBytes: Int) -> (text: String, truncated: Bool) {
        guard maxBytes > 0 else { return ("", false) }
        let limit = maxBytes + 1
        var data = Data()
        var offset: off_t = 0
        var chunk = [UInt8](repeating: 0, count: min(65_536, limit))
        while data.count < limit {
            let want = min(chunk.count, limit - data.count)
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
        return (String(decoding: data.prefix(maxBytes), as: UTF8.self), data.count > maxBytes)
    }

    /// One spawned child, the leader of its own process group. All state is touched under the lock.
    private final class Child: @unchecked Sendable {
        private static let killGraceSeconds: TimeInterval = 2

        private let executable: String
        private let arguments: [String]
        private let environment: [String: String]
        private let workingDirectory: String
        private let stdout: Int32
        private let stderr: Int32

        private let lock = NSLock()
        private var pid: pid_t?
        private var exited = false
        private var stopReason: ProcessResult.Ending?

        init(
            executable: String,
            arguments: [String],
            environment: [String: String],
            workingDirectory: String,
            stdout: Int32,
            stderr: Int32
        ) {
            self.executable = executable
            self.arguments = arguments
            self.environment = environment
            self.workingDirectory = workingDirectory
            self.stdout = stdout
            self.stderr = stderr
        }

        func launch(onEnd: @escaping @Sendable (ProcessResult.Ending) -> Void) {
            let spawned: Result<pid_t, SpawnError> = lock.withLock {
                if let stopReason { return .failure(.stopped(stopReason)) }
                let result = spawn()
                if case let .success(child) = result { pid = child }
                return result
            }
            switch spawned {
            case let .failure(.stopped(reason)):
                onEnd(reason)
            case let .failure(.errno(code)):
                onEnd(.launchFailed(String(cString: strerror(code))))
            case let .success(child):
                DispatchQueue.global().async { [self] in
                    let status = Self.waitForExit(child)
                    let reason = lock.withLock {
                        exited = true
                        return stopReason
                    }
                    onEnd(reason ?? .exited(status))
                }
            }
        }

        func stop(because reason: ProcessResult.Ending) {
            lock.withLock {
                guard stopReason == nil, !exited else { return }
                stopReason = reason
                if let pid { Self.terminateGroup(pid) }
            }
        }

        /// SIGTERM to the whole group, then SIGKILL after the grace period even when the leader has
        /// already exited: a grandchild that ignores SIGTERM keeps the group alive.
        private static func terminateGroup(_ leader: pid_t) {
            kill(-leader, SIGTERM)
            DispatchQueue.global().asyncAfter(deadline: .now() + killGraceSeconds) {
                kill(-leader, SIGKILL)
            }
        }

        private enum SpawnError: Error {
            case stopped(ProcessResult.Ending)
            case errno(Int32)
        }

        private func spawn() -> Result<pid_t, SpawnError> {
            guard executable.hasPrefix("/") else { return .failure(.errno(ENOENT)) }

            var actions: posix_spawn_file_actions_t?
            var attributes: posix_spawnattr_t?
            posix_spawn_file_actions_init(&actions)
            posix_spawnattr_init(&attributes)
            defer {
                posix_spawn_file_actions_destroy(&actions)
                posix_spawnattr_destroy(&attributes)
            }

            var everySignal = sigset_t()
            var noSignal = sigset_t()
            sigfillset(&everySignal)
            sigemptyset(&noSignal)
            let flags = POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK
                | POSIX_SPAWN_CLOEXEC_DEFAULT
            let setup = [
                posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0),
                posix_spawn_file_actions_adddup2(&actions, stdout, STDOUT_FILENO),
                posix_spawn_file_actions_adddup2(&actions, stderr, STDERR_FILENO),
                posix_spawn_file_actions_addchdir_np(&actions, workingDirectory),
                posix_spawnattr_setpgroup(&attributes, 0),
                posix_spawnattr_setsigdefault(&attributes, &everySignal),
                posix_spawnattr_setsigmask(&attributes, &noSignal),
                posix_spawnattr_setflags(&attributes, Int16(flags)),
            ]
            if let failure = setup.first(where: { $0 != 0 }) { return .failure(.errno(failure)) }

            let argv = Self.cStrings([executable] + arguments)
            let envp = Self.cStrings(environment.map { "\($0.key)=\($0.value)" })
            defer {
                argv.forEach { free($0) }
                envp.forEach { free($0) }
            }
            var child: pid_t = 0
            let status = posix_spawn(&child, executable, &actions, &attributes, argv, envp)
            return status == 0 ? .success(child) : .failure(.errno(status))
        }

        private static func cStrings(_ strings: [String]) -> [UnsafeMutablePointer<CChar>?] {
            strings.map { strdup($0) } + [nil]
        }

        private static func waitForExit(_ child: pid_t) -> Int32 {
            var status: Int32 = 0
            while waitpid(child, &status, 0) == -1 {
                guard errno == EINTR else { return -1 }
            }
            let signal = status & 0x7f
            return signal == 0 ? (status >> 8) & 0xff : 128 + signal
        }
    }
}
