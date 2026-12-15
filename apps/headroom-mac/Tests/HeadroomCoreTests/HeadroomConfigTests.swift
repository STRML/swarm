import Foundation
import Testing
@testable import HeadroomCore

@Suite("HeadroomConfig and Subscriptions")
struct HeadroomConfigTests {
    @Test("Round-trips config with subscriptions, disabled seats, and autoDiscover")
    func saveAndLoadRoundTrip() throws {
        let tmp = FileManager.default.temporaryDirectory
            .appendingPathComponent("headroom-config-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmp) }
        let url = tmp.appendingPathComponent("config.json")

        let cfg = HeadroomConfig(
            dailyPacePct: 12,
            floorPct: 8,
            staleAfterSeconds: 300,
            autoDiscover: false,
            disabled: ["agy-claude"],
            subscriptions: [
                SubscriptionEntry(
                    id: "claude-work",
                    vendor: .claude,
                    label: "Work Claude",
                    subtitle: "Enterprise",
                    configDir: "~/.claude-work",
                    command: "CLAUDE_CONFIG_DIR=~/.claude-work claude"
                ),
                SubscriptionEntry(
                    id: "codex-work",
                    vendor: .codex,
                    configDir: "~/.codex-work"
                ),
            ],
            seats: ["claude-work": SeatPolicy(weeklyReservePct: 75)],
            vendorBonus: ["antigravity": 10]
        )

        try cfg.save(to: url)
        let loaded = HeadroomConfig.load(from: url)
        #expect(loaded == cfg)
    }

    @Test("Toggles, adds, and removes subscriptions via HeadroomModel")
    @MainActor
    func modelSubscriptionLifecycle() async {
        let env = DemoQuotaEnvironment()
        let model = HeadroomModel(environment: env, store: InMemoryPreferencesStore())
        await model.refresh(forceLive: false).value
        #expect(model.snapshot.seats.count == 6)

        // Hide an auto-discovered seat
        model.setSubscriptionEnabled("agy-claude", enabled: false)
        #expect(model.snapshot.seats.contains { $0.id == "agy-claude" } == false)
        #expect(model.managedSubscriptions.first(where: { $0.id == "agy-claude" })?.isEnabled == false)
        #expect(env.loadConfig().disabled.contains("agy-claude"))

        // Re-enable it
        model.setSubscriptionEnabled("agy-claude", enabled: true)
        #expect(model.snapshot.seats.contains { $0.id == "agy-claude" } == true)
        #expect(env.loadConfig().disabled.contains("agy-claude") == false)

        // Add a custom subscription
        model.addSubscription(SubscriptionEntry(
            id: "claude-client",
            vendor: .claude,
            subtitle: "Client",
            configDir: "~/.claude-client"
        ))
        await model.refresh(forceLive: false).value
        #expect(model.snapshot.seats.contains { $0.id == "claude-client" } == true)
        #expect(model.managedSubscriptions.first(where: { $0.id == "claude-client" })?.isCustom == true)

        // Remove the custom subscription
        model.removeSubscription(id: "claude-client")
        await model.refresh(forceLive: false).value
        #expect(model.snapshot.seats.contains { $0.id == "claude-client" } == false)
        #expect(env.loadConfig().subscriptions.contains { $0.id == "claude-client" } == false)
    }

    @Test("NativeQuotaEnvironment collects explicit custom Claude and Codex subscriptions from local caches")
    func nativeCustomSubscriptionsCollection() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-home-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }

        let statusDir = fakeHome.appendingPathComponent(".cache/claude/statusline")
        let codexSessions = fakeHome.appendingPathComponent(".codex-work/sessions/2026/12/04")
        try fm.createDirectory(at: statusDir, withIntermediateDirectories: true)
        try fm.createDirectory(at: codexSessions, withIntermediateDirectories: true)

        let now = Date().timeIntervalSince1970
        let claudeJSON = """
        {"rate_limits":{"seven_day":{"used_percentage":34,"resets_at":\(now + 72 * 3600)}}}
        """
        try Data(claudeJSON.utf8).write(to: statusDir.appendingPathComponent(".claude-work.json"))

        let codexLine = """
        {"timestamp":"2026-12-04T20:00:00Z","rate_limits":{"primary":{"used_percent":12,"window_minutes":10080,"resets_at":\(now + 120 * 3600)},"plan_type":"pro"}}
        """
        try Data((codexLine + "\n").utf8).write(to: codexSessions.appendingPathComponent("rollout-1.jsonl"))

