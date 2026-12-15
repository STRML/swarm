import Foundation

public enum ThebeesClientError: Error, Equatable, Sendable {
    case notFound
    case timedOut
    /// The installed `thebees` predates `--cloud-only` / `--refresh` or the `schema` key.
    case needsThebeesUpdate
    /// `thebees` reports a schema newer than this app decodes.
    case needsAppUpdate
    case cliFailed(String)
    case invalidOutput(String)

    public var title: String {
        switch self {
        case .notFound: "thebees not found"
        case .timedOut: "thebees timed out"
        case .needsThebeesUpdate: "Update thebees"
        case .needsAppUpdate: "Update Headroom"
        case .cliFailed: "thebees failed"
        case .invalidOutput: "Unreadable thebees output"
        }
    }

    public var detail: String {
        switch self {
        case .notFound: "Install thebees or set its path in Settings"
        case .timedOut: "No answer from thebees headroom in time"
        case .needsThebeesUpdate: "This app needs a newer thebees (run thebees selfupdate)"
        case .needsAppUpdate: "thebees reports a newer schema than this app reads"
        case let .cliFailed(line): line
        case let .invalidOutput(why): why
        }
    }

    public var message: String {
        "\(title) · \(detail)"
    }
}

public struct QuotaFetch: Sendable {
    public let result: Result<HeadroomEnvelope, ThebeesClientError>
    /// True when the login-shell environment could not be captured for this call.
    public let usedFallbackEnvironment: Bool

    public init(result: Result<HeadroomEnvelope, ThebeesClientError>, usedFallbackEnvironment: Bool = false) {
        self.result = result
        self.usedFallbackEnvironment = usedFallbackEnvironment
    }
}

public protocol QuotaClient: Sendable {
    /// `forceLive` adds `--refresh`. `thebeesPath` is the user's binary override, empty for a `PATH` lookup.
    func fetch(forceLive: Bool, thebeesPath: String) async -> QuotaFetch
    func configFileURL() async -> URL
}

/// Runs `thebees headroom --cloud-only [--refresh] --json` under the user's login-shell environment.
public final class ThebeesClient: QuotaClient, @unchecked Sendable {
    static let environmentBegin = "__HEADROOM_ENV_BEGIN__"
    static let environmentEnd = "__HEADROOM_ENV_END__"

    private let homeURL: URL
    private let baseEnvironment: [String: String]
    private let shellPath: String
    private let environmentTimeout: TimeInterval
    private let commandTimeout: TimeInterval
    /// Always on the child's `PATH`, so meters resolve `claude` / `codex` / `agy` under launchd's bare one.
    private let developerDirectories: [String]
    private let lock = NSLock()
    private var capturedEnvironment: [String: String]?

