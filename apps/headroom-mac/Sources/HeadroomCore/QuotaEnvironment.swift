import Foundation

public protocol QuotaEnvironment: Sendable {
    func collect(forceLive: Bool) async -> [SeatReading]
    func isSpeedToolAvailable() -> Bool
    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot?
    func loadConfig() -> HeadroomConfig
    func saveConfig(_ config: HeadroomConfig) throws
    func now() -> TimeInterval
    func configFileURL() -> URL
}

public extension QuotaEnvironment {
    func isSpeedToolAvailable() -> Bool { false }
    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? { nil }
}

// MARK: - Demo Environment (zero personal data, deterministic for screenshots & testing)

public final class DemoQuotaEnvironment: QuotaEnvironment, @unchecked Sendable {
    public let referenceNow: TimeInterval
    private let lock = NSLock()
    private var config: HeadroomConfig

    public init(referenceNow: TimeInterval = 1_796_410_800, config: HeadroomConfig? = nil) {
        self.referenceNow = referenceNow
        self.config = config ?? HeadroomConfig(
            dailyPacePct: 14,
            floorPct: 5,
            staleAfterSeconds: 600,
            seats: [
                "claude": SeatPolicy(subtitle: "Personal", deferWhileUsable: "claude-pro"),
                "claude-pro": SeatPolicy(subtitle: "Pro · Drain 1st"),
                "claude-team": SeatPolicy(subtitle: "Team · 80% res", weight: 0.5, weeklyReservePct: 80),
            ],
            vendorBonus: ["antigravity": 15]
        )
    }

    public func now() -> TimeInterval { referenceNow }

    public func configFileURL() -> URL {
        HeadroomConfig.defaultConfigURL()
    }

    public func loadConfig() -> HeadroomConfig {
        lock.lock()
        defer { lock.unlock() }
        return config
    }

    public func saveConfig(_ config: HeadroomConfig) throws {
        lock.lock()
        self.config = config
        lock.unlock()
    }

    public func collect(forceLive: Bool) async -> [SeatReading] {
        let now = referenceNow
        let cfg = loadConfig()
        var results: [SeatReading] = []
        if cfg.autoDiscover {
            results.append(contentsOf: [
                SeatReading(
                    id: "agy",
                    vendor: .antigravity,
                    name: "agy",
                    subtitle: "Gemini",
                    windows: [
                        QuotaWindow(used: 45, lengthHours: 168, resetsAt: now + 83 * 3600),
                        QuotaWindow(used: 5, lengthHours: 5, resetsAt: now + 3.37 * 3600),
                    ],
                    ageSeconds: 180,
                    command: "agy"
                ),
                SeatReading(
                    id: "agy-claude",
                    vendor: .antigravity,
                    name: "agy-claude",
                    subtitle: "Claude + GPT",
                    windows: [
                        QuotaWindow(used: 52, lengthHours: 168, resetsAt: now + 79 * 3600),
                        QuotaWindow(used: 0, lengthHours: 5, resetsAt: nil),
                    ],
                    ageSeconds: 180,
                    command: "agy",
                    isAuxiliaryPool: true
                ),
                SeatReading(
                    id: "claude",
                    vendor: .claude,
                    name: "claude",
                    subtitle: "Personal",
                    windows: [
                        QuotaWindow(used: 81, lengthHours: 168, resetsAt: now + 10.92 * 3600),
                    ],
                    extraQuota: ModelQuotaLabel(name: "Sonnet", used: 18),
                    ageSeconds: 180,
                    command: "claude"
                ),
                SeatReading(
                    id: "claude-pro",
                    vendor: .claude,
                    name: "claude-pro",
                    subtitle: "Pro · Drain 1st",
                    windows: [
                        QuotaWindow(used: 91, lengthHours: 168, resetsAt: now + 32.9 * 3600),
                    ],
                    extraQuota: ModelQuotaLabel(name: "Sonnet", used: 23),
                    ageSeconds: 220,
                    command: "CLAUDE_CONFIG_DIR=~/.claude-pro claude"
                ),
                SeatReading(
                    id: "claude-team",
                    vendor: .claude,
                    name: "claude-team",
                    subtitle: "Team · 80% res",
                    windows: [
                        QuotaWindow(used: 1, lengthHours: 5, resetsAt: now + 4.25 * 3600),
                        QuotaWindow(used: 81, lengthHours: 168, resetsAt: now + 12.92 * 3600),
                    ],
                    extraQuota: ModelQuotaLabel(name: "Sonnet", used: 29),
                    ageSeconds: 420,
                    command: "CLAUDE_CONFIG_DIR=~/.claude-team claude"
                ),
                SeatReading(
                    id: "codex",
                    vendor: .codex,
                    name: "codex",
                    subtitle: "Business Pro",
                    windows: [
                        QuotaWindow(used: 1, lengthHours: 168, resetsAt: now + 145.7 * 3600),
                    ],
                    ageSeconds: 220,
                    command: "codex"
                ),
            ])
        }
        for sub in cfg.subscriptions where !results.contains(where: { $0.id == sub.id }) {
            results.append(SeatReading(
                id: sub.id,
                vendor: sub.vendor,
                name: sub.label ?? sub.id,
                subtitle: sub.subtitle ?? sub.vendor.displayName,
                windows: [QuotaWindow(used: 15, lengthHours: 168, resetsAt: now + 96 * 3600)],
                ageSeconds: 60,
                command: sub.command ?? sub.id
            ))
        }
        return results
    }

    public func isSpeedToolAvailable() -> Bool { true }

