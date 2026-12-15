import Foundation
import Testing
@testable import HeadroomCore

@Suite("HeadroomScorer")
struct HeadroomScorerTests {
    @Test("Scores expiring seat higher than freshly reset seat")
    func prefersExpiringSeat() {
        let now: TimeInterval = 1_800_000_000
        let expiringSoon = SeatReading(
            id: "claude-a",
            vendor: .claude,
            name: "claude-a",
            subtitle: "A",
            windows: [QuotaWindow(used: 50, lengthHours: 168, resetsAt: now + 24 * 3600)],
            command: "claude"
        )
        let justReset = SeatReading(
            id: "claude-b",
            vendor: .claude,
            name: "claude-b",
            subtitle: "B",
            windows: [QuotaWindow(used: 5, lengthHours: 168, resetsAt: now + 160 * 3600)],
            command: "claude"
        )

        let snap = HeadroomScorer.score(readings: [expiringSoon, justReset], config: .default, now: now)
        #expect(snap.bestSeat?.id == "claude-a")
        // expiringSoon: 50% free - 14%/day * 1 day = +36%
        // justReset: 95% free - 14%/day * 6.67d = +1.7%
        if case let .available(effA, _) = snap.seats.first(where: { $0.id == "claude-a" })?.score,
           case let .available(effB, _) = snap.seats.first(where: { $0.id == "claude-b" })?.score {
            #expect(effA > effB + 30)
        } else {
            Issue.record("Expected both seats to be available")
        }
    }

    @Test("Enforces weekly reserve floor and drain-before deferral policies")
    func enforcesReserveAndDeferral() {
        let now: TimeInterval = 1_800_000_000
        let config = HeadroomConfig(
            dailyPacePct: 14,
            floorPct: 5,
            seats: [
                "claude": SeatPolicy(deferWhileUsable: "claude-drain"),
                "claude-team": SeatPolicy(weight: 0.5, weeklyReservePct: 80),
            ],
            vendorBonus: ["antigravity": 15]
        )

        let readings = [
            SeatReading(
                id: "claude", vendor: .claude, name: "claude", subtitle: "Personal",
                windows: [QuotaWindow(used: 20, lengthHours: 168, resetsAt: now + 24 * 3600)],
                command: "claude"
            ),
            SeatReading(
                id: "claude-drain", vendor: .claude, name: "claude-drain", subtitle: "Drain",
                windows: [QuotaWindow(used: 90, lengthHours: 168, resetsAt: now + 48 * 3600)],
                command: "claude-drain"
            ),
            SeatReading(
                id: "claude-team", vendor: .claude, name: "claude-team", subtitle: "Team",
                windows: [QuotaWindow(used: 25, lengthHours: 168, resetsAt: now + 24 * 3600)], // 75% free <= 80% reserve
                command: "claude-team"
            ),
            SeatReading(
                id: "agy", vendor: .antigravity, name: "agy", subtitle: "Gemini",
                windows: [
                    QuotaWindow(used: 45, lengthHours: 168, resetsAt: now + 83 * 3600),
                    QuotaWindow(used: 5, lengthHours: 5, resetsAt: now + 3 * 3600),
                ],
                command: "agy"
            ),
        ]

        let snap = HeadroomScorer.score(readings: readings, config: config, now: now)
        #expect(snap.bestSeat?.id == "agy")
        let claude = snap.seats.first(where: { $0.id == "claude" })
        #expect(claude?.score.badgeText == "deferred")
        #expect(claude?.inlineNote == "waits for claude-drain")
        #expect(claude?.detailNote.contains("+66%") == true)
        #expect(snap.seats.first(where: { $0.id == "claude-team" })?.score.isReserved == true)
        #expect(snap.seats.first(where: { $0.id == "claude-team" })?.score.badgeText == "reserve")
    }

