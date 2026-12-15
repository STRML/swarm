import Foundation
import Testing
@testable import HeadroomCore

@Suite("QuotaParsers")
struct QuotaParsersTests {
    @Test("Rolls passed reset timestamps forward by whole periods and zeroes usage")
    func windowRollForward() {
        let now: TimeInterval = 1_800_000_000
        let expired = now - (168 * 3600) - 600 // 1 week + 10 min ago
        let w = QuotaWindow.normalized(used: 92, lengthHours: 168, resetsAt: expired, now: now)
        #expect(w.rolled == true)
        #expect(w.used == 0)
        #expect(w.resetsAt != nil)
        #expect((w.resetsAt ?? 0) > now)
        #expect((w.resetsAt ?? 0) - now <= 168 * 3600)
    }

    @Test("Parses Claude statusline JSON with 5h, 7d, and per-model weekly windows")
    func parseClaudeStatusJSON() throws {
        let now: TimeInterval = 1_796_410_800
        let json = """
        {
          "rate_limits": {
            "five_hour": {"used_percentage": 12, "resets_at": \(now + 7200)},
            "seven_day": {"used_percentage": 81, "resets_at": \(now + 36000)},
            "seven_day_sonnet": {"used_percentage": 18, "resets_at": \(now + 36000)}
          }
        }
        """
        let limits = try #require(QuotaParsers.parseClaudeStatusJSON(Data(json.utf8), now: now))
        #expect(limits.fiveHour?.used == 12)
        #expect(limits.sevenDay?.used == 81)
        #expect(limits.extraLabel == "Sonnet 18%")
    }

    @Test("Parses `claude -p /usage` CLI text output")
    func parseClaudeUsageText() throws {
        let now: TimeInterval = 1_796_410_800 // Dec 4 2026
        let text = """
        Current session: 21% used · resets Dec 4 at 6:30pm (America/New_York)
        Current week (all models): 40% used · resets Dec 7 at 4pm (America/New_York)
        Current week (sonnet): 4% used · resets Dec 8 at 10am (America/New_York)
        """
        let limits = try #require(QuotaParsers.parseClaudeUsageOutput(text, now: now))
        #expect(limits.fiveHour?.used == 21)
        #expect(limits.sevenDay?.used == 40)
        #expect(limits.extraLabel == "Sonnet 4%")
        #expect(limits.fiveHour?.resetsAt != nil)
        #expect(limits.sevenDay?.resetsAt != nil)
    }

    @Test("Keeps the reset time when /usage puts a pace segment before it")
    func parseClaudeUsageTextWithPaceSegment() throws {
        let now: TimeInterval = 1_797_353_514 // Dec 15 2026 11:51 America/New_York
        let text = """
        You are currently using your subscription to power your Claude Code usage

        Current week (all models): 1% used · day 3 of 7 · resets Dec 19 at 11pm (America/New_York)
        Current week (Fable): 2% used · resets Dec 19 at 11pm (America/New_York)
        """
        let limits = try #require(QuotaParsers.parseClaudeUsageOutput(text, now: now))
        #expect(limits.fiveHour == nil)
        #expect(limits.sevenDay?.used == 1)
        #expect(limits.sevenDay?.resetsAt == 1_797_739_200)
        #expect(limits.extraLabel == "Fable 2%")
    }

    @Test("A live reading with no reset takes the status line's reset while it is still ahead")
    func fillsMissingResetFromStatusLine() {
        let now: TimeInterval = 1_797_353_514
        let live = QuotaParsers.ClaudeLimits(
            fiveHour: QuotaWindow(used: 30, lengthHours: 5, resetsAt: nil),
            sevenDay: QuotaWindow(used: 1, lengthHours: 168, resetsAt: nil)
        )
        let status = QuotaParsers.ClaudeLimits(
            fiveHour: QuotaWindow.normalized(used: 80, lengthHours: 5, resetsAt: now - 60, now: now),
            sevenDay: QuotaWindow(used: 0, lengthHours: 168, resetsAt: 1_797_739_200)
        )
        let filled = live.fillingMissingResets(from: status, now: now)
        #expect(filled.sevenDay == QuotaWindow(used: 1, lengthHours: 168, resetsAt: 1_797_739_200))
        #expect(filled.fiveHour?.resetsAt == nil)
        #expect(filled.fiveHour?.used == 30)
    }

    @Test("Parses Codex app-server JSON-RPC reply")
    func parseCodexAppServer() throws {
        let now: TimeInterval = 1_796_410_800
        let line = """
        {"id":2,"result":{"rateLimits":{"planType":"self_serve_business_prolite","primary":{"usedPercent":1,"windowDurationMins":10080,"resetsAt":\(now + 500000)},"secondary":{"usedPercent":7,"windowDurationMins":300,"resetsAt":\(now + 9000)}}}}
        """
        let reading = try #require(QuotaParsers.parseCodexAppServerReply(line, now: now))
        #expect(reading.planType == "self_serve_business_prolite")
        #expect(reading.windows.count == 2)
        #expect(reading.windows[0].used == 1)
        #expect(reading.windows[1].used == 7)
    }

    @Test("Skips Codex rollout rate_limits entries that carry no windows")
    func parseCodexRolloutSkipsEmptyRateLimits() throws {
        let now: TimeInterval = 1_796_410_800
        let rollout = """
        {"timestamp":"2026-12-09T08:03:29Z","type":"event_msg","payload":{"type":"token_count","rate_limits":{"limit_id":"codex","primary":{"used_percent":10.0,"window_minutes":10080,"resets_at":\(now + 72 * 3600)},"secondary":null,"plan_type":"pro","rate_limit_reached_type":null}}}
        {"timestamp":"2026-12-09T11:10:36Z","type":"event_msg","payload":{"type":"token_count","rate_limits":{"limit_id":"codex","limit_name":null,"primary":null,"secondary":null,"credits":null,"plan_type":null,"rate_limit_reached_type":null}}}
        """
        let readings = QuotaParsers.parseCodexRolloutData(Data(rollout.utf8), now: now)
        #expect(readings.count == 1)
        let reading = try #require(readings.first)
        #expect(reading.windows.first?.used == 10)
        #expect(reading.planType == "pro")
    }

    @Test("Parses Antigravity `agy -p /quota` TSV with two pools and 1970 unstarted window")
    func parseAgyTSV() {
        let now: TimeInterval = 1_796_410_800
        let tsv = """
        Gemini Models\tWeekly Limit Remaining\t55%\t2026-12-08T01:00:00Z
        Gemini Models\tFive Hour Limit Remaining\t95%\t2026-12-04T22:20:00Z
        Claude and GPT models\tWeekly Limit Remaining\t48%\t2026-12-07T21:00:00Z
        Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z
        """
        let pools = QuotaParsers.parseAgyQuotaTSV(tsv, now: now)
        #expect(pools.count == 2)
        #expect(pools[0].suffix == "")
        #expect(pools[0].isAuxiliary == false)
        #expect(pools[0].windows[0].used == 45)
        #expect(pools[0].windows[1].used == 5)
        #expect(pools[1].suffix == "-claude")
        #expect(pools[1].isAuxiliary == true)
        #expect(pools[1].windows[0].used == 52)
        #expect(pools[1].windows[1].used == 0)
        #expect(pools[1].windows[1].resetsAt == nil)
        #expect(pools[1].windows[1].isActiveShortWindow == false)
    }
}