    public func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? {
        let days = [
            "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28",
            "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02",
            "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06",
            "2026-12-07", "2026-12-08",
        ]

        func makeDaily(_ rates: [Double?], steps: Int, ttft: Double, method: SpeedMethod = .ols) -> [SpeedDailyRow] {
            zip(days, rates).compactMap { day, rate in
                guard let rate else { return nil }
                return SpeedDailyRow(
                    day: day,
                    metrics: SpeedRateMetrics(
                        steps: max(12, steps / max(1, rates.compactMap { $0 }.count)),
                        decodeTokS: rate,
                        method: method,
                        r2: method == .ols ? 0.96 : nil,
                        ttftSec: ttft,
                        e2eLargeTokS: rate * 0.88,
                        e2eLargeSteps: max(3, steps / 40),
                        totalOutputTokens: Int64(steps * 420)
                    )
                )
            }
        }

        let models: [ModelSpeedSummary] = [
            ModelSpeedSummary(
                harness: "agy",
                model: "gemini-4-hydrogen-high",
                overall: SpeedRateMetrics(steps: 7_332, decodeTokS: 254, method: .ols, r2: 0.97, ttftSec: 2.0, e2eLargeTokS: 229, e2eLargeSteps: 820, totalOutputTokens: 4_820_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 267,
                baselineDecodeTokS: 245,
                deltaPct: 9.0,
                daily: makeDaily([232, nil, 240, 246, 238, 250, 244, 248, 252, 241, 249, 255, 260, 267], steps: 7_332, ttft: 2.0),
                contextTtft: [
                    SpeedContextTtftBucket(label: "0–100k", steps: 1_900, medianSec: 1.9),
                    SpeedContextTtftBucket(label: "100–250k", steps: 3_420, medianSec: 2.1),
                    SpeedContextTtftBucket(label: "250–400k", steps: 640, medianSec: 2.6),
                ]
            ),
            ModelSpeedSummary(
                harness: "agy",
                model: "gemini-4-neon-high",
                overall: SpeedRateMetrics(steps: 36_387, decodeTokS: 156, method: .ols, r2: 0.96, ttftSec: 5.0, e2eLargeTokS: 138, e2eLargeSteps: 4_120, totalOutputTokens: 29_400_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 182,
                baselineDecodeTokS: 143,
                deltaPct: 27.3,
                daily: makeDaily([138, 141, 145, 140, 144, 147, 142, 146, 149, 151, 155, 154, 150, 182], steps: 36_387, ttft: 5.0),
                contextTtft: [
                    SpeedContextTtftBucket(label: "0–100k", steps: 9_800, medianSec: 4.4),
                    SpeedContextTtftBucket(label: "100–250k", steps: 14_200, medianSec: 5.1),
                    SpeedContextTtftBucket(label: "250–400k", steps: 4_900, medianSec: 5.8),
                ]
            ),
            ModelSpeedSummary(
                harness: "claude",
                model: "claude-sonnet-5-5",
                overall: SpeedRateMetrics(steps: 22_546, decodeTokS: 162, method: .ols, r2: 0.95, ttftSec: 1.5, e2eLargeTokS: 148, e2eLargeSteps: 2_310, totalOutputTokens: 16_900_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 177,
                baselineDecodeTokS: 154,
                deltaPct: 14.9,
                daily: makeDaily([148, 152, 150, 155, 151, 158, 154, 160, 159, 163, 166, 169, 171, 177], steps: 22_546, ttft: 1.5),
                contextTtft: [
                    SpeedContextTtftBucket(label: "0–100k", steps: 8_200, medianSec: 1.3),
                    SpeedContextTtftBucket(label: "100–250k", steps: 6_100, medianSec: 1.8),
                ]
            ),
            ModelSpeedSummary(
                harness: "claude",
                model: "claude-opus-5-5",
                overall: SpeedRateMetrics(steps: 25_527, decodeTokS: 118, method: .ols, r2: 0.97, ttftSec: 1.7, e2eLargeTokS: 109, e2eLargeSteps: 3_040, totalOutputTokens: 21_200_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 127,
                baselineDecodeTokS: 115,
                deltaPct: 10.4,
                daily: makeDaily([110, 114, 112, 116, 115, 113, 118, 119, 117, 121, 122, 124, 123, 127], steps: 25_527, ttft: 1.7),
                contextTtft: [
                    SpeedContextTtftBucket(label: "0–100k", steps: 10_400, medianSec: 1.5),
                    SpeedContextTtftBucket(label: "100–250k", steps: 7_800, medianSec: 2.0),
                ]
            ),
            ModelSpeedSummary(
                harness: "codex",
                model: "gpt-6.2-astra",
                overall: SpeedRateMetrics(steps: 15_212, decodeTokS: 50, method: .ols, r2: 0.91, ttftSec: 4.6, e2eLargeTokS: 44, e2eLargeSteps: 1_190, totalOutputTokens: 9_800_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 52,
                baselineDecodeTokS: 49,
                deltaPct: 6.1,
                daily: makeDaily([48, nil, 49, 50, 47, 51, 49, 48, 50, 51, 50, 51, 51, 52], steps: 15_212, ttft: 4.6)
            ),
            ModelSpeedSummary(
                harness: "codex",
                model: "gpt-6.2-sol",
                overall: SpeedRateMetrics(steps: 14_706, decodeTokS: 49, method: .ols, r2: 0.90, ttftSec: 3.4, e2eLargeTokS: 43, e2eLargeSteps: 1_050, totalOutputTokens: 8_400_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 50,
                baselineDecodeTokS: 49.5,
                deltaPct: 1.0,
                daily: makeDaily([49, 50, 48, 49, nil, 50, 49, 48, 50, 49, 50, 49, 50, 50], steps: 14_706, ttft: 3.4)
            ),
            ModelSpeedSummary(
                harness: "claude",
                model: "claude-haiku-5-5",
                overall: SpeedRateMetrics(steps: 3_117, decodeTokS: 235, method: .ols, r2: 0.94, ttftSec: 1.2, e2eLargeTokS: 210, e2eLargeSteps: 280, totalOutputTokens: 1_900_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 223,
                baselineDecodeTokS: 240,
                deltaPct: -7.1,
                daily: makeDaily([242, 238, nil, 240, 236, 239, 234, 237, 235, 231, 233, 229, 226, 223], steps: 3_117, ttft: 1.2)
            ),
            ModelSpeedSummary(
                harness: "omp",
                model: "deepseek-flash",
                overall: SpeedRateMetrics(steps: 696, decodeTokS: 208, method: .exact, r2: nil, ttftSec: 1.5, e2eLargeTokS: 192, e2eLargeSteps: 95, totalOutputTokens: 640_000),
                latestDay: "2026-12-08",
                latestDecodeTokS: 200,
                baselineDecodeTokS: 215,
                deltaPct: -7.0,
                daily: makeDaily([nil, nil, 214, 216, nil, 212, nil, 210, nil, 208, 206, nil, 203, 200], steps: 696, ttft: 1.5, method: .exact)
            ),
        ]

        return SpeedSnapshot(
            sinceDay: "2026-11-25",
            untilDay: "",
            totalSteps: models.reduce(0) { $0 + $1.overall.steps },
            scan: SpeedScanReport(filesDiscovered: 142, filesParsed: allowSync ? 6 : 0, samplesWritten: allowSync ? 48 : 0, elapsedMs: allowSync ? 180 : 0),
            models: models,
            collectedAt: referenceNow
        )
    }
}

// MARK: - Native macOS Environment (passive caches first, zero-token CLI refresh when stale)

public struct NativeQuotaEnvironment: QuotaEnvironment {
    private static let liveFailureBackoffSeconds: TimeInterval = 180

    public let homeURL: URL
    public let statusCacheDir: URL
    public let liveTimeoutSeconds: TimeInterval
    public let allowLiveCLI: Bool

    public init(
        homeURL: URL = FileManager.default.homeDirectoryForCurrentUser,
        statusCacheDir: URL? = nil,
        liveTimeoutSeconds: TimeInterval = 12.0,
        allowLiveCLI: Bool = true
    ) {
        self.homeURL = homeURL
        if let statusCacheDir {
            self.statusCacheDir = statusCacheDir
        } else if let env = ProcessInfo.processInfo.environment["CLAUDE_STATUSLINE_CACHE"], !env.isEmpty {
            self.statusCacheDir = URL(fileURLWithPath: env)
        } else {
            self.statusCacheDir = homeURL.appendingPathComponent(".cache/claude/statusline")
        }
        self.liveTimeoutSeconds = liveTimeoutSeconds
        self.allowLiveCLI = allowLiveCLI
    }

    public func now() -> TimeInterval { Date().timeIntervalSince1970 }

    public func configFileURL() -> URL {
        HeadroomConfig.defaultConfigURL(home: homeURL)
    }

    public func loadConfig() -> HeadroomConfig {
        HeadroomConfig.load(from: configFileURL())
    }

    public func saveConfig(_ config: HeadroomConfig) throws {
        try config.save(to: configFileURL())
    }

    private enum CollectionTarget: Sendable {
        case claude(seatID: String, dirURL: URL, label: String?, subtitle: String?, binary: String?, command: String?, disabled: Bool)
        case codex(seatID: String, dirURL: URL, cacheURL: URL, label: String?, subtitle: String?, binary: String?, command: String?, disabled: Bool)
        case agy(prefix: String, binaryPath: String?, cacheURL: URL, isolated: Bool, label: String?, subtitle: String?, command: String?, disabled: Bool)
    }

    public func collect(forceLive: Bool) async -> [SeatReading] {
        let config = loadConfig()
        let currentNow = now()
        let targets = buildTargets(config: config)

        return await withTaskGroup(of: [SeatReading].self) { group in
            for target in targets {
                group.addTask {
                    switch target {
                    case let .claude(seatID, dirURL, label, subtitle, binary, command, disabled):
                        return [self.collectClaudeAccount(
                            seatID: seatID,
                            dirURL: dirURL,
                            label: label,
                            subtitle: subtitle,
                            binaryOverride: binary,
                            commandOverride: command,
                            staleAfter: config.staleAfterSeconds,
                            disabled: disabled,
                            forceLive: forceLive && !disabled,
                            allowLive: self.allowLiveCLI && !disabled,
                            now: currentNow
                        )]
                    case let .codex(seatID, dirURL, cacheURL, label, subtitle, binary, command, disabled):
                        if let reading = self.collectCodex(
                            seatID: seatID,
                            codexDir: dirURL,
                            cacheURL: cacheURL,
                            label: label,
                            subtitle: subtitle,
                            binaryOverride: binary,
                            commandOverride: command,
                            staleAfter: config.staleAfterSeconds,
                            disabled: disabled,
                            forceLive: forceLive && !disabled,
                            allowLive: self.allowLiveCLI && !disabled,
                            now: currentNow
                        ) {
                            return [reading]
                        }
                        return []
                    case let .agy(prefix, binaryPath, cacheURL, isolated, label, subtitle, command, disabled):
                        let allPoolsDisabled = disabled && config.isDisabled("\(prefix)-claude")
                        return self.collectAgyProfile(
                            prefix: prefix,
                            binaryPath: binaryPath,
                            cacheURL: cacheURL,
                            isolated: isolated,
                            label: label,
                            subtitle: subtitle,
                            commandOverride: command,
                            staleAfter: config.staleAfterSeconds,
                            disabled: allPoolsDisabled,
                            forceLive: forceLive && !allPoolsDisabled,
                            allowLive: self.allowLiveCLI && !allPoolsDisabled,
                            now: currentNow
                        )
                    }
                }
            }

            var all: [SeatReading] = []
            for await batch in group {
                all.append(contentsOf: batch)
            }
            return all
        }
    }

    public func isSpeedToolAvailable() -> Bool {
        findExecutable(named: "search-sessions") != nil
    }

    public func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? {
        guard let bin = findExecutable(named: "search-sessions") else { return nil }
        let env = standardEnvironment()
        let args = allowSync ? ["speed", "--json"] : ["speed", "--no-sync", "--json"]
        let timeout = allowSync ? max(liveTimeoutSeconds, 15.0) : 6.0
        let copy = self
        return await Task.detached(priority: .utility) {
            guard let stdout = copy.runProcess(
                executable: bin,
                arguments: args,
                environment: env,
                workingDirectory: FileManager.default.temporaryDirectory,
                timeout: timeout
            ), let data = stdout.data(using: .utf8) else {
                return nil
            }
            return SpeedSnapshot.decode(from: data, collectedAt: copy.now())
        }.value
    }

    // MARK: - Target assembly (explicit subscriptions + optional auto-discovery)

    private func buildTargets(config: HeadroomConfig) -> [CollectionTarget] {
        var targets: [CollectionTarget] = []
        var claimedIDs = Set<String>()
        var claimedClaudePaths = Set<String>()
        var claimedCodexPaths = Set<String>()
        var claimedAgyPrefixes = Set<String>()
        let cacheRoot = homeURL.appendingPathComponent(".cache/claude")

        // 1. Explicit subscriptions from config.json (always take precedence over auto-discovery).
        for sub in config.subscriptions {
            let disabled = config.isDisabled(sub.id)
            claimedIDs.insert(sub.id)
            switch sub.vendor {
            case .claude:
                let dirURL = resolvePath(sub.configDir)
                    ?? homeURL.appendingPathComponent(sub.id.hasPrefix(".") ? sub.id : ".\(sub.id)")
                claimedClaudePaths.insert(dirURL.standardizedFileURL.path)
                targets.append(.claude(
                    seatID: sub.id,
                    dirURL: dirURL,
                    label: sub.label,
                    subtitle: sub.subtitle,
                    binary: resolveBinary(sub.binary),
                    command: sub.command,
                    disabled: disabled
                ))
            case .codex:
                let dirURL = resolvePath(sub.configDir)
                    ?? (sub.id == "codex" ? homeURL.appendingPathComponent(".codex") : homeURL.appendingPathComponent(".\(sub.id)"))
                claimedCodexPaths.insert(dirURL.standardizedFileURL.path)
                let cacheName = sub.id == "codex" ? "codex-limits.json" : "codex-\(sub.id)-limits.json"
                targets.append(.codex(
                    seatID: sub.id,
                    dirURL: dirURL,
                    cacheURL: cacheRoot.appendingPathComponent(cacheName),
                    label: sub.label,
                    subtitle: sub.subtitle,
                    binary: resolveBinary(sub.binary),
                    command: sub.command,
                    disabled: disabled
                ))
            case .antigravity:
                claimedAgyPrefixes.insert(sub.id)
                let bin = resolveBinary(sub.binary) ?? findExecutable(named: sub.id) ?? findExecutable(named: "agy")
                let isolated = sub.id != "agy" || sub.configDir != nil
                targets.append(.agy(
                    prefix: sub.id,
                    binaryPath: bin,
                    cacheURL: cacheRoot.appendingPathComponent("\(sub.id)-quota.tsv"),
                    isolated: isolated,
                    label: sub.label,
                    subtitle: sub.subtitle,
                    command: sub.command,
                    disabled: disabled
                ))
            }
        }

        // 2. Auto-discovered local CLI accounts (when autoDiscover == true).
        guard config.autoDiscover else { return targets }

        for acct in discoverClaudeAccounts() {
            let seatID = acct.hasPrefix(".") ? String(acct.dropFirst()) : acct
            let dirURL = homeURL.appendingPathComponent(acct)
            if claimedIDs.contains(seatID) || claimedClaudePaths.contains(dirURL.standardizedFileURL.path) { continue }
            targets.append(.claude(
                seatID: seatID,
                dirURL: dirURL,
                label: nil,
                subtitle: nil,
                binary: nil,
                command: nil,
                disabled: config.isDisabled(seatID)
            ))
        }

        let defaultCodexDir = homeURL.appendingPathComponent(".codex")
        if !claimedIDs.contains("codex"),
           !claimedCodexPaths.contains(defaultCodexDir.standardizedFileURL.path),
           (FileManager.default.fileExists(atPath: defaultCodexDir.path) || findExecutable(named: "codex") != nil) {
            targets.append(.codex(
                seatID: "codex",
                dirURL: defaultCodexDir,
                cacheURL: cacheRoot.appendingPathComponent("codex-limits.json"),
                label: nil,
                subtitle: nil,
                binary: nil,
                command: nil,
                disabled: config.isDisabled("codex")
            ))
        }

        for profile in discoverAgyProfiles() {
            if claimedIDs.contains(profile.prefix) || claimedAgyPrefixes.contains(profile.prefix) { continue }
            targets.append(.agy(
                prefix: profile.prefix,
                binaryPath: profile.binaryPath,
                cacheURL: profile.cacheURL,
                isolated: profile.isolated,
                label: nil,
                subtitle: nil,
                command: nil,
                disabled: config.isDisabled(profile.prefix)
            ))
        }

        return targets
    }

    // MARK: - Account discovery

    private func discoverClaudeAccounts() -> [String] {
        let fm = FileManager.default
        guard let entries = try? fm.contentsOfDirectory(atPath: homeURL.path) else { return [] }
        let candidates = entries.filter { name in
            guard name == ".claude" || name.hasPrefix(".claude-") else { return false }
            var isDir: ObjCBool = false
            let path = homeURL.appendingPathComponent(name).path
            guard fm.fileExists(atPath: path, isDirectory: &isDir), isDir.boolValue else { return false }
            if name == ".claude" { return true }
            let hasSettings = fm.fileExists(atPath: path + "/settings.json")
            let hasStatusCache = fm.fileExists(atPath: statusCacheDir.appendingPathComponent("\(name).json").path)
                || fm.fileExists(atPath: statusCacheDir.appendingPathComponent("\(name).live.json").path)
            let hasProjects = fm.fileExists(atPath: path + "/projects")
            return hasSettings || hasStatusCache || hasProjects
        }
        return candidates.sorted { a, b in
            if a == ".claude" { return true }
            if b == ".claude" { return false }
            return a.localizedStandardCompare(b) == .orderedAscending
        }
    }

    private struct AgyProfile: Sendable {
        let prefix: String
        let binaryPath: String
        let cacheURL: URL
        let isolated: Bool
    }

    private func discoverAgyProfiles() -> [AgyProfile] {
        let fm = FileManager.default
        var profiles: [AgyProfile] = []
        let cacheRoot = homeURL.appendingPathComponent(".cache/claude")

        if let primaryBin = findExecutable(named: "agy") {
            profiles.append(AgyProfile(
                prefix: "agy",
                binaryPath: primaryBin,
                cacheURL: cacheRoot.appendingPathComponent("agy-quota.tsv"),
                isolated: false
            ))
        }

        if let entries = try? fm.contentsOfDirectory(atPath: homeURL.path) {
            for name in entries.sorted() where name.hasPrefix(".agy-") {
                var isDir: ObjCBool = false
                let dirPath = homeURL.appendingPathComponent(name).path
                guard fm.fileExists(atPath: dirPath, isDirectory: &isDir), isDir.boolValue else { continue }
                let prefix = String(name.dropFirst())
                if let bin = findExecutable(named: prefix) {
                    profiles.append(AgyProfile(
                        prefix: prefix,
                        binaryPath: bin,
                        cacheURL: cacheRoot.appendingPathComponent("\(prefix)-quota.tsv"),
                        isolated: true
                    ))
                }
            }
        }
        return profiles
    }

    // MARK: - Claude collector

    private func collectClaudeAccount(
        seatID: String,
        dirURL: URL,
        label: String?,
        subtitle: String?,
        binaryOverride: String?,
        commandOverride: String?,
        staleAfter: TimeInterval,
        disabled: Bool,
        forceLive: Bool,
        allowLive: Bool,
        now: TimeInterval
    ) -> SeatReading {
        let resolvedSubtitle = subtitle ?? (seatID == "claude" ? "Personal" : seatID.replacingOccurrences(of: "claude-", with: "").capitalized)
        let displayName = (label?.isEmpty == false) ? label! : seatID
        let defaultCmd: String
        if let commandOverride, !commandOverride.isEmpty {
            defaultCmd = commandOverride
        } else if dirURL.standardizedFileURL == homeURL.appendingPathComponent(".claude").standardizedFileURL {
            defaultCmd = "claude"
        } else if findExecutable(named: seatID) != nil {
            defaultCmd = seatID
        } else {
            let shortDir = dirURL.path.replacingOccurrences(of: homeURL.path, with: "~")
            defaultCmd = "CLAUDE_CONFIG_DIR=\(shortDir) claude"
        }

        if disabled {
            return SeatReading(
                id: seatID,
                vendor: .claude,
                name: displayName,
                subtitle: resolvedSubtitle,
                windows: [],
                ageSeconds: nil,
                command: defaultCmd
            )
        }

        let cacheKey = dirURL.lastPathComponent
        let statusURL = statusCacheDir.appendingPathComponent("\(cacheKey).json")
        let liveURL = statusCacheDir.appendingPathComponent("\(cacheKey).live.json")
        let failedURL = statusCacheDir.appendingPathComponent("\(cacheKey).live.failed")

        let status = readClaudeFile(statusURL, now: now)
        var best = status
        if let saved = readClaudeFile(liveURL, now: now) {
            if best == nil || saved.age <= (best?.age ?? .infinity) {
                best = saved
            }
        }

        let needsLive = allowLive && (forceLive || (best == nil) || ((best?.age ?? .infinity) > staleAfter))
        let failedRecently = !forceLive && fileAge(failedURL, now: now) < Self.liveFailureBackoffSeconds
        if needsLive && !failedRecently {
            if let parsed = runClaudeLiveUsage(seatID: seatID, dirURL: dirURL, binaryOverride: binaryOverride, now: now) {
                let liveLimits = parsed.fillingMissingResets(from: status?.limits, now: now)
                saveClaudeLiveJSON(liveLimits, to: liveURL)
                removeFile(failedURL)
                best = (liveLimits, 0)
            } else {
                touchFile(failedURL)
            }
        }

        guard let picked = best else {
            return SeatReading(
                id: seatID,
                vendor: .claude,
                name: displayName,
                subtitle: resolvedSubtitle,
                windows: [],
                ageSeconds: nil,
                note: "no rate_limits cache",
                command: defaultCmd
            )
        }
        let limits = picked.limits.fillingMissingResets(from: status?.limits, now: now)
        return SeatReading(
            id: seatID,
            vendor: .claude,
            name: displayName,
            subtitle: resolvedSubtitle,
            windows: limits.windows,
            extraLabel: limits.extraLabel,
            extraQuota: limits.extraQuota,
            ageSeconds: picked.age,
            command: defaultCmd
        )
    }

    private func readClaudeFile(_ url: URL, now: TimeInterval) -> (limits: QuotaParsers.ClaudeLimits, age: TimeInterval)? {
        guard let data = try? Data(contentsOf: url),
              let limits = QuotaParsers.parseClaudeStatusJSON(data, now: now) else {
            return nil
        }
        return (limits, fileAge(url, now: now))
    }

    private func runClaudeLiveUsage(seatID: String, dirURL: URL, binaryOverride: String?, now: TimeInterval) -> QuotaParsers.ClaudeLimits? {
        let executable: String
        var env = standardEnvironment()
        let isDefaultClaude = dirURL.standardizedFileURL == homeURL.appendingPathComponent(".claude").standardizedFileURL

        if let binaryOverride {
            executable = binaryOverride
            if !isDefaultClaude { env["CLAUDE_CONFIG_DIR"] = dirURL.path }
        } else if isDefaultClaude {
            guard let bin = findExecutable(named: "claude") else { return nil }
            executable = bin
            env.removeValue(forKey: "CLAUDE_CONFIG_DIR")
        } else if let wrapper = findExecutable(named: seatID) {
            executable = wrapper
        } else if let bin = findExecutable(named: "claude") {
            executable = bin
            env["CLAUDE_CONFIG_DIR"] = dirURL.path
        } else {
            return nil
        }

        let out = runProcess(
            executable: executable,
            arguments: ["-p", "/usage", "--setting-sources", "", "--strict-mcp-config"],
            environment: env,
            workingDirectory: FileManager.default.temporaryDirectory,
            timeout: min(liveTimeoutSeconds, 10.0)
        )
        guard let stdout = out else { return nil }
        return QuotaParsers.parseClaudeUsageOutput(stdout, now: now)
    }

    private func saveClaudeLiveJSON(_ limits: QuotaParsers.ClaudeLimits, to url: URL) {
        var rl: [String: Any] = [:]
        if let w5 = limits.fiveHour {
            var d: [String: Any] = ["used_percentage": w5.used]
            if let r = w5.resetsAt { d["resets_at"] = r }
            rl["five_hour"] = d
        }
        if let w7 = limits.sevenDay {
            var d: [String: Any] = ["used_percentage": w7.used]
            if let r = w7.resetsAt { d["resets_at"] = r }
            rl["seven_day"] = d
        }
        guard let data = try? JSONSerialization.data(withJSONObject: ["rate_limits": rl]) else { return }
        atomicWrite(data, to: url)
    }

    // MARK: - Codex collector

    private func collectCodex(
        seatID: String,
        codexDir: URL,
        cacheURL: URL,
        label: String?,
        subtitle: String?,
        binaryOverride: String?,
        commandOverride: String?,
        staleAfter: TimeInterval,
        disabled: Bool,
        forceLive: Bool,
        allowLive: Bool,
        now: TimeInterval
    ) -> SeatReading? {
        let displayName = (label?.isEmpty == false) ? label! : seatID
        let defaultCmd: String
        if let commandOverride, !commandOverride.isEmpty {
            defaultCmd = commandOverride
        } else if codexDir.standardizedFileURL == homeURL.appendingPathComponent(".codex").standardizedFileURL {
            defaultCmd = "codex"
        } else {
            let shortDir = codexDir.path.replacingOccurrences(of: homeURL.path, with: "~")
            defaultCmd = "CODEX_HOME=\(shortDir) codex"
        }

        if disabled {
            return SeatReading(
                id: seatID,
                vendor: .codex,
                name: displayName,
                subtitle: subtitle ?? "Codex",
                windows: [],
                ageSeconds: nil,
                command: defaultCmd
            )
        }

        let codexBin = binaryOverride ?? findExecutable(named: "codex")
        let failedURL = URL(fileURLWithPath: cacheURL.path + ".failed")

        var readings: [QuotaParsers.CodexReading] = []
        for file in recentCodexRollouts(codexDir: codexDir, limit: 5) {
            if let data = try? Data(contentsOf: file) {
                readings.append(contentsOf: QuotaParsers.parseCodexRolloutData(data, now: now))
            }
        }
        if let cacheData = try? Data(contentsOf: cacheURL),
           let cached = QuotaParsers.parseCodexCacheJSON(cacheData, now: now) {
            readings.append(cached)
        }
        readings.sort { $0.timestamp < $1.timestamp }

        let latestAge = readings.last.map { max(0, now - $0.timestamp) } ?? .infinity
        let needsLive = allowLive && (forceLive || readings.isEmpty || latestAge > staleAfter)
        let failedRecently = !forceLive && fileAge(failedURL, now: now) < Self.liveFailureBackoffSeconds
        if needsLive && !failedRecently, let bin = codexBin {
            let isDefault = codexDir.standardizedFileURL == homeURL.appendingPathComponent(".codex").standardizedFileURL
            if let live = runCodexAppServer(binary: bin, codexHome: isDefault ? nil : codexDir.path, now: now) {
                readings.append(live)
                saveCodexCache(live, to: cacheURL, now: now)
                removeFile(failedURL)
            } else {
                touchFile(failedURL)
            }
        }

        guard let latest = readings.last else {
            return SeatReading(
                id: seatID,
                vendor: .codex,
                name: displayName,
                subtitle: subtitle ?? "Codex",
                windows: [],
                ageSeconds: nil,
                note: "no Codex sessions",
                command: defaultCmd
            )
        }

        let windows = readings.reversed().first(where: { !$0.windows.isEmpty })?.windows ?? []
        let outOfCredits = (latest.limitReached ?? "").contains("credits_depleted")
        return SeatReading(
            id: seatID,
            vendor: .codex,
            name: displayName,
            subtitle: subtitle ?? formatCodexPlan(latest.planType),
            windows: windows,
            ageSeconds: max(0, now - latest.timestamp),
            note: outOfCredits ? HeadroomScorer.outOfCreditsNote : "",
            limitReached: latest.limitReached,
            command: defaultCmd
        )
    }

    private func recentCodexRollouts(codexDir: URL, limit: Int) -> [URL] {
        let sessionsDir = codexDir.appendingPathComponent("sessions")
        let fm = FileManager.default
        guard let enumerator = fm.enumerator(
            at: sessionsDir,
            includingPropertiesForKeys: [.contentModificationDateKey],
            options: [.skipsHiddenFiles]
        ) else { return [] }

        var found: [(URL, Date)] = []
        while let url = enumerator.nextObject() as? URL {
            guard url.pathExtension == "jsonl" else { continue }
            let mtime = (try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            found.append((url, mtime))
        }
        return found.sorted { $0.1 > $1.1 }.prefix(limit).map(\.0)
    }

    private func runCodexAppServer(binary: String, codexHome: String?, now: TimeInterval) -> QuotaParsers.CodexReading? {
        let requests = [
            "{\"id\":1,\"method\":\"initialize\",\"params\":{\"clientInfo\":{\"name\":\"headroom\",\"version\":\"1\"}}}",
            "{\"method\":\"initialized\"}",
            "{\"id\":2,\"method\":\"account/rateLimits/read\"}",
        ].joined(separator: "\n") + "\n"

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: binary)
        proc.arguments = ["app-server"]
        var env = standardEnvironment()
        if let codexHome { env["CODEX_HOME"] = codexHome }
        proc.environment = env
        let stdinPipe = Pipe()
        let stdoutPipe = Pipe()
        proc.standardInput = stdinPipe
        proc.standardOutput = stdoutPipe
        proc.standardError = FileHandle.nullDevice

        do {
            try proc.run()
        } catch {
            return nil
        }

        let killTimer = DispatchSource.makeTimerSource()
        killTimer.schedule(deadline: .now() + min(liveTimeoutSeconds, 8.0))
        killTimer.setEventHandler {
            if proc.isRunning { proc.terminate() }
        }
        killTimer.resume()
        defer {
            killTimer.cancel()
            try? stdinPipe.fileHandleForWriting.close()
            if proc.isRunning { proc.terminate() }
            proc.waitUntilExit()
        }

        // Keep stdin open until the reply arrives: current app-server builds exit on EOF without
        // answering queued requests. The kill timer bounds the wait.
        if let reqData = requests.data(using: .utf8) {
            try? stdinPipe.fileHandleForWriting.write(contentsOf: reqData)
        }

        let handle = stdoutPipe.fileHandleForReading
        var buffer = Data()
        while true {
            let chunk = handle.availableData
            if chunk.isEmpty { break }
            buffer.append(chunk)
            if let text = String(data: buffer, encoding: .utf8) {
                for line in text.split(separator: "\n") {
                    if line.contains("\"id\":2") || line.contains("\"id\": 2") {
                        return QuotaParsers.parseCodexAppServerReply(String(line), now: now)
                    }
                }
            }
        }
        return nil
    }

    private func saveCodexCache(_ reading: QuotaParsers.CodexReading, to url: URL, now: TimeInterval) {
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(secondsFromGMT: 0)
        fmt.dateFormat = "yyyy-MM-dd'T'HH:mm:ss'Z'"
        let stamp = fmt.string(from: Date(timeIntervalSince1970: now))

        var dict: [String: Any] = [:]
        if let w7 = reading.windows.first(where: { $0.lengthHours >= 24 }) {
            var p: [String: Any] = ["used_percent": w7.used, "window_minutes": Int((w7.lengthHours * 60).rounded())]
            if let r = w7.resetsAt { p["resets_at"] = r }
            dict["primary"] = p
        }
        if let w5 = reading.windows.first(where: { $0.lengthHours < 24 }) {
            var s: [String: Any] = ["used_percent": w5.used, "window_minutes": Int((w5.lengthHours * 60).rounded())]
            if let r = w5.resetsAt { s["resets_at"] = r }
            dict["secondary"] = s
        }
        if let plan = reading.planType { dict["plan_type"] = plan }
        if let lr = reading.limitReached { dict["rate_limit_reached_type"] = lr }
        guard let data = try? JSONSerialization.data(withJSONObject: [stamp, dict]) else { return }
        atomicWrite(data, to: url)
    }

    private func formatCodexPlan(_ raw: String?) -> String {
        guard let raw, !raw.isEmpty else { return "Codex" }
        if raw.contains("prolite") { return "Business Pro" }
        if raw.contains("pro") { return "Pro" }
        if raw.contains("plus") { return "Plus" }
        if raw.contains("team") { return "Team" }
        return raw.replacingOccurrences(of: "_", with: " ").capitalized
    }

    // MARK: - Antigravity (`agy`) collector

    private func collectAgyProfile(
        prefix: String,
        binaryPath: String?,
        cacheURL: URL,
        isolated: Bool,
        label: String?,
        subtitle: String?,
        commandOverride: String?,
        staleAfter: TimeInterval,
        disabled: Bool,
        forceLive: Bool,
        allowLive: Bool,
        now: TimeInterval
    ) -> [SeatReading] {
        let cmd = (commandOverride?.isEmpty == false) ? commandOverride! : prefix
        if disabled {
            return [
                SeatReading(
                    id: prefix,
                    vendor: .antigravity,
                    name: (label?.isEmpty == false) ? label! : prefix,
                    subtitle: subtitle ?? "Gemini",
                    windows: [],
                    ageSeconds: nil,
                    command: cmd
                ),
                SeatReading(
                    id: "\(prefix)-claude",
                    vendor: .antigravity,
                    name: "\(prefix)-claude",
                    subtitle: "Claude + GPT",
                    windows: [],
                    ageSeconds: nil,
                    command: cmd,
                    isAuxiliaryPool: true
                ),
            ]
        }

        let cacheTTL: TimeInterval = max(0.0, staleAfter)
        let failedURL = URL(fileURLWithPath: cacheURL.path + ".failed")
        var tsv: String?
        var age = fileAge(cacheURL, now: now)
        let failedRecently = !forceLive && fileAge(failedURL, now: now) < Self.liveFailureBackoffSeconds

        if !forceLive, age < cacheTTL, let cached = try? String(contentsOf: cacheURL, encoding: .utf8), cached.contains("Remaining") {
            tsv = cached
        } else if allowLive, !failedRecently, let bin = binaryPath {
            var env = standardEnvironment()
            env["HOME"] = homeURL.path
            if !isolated {
                env.removeValue(forKey: "AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
                env.removeValue(forKey: "AGY_PROFILE")
            }
            if let live = runProcess(
                executable: bin,
                arguments: ["-p", "/quota"],
                environment: env,
                workingDirectory: FileManager.default.temporaryDirectory,
                timeout: max(liveTimeoutSeconds, 18.0)
            ), live.contains("Remaining") {
                tsv = live
                age = 0
                if let data = live.data(using: .utf8) {
                    atomicWrite(data, to: cacheURL)
                }
                removeFile(failedURL)
            } else {
                touchFile(failedURL)
                if let stale = try? String(contentsOf: cacheURL, encoding: .utf8), stale.contains("Remaining") {
                    tsv = stale
                }
            }
        } else if let stale = try? String(contentsOf: cacheURL, encoding: .utf8), stale.contains("Remaining") {
            tsv = stale
        }

        guard let tsv else {
            return [SeatReading(
                id: prefix,
                vendor: .antigravity,
                name: (label?.isEmpty == false) ? label! : prefix,
                subtitle: subtitle ?? "Gemini",
                windows: [],
                ageSeconds: nil,
                note: "\(prefix) -p /quota gave no data",
                command: cmd
            )]
        }

        let pools = QuotaParsers.parseAgyQuotaTSV(tsv, now: now)
        return pools.map { pool in
            let seatID = prefix + pool.suffix
            let displayName = (!pool.isAuxiliary && label?.isEmpty == false) ? label! : seatID
            let sub = (!pool.isAuxiliary && subtitle?.isEmpty == false) ? subtitle! : pool.subtitle
            return SeatReading(
                id: seatID,
                vendor: .antigravity,
                name: displayName,
                subtitle: sub,
                windows: pool.windows,
                ageSeconds: age.isFinite ? age : 0,
                command: cmd,
                isAuxiliaryPool: pool.isAuxiliary
            )
        }
    }

    // MARK: - Path & process utilities

    private func resolvePath(_ raw: String?) -> URL? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if trimmed == "~" { return homeURL }
        if trimmed.hasPrefix("~/") {
            return homeURL.appendingPathComponent(String(trimmed.dropFirst(2)))
        }
        return URL(fileURLWithPath: trimmed)
    }

    private func resolveBinary(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if trimmed.contains("/") {
            if let url = resolvePath(trimmed), FileManager.default.isExecutableFile(atPath: url.path) {
                return url.path
            }
            return nil
        }
        return findExecutable(named: trimmed)
    }

    private func findExecutable(named name: String) -> String? {
        let searchDirs = [
            homeURL.appendingPathComponent(".local/bin").path,
            homeURL.appendingPathComponent(".cargo/bin").path,
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        let fm = FileManager.default
        for dir in searchDirs {
            let path = "\(dir)/\(name)"
            if fm.isExecutableFile(atPath: path) { return path }
        }
        return nil
    }

    private func standardEnvironment() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        let extra = [
            homeURL.appendingPathComponent(".local/bin").path,
            homeURL.appendingPathComponent(".cargo/bin").path,
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        let existing = env["PATH"] ?? ""
        env["PATH"] = (extra + [existing]).filter { !$0.isEmpty }.joined(separator: ":")
        env["HOME"] = homeURL.path
        return env
    }

    private func runProcess(
        executable: String,
        arguments: [String],
        environment: [String: String],
        workingDirectory: URL,
        timeout: TimeInterval
    ) -> String? {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = arguments
        proc.environment = environment
        proc.currentDirectoryURL = workingDirectory
        proc.standardInput = FileHandle.nullDevice
        let outPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = FileHandle.nullDevice

        do {
            try proc.run()
        } catch {
            return nil
        }

        let killTimer = DispatchSource.makeTimerSource()
        killTimer.schedule(deadline: .now() + timeout)
        killTimer.setEventHandler {
            if proc.isRunning { proc.terminate() }
        }
        killTimer.resume()

        let data = outPipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        killTimer.cancel()

        guard proc.terminationStatus == 0 else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private func fileAge(_ url: URL, now: TimeInterval) -> TimeInterval {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              let mtime = attrs[.modificationDate] as? Date else {
            return .infinity
        }
        return max(0, now - mtime.timeIntervalSince1970)
    }

    private func atomicWrite(_ data: Data, to url: URL) {
        let fm = FileManager.default
        try? fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let tmp = url.appendingPathExtension("tmp.\(ProcessInfo.processInfo.processIdentifier)")
        do {
            try data.write(to: tmp, options: .atomic)
            _ = try? fm.replaceItemAt(url, withItemAt: tmp)
            if fm.fileExists(atPath: tmp.path) {
                try? fm.removeItem(at: tmp)
            }
        } catch {
            try? fm.removeItem(at: tmp)
        }
    }

    private func touchFile(_ url: URL) {
        let fm = FileManager.default
        try? fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? Data().write(to: url, options: .atomic)
    }

    private func removeFile(_ url: URL) {
        try? FileManager.default.removeItem(at: url)
    }
}
