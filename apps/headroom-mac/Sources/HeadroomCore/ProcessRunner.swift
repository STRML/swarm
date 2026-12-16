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
    /// timeout or task cancellation. Output is drained live over pipes into bounded memory (zero
    /// temp files on disk) and stops promptly after the leader exits even if a grandchild leaks an fd.
    static func run(
        executable: String,
        arguments: [String],
        environment: [String: String],
        timeout: TimeInterval,
        workingDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
        maxOutputBytes: Int = defaultMaxOutputBytes,
        temporaryDirectory _: URL = FileManager.default.temporaryDirectory
    ) async -> ProcessResult {
        let outPipe: (read: Int32, write: Int32)
        let errPipe: (read: Int32, write: Int32)
        do {
            outPipe = try makePipe()
            do {
                errPipe = try makePipe()
            } catch {
                _ = close(outPipe.read)
                _ = close(outPipe.write)
                throw error
            }
        } catch {
            return ProcessResult(ending: .launchFailed(error.localizedDescription), stdout: "", stderr: "")
        }

        let outDrain = PipeDrain(readFD: outPipe.read, maxBytes: maxOutputBytes)
        let errDrain = PipeDrain(readFD: errPipe.read, maxBytes: maxOutputBytes)
        let drains = DispatchGroup()
        outDrain.start(in: drains)
        errDrain.start(in: drains)

        let child = Child(
            executable: executable,
            arguments: arguments,
            environment: environment,
            workingDirectory: workingDirectory.path,
            stdout: outPipe.write,
            stderr: errPipe.write
        )

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<ProcessResult, Never>) in
                child.launch { ending in
                    outDrain.markChildExited()
                    errDrain.markChildExited()
                    drains.notify(queue: .global()) {
                        let stdout = outDrain.output
                        let stderr = errDrain.output
                        continuation.resume(returning: ProcessResult(
                            ending: ending,
                            stdout: stdout.text,
                            stderr: stderr.text,
                            stdoutTruncated: stdout.truncated
                        ))
                    }
                }
                DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                    child.stop(because: .timedOut)
                }
            }
        } onCancel: {
            child.stop(because: .cancelled)
        }
    }

    private static func makePipe() throws -> (read: Int32, write: Int32) {
        var fds: [Int32] = [-1, -1]
        guard pipe(&fds) == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        for fd in fds {
            let flags = fcntl(fd, F_GETFD)
            if flags >= 0 { _ = fcntl(fd, F_SETFD, flags | FD_CLOEXEC) }
        }
        return (fds[0], fds[1])
    }

    /// Drains one pipe read end in a fixed 64 KB buffer, retaining at most `maxBytes + 1` bytes in RAM
    /// and discarding any overflow without writing to disk. Once the leader exits, stops within 50 ms
    /// when idle or 250 ms hard wall-clock even if a grandchild keeps writing continuously.
    private final class PipeDrain: @unchecked Sendable {
        private static let postExitIdleTimeout: TimeInterval = 0.05
        private static let postExitHardTimeout: TimeInterval = 0.25

        private let readFD: Int32
        private let maxBytes: Int
        private let lock = NSLock()
        private var childExitedAt: TimeInterval?
        private var captured: (text: String, truncated: Bool) = ("", false)

        init(readFD: Int32, maxBytes: Int) {
            self.readFD = readFD
            self.maxBytes = maxBytes
        }

        var output: (text: String, truncated: Bool) {
            lock.withLock { captured }
        }

        func markChildExited() {
            lock.withLock {
                if childExitedAt == nil { childExitedAt = ProcessInfo.processInfo.systemUptime }
            }
        }

        func start(in group: DispatchGroup) {
            group.enter()
            DispatchQueue.global().async { [self] in
                defer {
                    _ = close(readFD)
                    group.leave()
                }
                let limit = maxBytes > 0 ? maxBytes + 1 : 0
                var data = Data()
                var chunk = [UInt8](repeating: 0, count: 65_536)
                var pfd = pollfd(fd: readFD, events: Int16(POLLIN), revents: 0)
                while true {
                    if let exitedAt = lock.withLock({ childExitedAt }),
                       ProcessInfo.processInfo.systemUptime - exitedAt >= Self.postExitHardTimeout {
                        break
                    }
                    let ready = Darwin.poll(&pfd, 1, 20)
                    if ready > 0 {
                        if (pfd.revents & Int16(POLLIN)) != 0 {
                            let count = chunk.withUnsafeMutableBytes { buf in
                                Darwin.read(readFD, buf.baseAddress, buf.count)
                            }
                            if count > 0 {
                                if limit > 0 && data.count < limit {
                                    let keep = min(count, limit - data.count)
                                    data.append(chunk, count: keep)
                                }
                                continue
                            }
                            if count < 0 && errno == EINTR { continue }
                            break
                        }
                        if (pfd.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 {
                            break
                        }
                    } else if ready == 0 {
                        if let exitedAt = lock.withLock({ childExitedAt }),
                           ProcessInfo.processInfo.systemUptime - exitedAt >= Self.postExitIdleTimeout {
                            break
                        }
                    } else if errno != EINTR {
                        break
                    }
                }
                let result: (String, Bool) = maxBytes > 0
                    ? (String(decoding: data.prefix(maxBytes), as: UTF8.self), data.count > maxBytes)
                    : ("", false)
                lock.withLock { captured = result }
            }
        }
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
            _ = close(stdout)
            _ = close(stderr)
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
