import Foundation

/// Optional model-speed telemetry from `search-sessions`. Quota data never comes through here.
public protocol SpeedEnvironment: Sendable {
    func isSpeedToolAvailable() -> Bool
    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot?
}

public struct NativeSpeedEnvironment: SpeedEnvironment {
    public let homeURL: URL
    public let syncTimeoutSeconds: TimeInterval

    public init(
        homeURL: URL = FileManager.default.homeDirectoryForCurrentUser,
        syncTimeoutSeconds: TimeInterval = 15.0
    ) {
        self.homeURL = homeURL
        self.syncTimeoutSeconds = syncTimeoutSeconds
    }

    public func isSpeedToolAvailable() -> Bool {
        searchSessionsPath() != nil
    }

    public func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? {
        guard let bin = searchSessionsPath() else { return nil }
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = ThebeesClient.joinedPath(
            searchDirectories,
            ThebeesClient.pathEntries(environment["PATH"])
        )
        environment["HOME"] = homeURL.path
        let run = await ProcessRunner.run(
            executable: bin,
            arguments: allowSync ? ["speed", "--json"] : ["speed", "--no-sync", "--json"],
            environment: environment,
            timeout: allowSync ? syncTimeoutSeconds : 6.0,
            workingDirectory: homeURL
        )
        guard run.ending == .exited(0), !run.stdoutTruncated else { return nil }
        return SpeedSnapshot.decode(from: Data(run.stdout.utf8), collectedAt: Date().timeIntervalSince1970)
    }

    private var searchDirectories: [String] {
        [
            homeURL.appendingPathComponent(".local/bin").path,
            homeURL.appendingPathComponent(".cargo/bin").path,
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
    }

    private func searchSessionsPath() -> String? {
        searchDirectories
            .map { "\($0)/search-sessions" }
            .first(where: ThebeesClient.isExecutableFile)
    }
}