    @Test("Displays raw projected headroom in badges while ranking by policy-adjusted score")
    func separatesRawDisplayFromEffectiveRanking() {
        let now: TimeInterval = 1_800_000_000
        let config = HeadroomConfig(
            dailyPacePct: 14,
            floorPct: 5,
            seats: [
                "claude-rush": SeatPolicy(subtitle: "Team · 80% res", weight: 0.5, weeklyReservePct: 80),
            ],
            vendorBonus: ["antigravity": 10]
        )

        let readings = [
            // agy: 91% free - 14 * (146/24) = +5.83% raw, +15.83 effective
            SeatReading(
                id: "agy", vendor: .antigravity, name: "agy", subtitle: "Gemini",
                windows: [QuotaWindow(used: 9, lengthHours: 168, resetsAt: now + 146 * 3600)],
                command: "agy"
            ),
            // claude-sigint: 98% free - 14 * (152/24) = +9.33% raw, +9.33 effective
            SeatReading(
                id: "claude-sigint", vendor: .claude, name: "claude-sigint", subtitle: "Ultra",
                windows: [QuotaWindow(used: 2, lengthHours: 168, resetsAt: now + 152 * 3600)],
                command: "claude-sigint"
            ),
            // claude-rush: 91% free (11% above 80% res) - 2.8 * (132/24) = -4.40% raw, -8.80 effective
            SeatReading(
                id: "claude-rush", vendor: .claude, name: "claude-rush", subtitle: "Team · 80% res",
                windows: [QuotaWindow(used: 9, lengthHours: 168, resetsAt: now + 132 * 3600)],
                command: "claude-rush"
            ),
        ]

        let snap = HeadroomScorer.score(readings: readings, config: config, now: now)
        #expect(snap.bestSeat?.id == "agy")

        let agy = snap.seats.first(where: { $0.id == "agy" })
        #expect(agy?.score.badgeText == "+6%")
        #expect(agy?.inlineNote == "+10 pref")
        #expect(agy?.detailNote.contains("rank +16") == true)

        let rush = snap.seats.first(where: { $0.id == "claude-rush" })
        #expect(rush?.score.badgeText == "-4%")
        #expect(rush?.inlineNote == "0.5×")
        #expect(rush?.detailNote.contains("rank -9") == true)
    }

    @Test("Ranks purely by effective score without hidden vendor tier penalty")
    func noHiddenVendorTierPenalty() {
        let now: TimeInterval = 1_800_000_000
        let readings = [
            // claude: 80% free - 14 * 4.86d = +12.0%
            SeatReading(
                id: "claude", vendor: .claude, name: "claude", subtitle: "Personal",
                windows: [QuotaWindow(used: 20, lengthHours: 168, resetsAt: now + 116.57 * 3600)],
                command: "claude"
            ),
            // agy: 77% free - 14 * 4.86d = +9.0%
            SeatReading(
                id: "agy", vendor: .antigravity, name: "agy", subtitle: "Gemini",
                windows: [QuotaWindow(used: 23, lengthHours: 168, resetsAt: now + 116.57 * 3600)],
                command: "agy"
            ),
        ]

        let snap = HeadroomScorer.score(readings: readings, config: .default, now: now)
        #expect(snap.bestSeat?.id == "claude")
    }

    @Test("Short 5h window under floor throttles seat even when 7d has room")
    func fiveHourWindowGatesSeat() {
        let now: TimeInterval = 1_800_000_000
        let gated = SeatReading(
            id: "agy",
            vendor: .antigravity,
            name: "agy",
            subtitle: "Gemini",
            windows: [
                QuotaWindow(used: 10, lengthHours: 168, resetsAt: now + 48 * 3600),
                QuotaWindow(used: 97, lengthHours: 5, resetsAt: now + 2 * 3600),
            ],
            command: "agy"
        )
        let snap = HeadroomScorer.score(readings: [gated], config: .default, now: now)
        #expect(snap.bestSeat == nil)
        #expect(snap.seats.first?.score.isReady == false)
    }
}