        let cfg = HeadroomConfig(
            autoDiscover: false,
            subscriptions: [
                SubscriptionEntry(
                    id: "claude-work",
                    vendor: .claude,
                    label: "Work Claude",
                    subtitle: "Work",
                    configDir: "~/.claude-work"
                ),
                SubscriptionEntry(
                    id: "codex-work",
                    vendor: .codex,
                    label: "Work Codex",
                    configDir: "~/.codex-work"
                ),
            ]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: false)
        let readings = await env.collect(forceLive: false)
        #expect(readings.count == 2)

        let claude = try #require(readings.first { $0.id == "claude-work" })
        #expect(claude.name == "Work Claude")
        #expect(claude.window7d?.used == 34)

        let codex = try #require(readings.first { $0.id == "codex-work" })
        #expect(codex.name == "Work Codex")
        #expect(codex.window7d?.used == 12)
        #expect(codex.command == "CODEX_HOME=~/.codex-work codex")
    }

    @Test("Disabled Claude and Codex seats skip cache and session disk reads")
    func disabledSeatsSkipDiskReads() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-disabled-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }

        let statusDir = fakeHome.appendingPathComponent(".cache/claude/statusline")
        let codexSessions = fakeHome.appendingPathComponent(".codex/sessions/2026/12/04")
        try fm.createDirectory(at: statusDir, withIntermediateDirectories: true)
        try fm.createDirectory(at: codexSessions, withIntermediateDirectories: true)

        let now = Date().timeIntervalSince1970
        let claudeJSON = """
        {"rate_limits":{"seven_day":{"used_percentage":42,"resets_at":\(now + 72 * 3600)}}}
        """
        try Data(claudeJSON.utf8).write(to: statusDir.appendingPathComponent(".claude.json"))

        let codexLine = """
        {"timestamp":"2026-12-04T20:00:00Z","rate_limits":{"primary":{"used_percent":19,"window_minutes":10080,"resets_at":\(now + 120 * 3600)},"plan_type":"pro"}}
        """
        try Data((codexLine + "\n").utf8).write(to: codexSessions.appendingPathComponent("rollout-1.jsonl"))

        let cfg = HeadroomConfig(
            autoDiscover: false,
            disabled: ["claude", "codex"],
            subscriptions: [
                SubscriptionEntry(id: "claude", vendor: .claude, configDir: "~/.claude"),
                SubscriptionEntry(id: "codex", vendor: .codex, configDir: "~/.codex"),
            ]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: false)
        let readings = await env.collect(forceLive: false)
        #expect(readings.count == 2)
        for reading in readings {
            #expect(reading.windows.isEmpty)
            #expect(reading.ageSeconds == nil)
        }
    }

    @Test("Fast ISO timestamp parser matches UTC epoch across dates and leap years")
    func isoTimestampParserAccuracy() {
        #expect(QuotaParsers.parseISOTimestamp("1970-01-01T00:00:00Z") == 0)
        #expect(QuotaParsers.parseISOTimestamp("2024-02-29T12:34:56Z") == 1_709_210_096)
        #expect(QuotaParsers.parseISOTimestamp("2026-12-09T05:53:23Z") == 1_796_795_603)
        #expect(QuotaParsers.parseISOTimestamp("2025-02-29T00:00:00Z") == nil)
        #expect(QuotaParsers.parseISOTimestamp("2026-04-31T00:00:00Z") == nil)
        #expect(QuotaParsers.parseISOTimestamp("not-a-timestamp") == nil)
    }

    private static func utcISOString(offsetSeconds: TimeInterval) -> String {
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(secondsFromGMT: 0)
        fmt.dateFormat = "yyyy-MM-dd'T'HH:mm:ss'Z'"
        return fmt.string(from: Date(timeIntervalSinceNow: offsetSeconds))
    }

    @Test("Antigravity collector respects staleAfterSeconds, handles sub-60s TTL, and clears failure backoff on success")
    func agyRespectsStaleAfterSeconds() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-agy-ttl-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }

        let cacheDir = fakeHome.appendingPathComponent(".cache/claude")
        try fm.createDirectory(at: cacheDir, withIntermediateDirectories: true)

        let weeklyReset = Self.utcISOString(offsetSeconds: 72 * 3600)
        let shortReset = Self.utcISOString(offsetSeconds: 3 * 3600)
        let cacheURL = cacheDir.appendingPathComponent("agy-test-quota.tsv")
        let cachedTSV = """
        Gemini Models\tWeekly Limit Remaining\t70%\t\(weeklyReset)
        Gemini Models\tFive Hour Limit Remaining\t95%\t\(shortReset)
        """
        try Data(cachedTSV.utf8).write(to: cacheURL)
        // Age the cache to 400s (> old hardcoded 300s TTL, < configured 600s staleAfterSeconds)
        try fm.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -400)], ofItemAtPath: cacheURL.path)

        let invokedMarker = fakeHome.appendingPathComponent("agy-invoked")
        let fakeBin = fakeHome.appendingPathComponent("fake-agy.sh")
        let script = """
        #!/bin/sh
        touch "\(invokedMarker.path)"
        printf 'Gemini Models\\tWeekly Limit Remaining\\t50%%\\t\(weeklyReset)\\n'
        printf 'Gemini Models\\tFive Hour Limit Remaining\\t80%%\\t\(shortReset)\\n'
        """
        try Data(script.utf8).write(to: fakeBin)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeBin.path)

        let cfg = HeadroomConfig(
            staleAfterSeconds: 600,
            autoDiscover: false,
            subscriptions: [
                SubscriptionEntry(id: "agy-test", vendor: .antigravity, binary: fakeBin.path),
            ]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: true)
        let readings = await env.collect(forceLive: false)
        let seat = try #require(readings.first { $0.id == "agy-test" })
        #expect(seat.window7d?.used == 30)
        #expect(!fm.fileExists(atPath: invokedMarker.path))

        // Verify sub-60s staleAfterSeconds is honored and successful live fetch clears a prior .failed marker.
        let failedURL = URL(fileURLWithPath: cacheURL.path + ".failed")
        try Data().write(to: failedURL)
        try fm.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -30)], ofItemAtPath: cacheURL.path)

        let shortCfg = HeadroomConfig(
            staleAfterSeconds: 10,
            autoDiscover: false,
            subscriptions: [
                SubscriptionEntry(id: "agy-test", vendor: .antigravity, binary: fakeBin.path),
            ]
        )
        try shortCfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        // Forced live refresh recovers from failure backoff and removes the .failed marker.
        let forced = await env.collect(forceLive: true)
        let forcedSeat = try #require(forced.first { $0.id == "agy-test" })
        #expect(forcedSeat.window7d?.used == 50)
        #expect(fm.fileExists(atPath: invokedMarker.path))
        #expect(!fm.fileExists(atPath: failedURL.path))

        // A subsequent non-forced refresh after 30s (> 10s staleAfterSeconds) invokes the binary again.
        try fm.removeItem(at: invokedMarker)
        try fm.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -30)], ofItemAtPath: cacheURL.path)
        _ = await env.collect(forceLive: false)
        #expect(fm.fileExists(atPath: invokedMarker.path))
    }

    @Test("Disabled Antigravity profile preserves both primary and auxiliary pool stubs without disk reads")
    @MainActor
    func disabledAgyPreservesAuxiliaryPoolStub() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-agy-disabled-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }

        let cacheDir = fakeHome.appendingPathComponent(".cache/claude")
        try fm.createDirectory(at: cacheDir, withIntermediateDirectories: true)

        let weeklyReset = Self.utcISOString(offsetSeconds: 72 * 3600)
        let cacheURL = cacheDir.appendingPathComponent("agy-test-quota.tsv")
        let tsv = """
        Gemini Models\tWeekly Limit Remaining\t70%\t\(weeklyReset)
        Claude and GPT models\tWeekly Limit Remaining\t60%\t\(weeklyReset)
        """
        try Data(tsv.utf8).write(to: cacheURL)

        let invokedMarker = fakeHome.appendingPathComponent("agy-disabled-invoked")
        let fakeBin = fakeHome.appendingPathComponent("fake-agy-disabled.sh")
        try Data("#!/bin/sh\ntouch \"\(invokedMarker.path)\"\nexit 1\n".utf8).write(to: fakeBin)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeBin.path)

        let cfg = HeadroomConfig(
            autoDiscover: false,
            disabled: ["agy-test", "agy-test-claude"],
            subscriptions: [
                SubscriptionEntry(id: "agy-test", vendor: .antigravity, binary: fakeBin.path),
            ]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: true)
        let readings = await env.collect(forceLive: false)
        #expect(readings.count == 2)
        let primary = try #require(readings.first { $0.id == "agy-test" })
        let aux = try #require(readings.first { $0.id == "agy-test-claude" })
        #expect(primary.windows.isEmpty)
        #expect(primary.ageSeconds == nil)
        #expect(!primary.isAuxiliaryPool)
        #expect(aux.windows.isEmpty)
        #expect(aux.ageSeconds == nil)
        #expect(aux.isAuxiliaryPool)
        #expect(!fm.fileExists(atPath: invokedMarker.path))

        let model = HeadroomModel(environment: env, store: InMemoryPreferencesStore())
        await model.refresh(forceLive: false).value
        let managed = model.managedSubscriptions
        #expect(managed.first(where: { $0.id == "agy-test" })?.isEnabled == false)
        #expect(managed.first(where: { $0.id == "agy-test-claude" })?.isEnabled == false)
    }

    @Test("Codex rollout entries without rate-limit windows don't make an older reading look fresh")
    func codexEmptyRateLimitsDoNotRefreshAge() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-codex-empty-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }

        let codexSessions = fakeHome.appendingPathComponent(".codex/sessions/2026/12/09")
        try fm.createDirectory(at: codexSessions, withIntermediateDirectories: true)

        let now = Date().timeIntervalSince1970
        let realLine = """
        {"timestamp":"\(Self.utcISOString(offsetSeconds: -5 * 3600))","rate_limits":{"primary":{"used_percent":10,"window_minutes":10080,"resets_at":\(now + 72 * 3600)},"plan_type":"pro"}}
        """
        let emptyLine = """
        {"timestamp":"\(Self.utcISOString(offsetSeconds: -30))","rate_limits":{"limit_id":"codex","primary":null,"secondary":null,"plan_type":null,"rate_limit_reached_type":null}}
        """
        try Data((realLine + "\n").utf8).write(to: codexSessions.appendingPathComponent("rollout-1.jsonl"))
        try Data((emptyLine + "\n").utf8).write(to: codexSessions.appendingPathComponent("rollout-2.jsonl"))

        let cfg = HeadroomConfig(
            autoDiscover: false,
            subscriptions: [SubscriptionEntry(id: "codex", vendor: .codex, configDir: "~/.codex")]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: false)
        let seat = try #require(await env.collect(forceLive: false).first { $0.id == "codex" })
        #expect(seat.window7d?.used == 10)
        #expect(seat.subtitle == "Pro")
        let age = try #require(seat.ageSeconds)
        #expect(age > 4 * 3600)
    }

    @Test("Codex live query keeps app-server stdin open until the rate-limits reply arrives")
    func codexAppServerKeepsStdinOpen() async throws {
        let fm = FileManager.default
        let fakeHome = fm.temporaryDirectory.appendingPathComponent("headroom-codex-live-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: fakeHome) }
        try fm.createDirectory(at: fakeHome.appendingPathComponent(".codex"), withIntermediateDirectories: true)

        // Mimics current `codex app-server`: the reply comes after a short delay, and closing stdin
        // shuts the server down without answering queued requests.
        let weeklyReset = Int(Date().timeIntervalSince1970) + 72 * 3600
        let fakeBin = fakeHome.appendingPathComponent("fake-codex.sh")
        let script = """
        #!/bin/sh
        reply=""
        while IFS= read -r line; do
          case "$line" in
            *'"id":2'*)
              (sleep 0.3; echo '{"id":2,"result":{"rateLimits":{"planType":"pro","primary":{"usedPercent":14,"windowDurationMins":10080,"resetsAt":\(weeklyReset)}}}}') &
              reply=$!
              ;;
          esac
        done
        [ -n "$reply" ] && kill "$reply" 2>/dev/null
        exit 0
        """
        try Data(script.utf8).write(to: fakeBin)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeBin.path)

        let cfg = HeadroomConfig(
            autoDiscover: false,
            subscriptions: [
                SubscriptionEntry(id: "codex", vendor: .codex, configDir: "~/.codex", binary: fakeBin.path),
            ]
        )
        try cfg.save(to: HeadroomConfig.defaultConfigURL(home: fakeHome))

        let env = NativeQuotaEnvironment(homeURL: fakeHome, allowLiveCLI: true)
        let seat = try #require(await env.collect(forceLive: true).first { $0.id == "codex" })
        #expect(seat.window7d?.used == 14)
        #expect(seat.subtitle == "Pro")

        let cacheDir = fakeHome.appendingPathComponent(".cache/claude")
        #expect(fm.fileExists(atPath: cacheDir.appendingPathComponent("codex-limits.json").path))
        #expect(!fm.fileExists(atPath: cacheDir.appendingPathComponent("codex-limits.json.failed").path))
    }
}