    public init(
        homeURL: URL = FileManager.default.homeDirectoryForCurrentUser,
        baseEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        shellPath: String? = nil,
        environmentTimeout: TimeInterval = 3,
        commandTimeout: TimeInterval = 20,
        developerDirectories: [String]? = nil
    ) {
        self.homeURL = homeURL
        self.baseEnvironment = baseEnvironment
        self.shellPath = shellPath ?? baseEnvironment["SHELL"].flatMap { $0.isEmpty ? nil : $0 } ?? "/bin/zsh"
        self.environmentTimeout = environmentTimeout
        self.commandTimeout = commandTimeout
        self.developerDirectories = developerDirectories ?? [
            homeURL.appendingPathComponent(".local/bin").path,
            homeURL.appendingPathComponent(".cargo/bin").path,
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
    }

    public func fetch(forceLive: Bool, thebeesPath: String) async -> QuotaFetch {
        let resolved = await resolveEnvironment()
        guard let binary = resolveBinary(thebeesPath: thebeesPath, environment: resolved.values) else {
            return QuotaFetch(result: .failure(.notFound), usedFallbackEnvironment: resolved.isFallback)
        }
        let run = await ProcessRunner.run(
            executable: binary,
            arguments: ["headroom", "--cloud-only"] + (forceLive ? ["--refresh"] : []) + ["--json"],
            environment: resolved.values,
            timeout: commandTimeout,
            workingDirectory: homeURL
        )
        return QuotaFetch(result: Self.interpret(run), usedFallbackEnvironment: resolved.isFallback)
    }

    /// Mirrors `thebees.config.config_path()`: `$THEBEES_CONFIG` verbatim (no `~` expansion, relative
    /// to the child's working directory), else the first config that exists, else the primary path.
    public func configFileURL() async -> URL {
        let environment = await resolveEnvironment().values
        if let path = environment["THEBEES_CONFIG"], !path.isEmpty {
            return path.hasPrefix("/") ? URL(fileURLWithPath: path) : homeURL.appendingPathComponent(path)
        }
        let candidates = Self.configLocations.map(homeURL.appendingPathComponent)
        return candidates.first { Self.isPresent($0.path) } ?? candidates[0]
    }

    private static let configLocations = [
        ".config/thebees/config.yaml",
        ".config/swarm/config.yaml",
        ".config/messagebus/swarm.yaml",
    ]

    /// Present, or not provably absent: a path `stat` cannot read still wins, as it does in thebees.
    private static func isPresent(_ path: String) -> Bool {
        var info = stat()
        return stat(path, &info) == 0 || (errno != ENOENT && errno != ENOTDIR)
    }

    // MARK: - Reading the CLI's answer

    static func interpret(_ run: ProcessResult) -> Result<HeadroomEnvelope, ThebeesClientError> {
        switch run.ending {
        case let .launchFailed(why):
            return .failure(.cliFailed(why))
        case .timedOut:
            return .failure(.timedOut)
        case .cancelled:
            return .failure(.cliFailed("refresh cancelled"))
        case let .exited(status) where status != 0:
            let lines = nonEmptyLines(run.stderr)
            if status == 2, lines.contains(where: rejectsAppFlags) {
                return .failure(.needsThebeesUpdate)
            }
            return .failure(.cliFailed(lines.first ?? "thebees exited with status \(status)"))
        case .exited:
            guard !run.stdoutTruncated else {
                return .failure(.invalidOutput("thebees output exceeded limit"))
            }
            guard let last = nonEmptyLines(run.stdout).last else {
                return .failure(.invalidOutput("thebees printed nothing"))
            }
            return HeadroomEnvelope.decode(from: Data(last.utf8))
        }
    }

    private static func rejectsAppFlags(_ stderrLine: String) -> Bool {
        guard let range = stderrLine.range(of: "unrecognized arguments:") else { return false }
        return stderrLine[range.upperBound...]
            .split(whereSeparator: \.isWhitespace)
            .contains { $0 == "--cloud-only" || $0 == "--refresh" }
    }

    private static func nonEmptyLines(_ text: String) -> [String] {
        text.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
    }

    // MARK: - Environment

    /// The login shell's environment once a capture has succeeded; until then a fallback, retried each call.
    /// A captured environment is used as is, so a variable the login profile unset stays unset.
    private func resolveEnvironment() async -> (values: [String: String], isFallback: Bool) {
        if let cached = lock.withLock({ capturedEnvironment }) {
            return (cached, false)
        }
        guard var login = await captureLoginEnvironment() else {
            var fallback = baseEnvironment
            fallback["PATH"] = Self.joinedPath(developerDirectories, Self.pathEntries(baseEnvironment["PATH"]))
            return (fallback, true)
        }
        login["PATH"] = Self.joinedPath(Self.pathEntries(login["PATH"]), developerDirectories)
        lock.withLock { capturedEnvironment = login }
        return (login, false)
    }

    /// `&&` so a failed `env` cannot be masked, and a leading NUL so profile noise never shares the begin record.
    static let environmentScript = "/usr/bin/printf '\\0\(environmentBegin)\\0' && /usr/bin/env -0 && "
        + "/usr/bin/printf '\(environmentEnd)\\0'"

    private func captureLoginEnvironment() async -> [String: String]? {
        let run = await ProcessRunner.run(
            executable: shellPath,
            arguments: ["-l", "-c", Self.environmentScript],
            environment: baseEnvironment,
            timeout: environmentTimeout,
            workingDirectory: homeURL
        )
        guard case .exited(0) = run.ending, !run.stdoutTruncated else { return nil }
        return Self.parseEnvironment(run.stdout)
    }

    /// Reads `\0BEGIN\0KEY=VALUE\0...END\0`, ignoring anything a shell profile printed around it.
    /// The markers must be whole NUL-delimited records, so a value that contains one cannot end the frame.
    static func parseEnvironment(_ output: String) -> [String: String]? {
        let records = output.split(separator: "\0", omittingEmptySubsequences: false)
        guard let begin = records.firstIndex(where: { $0 == environmentBegin }),
              let end = records[records.index(after: begin)...].firstIndex(where: { $0 == environmentEnd }),
              end < records.index(before: records.endIndex) else {
            return nil
        }
        var values: [String: String] = [:]
        for entry in records[records.index(after: begin)..<end] {
            guard let equals = entry.firstIndex(of: "=") else { continue }
            values[String(entry[..<equals])] = String(entry[entry.index(after: equals)...])
        }
        return values["PATH"] == nil ? nil : values
    }

    static func pathEntries(_ path: String?) -> [String] {
        (path ?? "").split(separator: ":").map(String.init)
    }

    /// One `PATH` of absolute directories only: a relative entry would resolve against the child's cwd.
    static func joinedPath(_ first: [String], _ second: [String]) -> String {
        var seen = Set<String>()
        return (first + second)
            .filter { $0.hasPrefix("/") && seen.insert($0).inserted }
            .joined(separator: ":")
    }

    // MARK: - Binary

    private func resolveBinary(thebeesPath: String, environment: [String: String]) -> String? {
        let override = thebeesPath.trimmingCharacters(in: .whitespacesAndNewlines)
        if !override.isEmpty {
            let path = expandingTilde(override)
            guard path.hasPrefix("/") else { return nil }
            return Self.isExecutableFile(path) ? path : nil
        }
        return Self.pathEntries(environment["PATH"])
            .map { "\($0)/thebees" }
            .first(where: Self.isExecutableFile)
    }

    private func expandingTilde(_ path: String) -> String {
        if path == "~" { return homeURL.path }
        if path.hasPrefix("~/") { return homeURL.appendingPathComponent(String(path.dropFirst(2))).path }
        return path
    }

    static func isExecutableFile(_ path: String) -> Bool {
        var isDirectory: ObjCBool = false
        let fm = FileManager.default
        return fm.fileExists(atPath: path, isDirectory: &isDirectory)
            && !isDirectory.boolValue
            && fm.isExecutableFile(atPath: path)
    }
}
