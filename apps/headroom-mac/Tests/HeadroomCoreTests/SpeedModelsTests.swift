import Foundation
import Testing
@testable import HeadroomCore

@Suite("SpeedModels")
struct SpeedModelsTests {
    @Test("Decodes real search-sessions speed --json output including optional and null fields")
    func decodesRealJson() {
        let json = """
        {
          "since_day": "2026-11-25",
          "until_day": "",
          "total_steps": 152452,
          "scan": {
            "files_discovered": 14,
            "files_parsed": 3,
            "samples_written": 120,
            "elapsed_ms": 215
          },
          "models": [
            {
              "harness": "agy",
              "model": "gemini-4-hydrogen-medium",
              "overall": {
                "steps": 1130,
                "decode_tok_s": 284.9,
                "method": "ols",
                "r2": 0.966,
                "ttft_sec": 2.0,
                "e2e_large_tok_s": 249.1,
                "e2e_large_steps": 188,
                "total_output_tokens": 1293716
              },
              "latest_day": "2026-12-08",
              "latest_decode_tok_s": 294.9,
              "baseline_decode_tok_s": 286.5,
              "delta_pct": 2.94,
              "daily": [
                {
                  "day": "2026-12-06",
                  "metrics": {
                    "steps": 307,
                    "decode_tok_s": 261.2,
                    "method": "ols",
                    "r2": 0.97,
                    "ttft_sec": 2.0,
                    "e2e_large_tok_s": 228.8,
                    "e2e_large_steps": 60,
                    "total_output_tokens": 397387
                  }
                },
                {
                  "day": "2026-12-08",
                  "metrics": {
                    "steps": 285,
                    "decode_tok_s": 294.9,
                    "method": "ols",
                    "r2": 0.96,
                    "ttft_sec": 2.0,
                    "e2e_large_tok_s": 261.7,
                    "e2e_large_steps": 51,
                    "total_output_tokens": 322797
                  }
                }
              ],
              "context_ttft": [
                { "label": "0–100k", "steps": 50, "median_sec": 2.0 },
                { "label": "100–250k", "steps": 115, "median_sec": 2.4 }
              ]
            },
            {
              "harness": "omp",
              "model": "deepseek-flash",
              "provider": "local",
              "overall": {
                "steps": 45,
                "decode_tok_s": 195.0,
                "method": "e2e",
                "r2": null,
                "ttft_sec": null,
                "e2e_large_tok_s": null,
                "e2e_large_steps": 0,
                "total_output_tokens": 41000
              },
              "latest_day": "2026-12-08",
              "latest_decode_tok_s": null,
              "baseline_decode_tok_s": null,
              "delta_pct": null,
              "daily": [],
              "context_ttft": []
            }
          ]
        }
        """

        let snapshot = SpeedSnapshot.decode(from: Data(json.utf8), collectedAt: 1_796_410_800)
        #expect(snapshot != nil)
        guard let snapshot else { return }

        #expect(snapshot.sinceDay == "2026-11-25")
        #expect(snapshot.totalSteps == 152_452)
        #expect(snapshot.scan.filesParsed == 3)
        #expect(snapshot.models.count == 2)
        #expect(snapshot.harnessCount == 2)

        let first = snapshot.models[0]
        #expect(first.id == "agy:gemini-4-hydrogen-medium")
        #expect(first.provider == "")
        #expect(first.displayRate == 294.9)
        #expect(first.isApproximate == false)
        #expect(first.contextTtft.count == 2)

        let second = snapshot.models[1]
        #expect(second.provider == "local")
        #expect(second.displayRate == 195.0)
        #expect(second.isApproximate == true)
        #expect(second.deltaPct == nil)

        // Day slots fill the gap between 2026-12-06 and 2026-12-08.
        #expect(snapshot.daySlots(maxSlots: 14) == ["2026-12-06", "2026-12-07", "2026-12-08"])
    }

    @Test("topModels selects highest-step daily drivers and orders them fastest-first")
    func topModelsSelectionAndSorting() {
        func model(_ harness: String, _ name: String, steps: Int, rate: Double, ttft: Double? = 2.0) -> ModelSpeedSummary {
            ModelSpeedSummary(
                harness: harness,
                model: name,
                overall: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: ttft),
                latestDecodeTokS: rate
            )
        }

        let snap = SpeedSnapshot(
            sinceDay: "2026-11-25",
            totalSteps: 50_000,
            models: [
                model("agy", "gemini-4-hydrogen-low", steps: 8, rate: 310, ttft: 1.8),
                model("agy", "gemini-4-hydrogen-high", steps: 7_300, rate: 267, ttft: 2.0),
                model("agy", "gemini-4-hydrogen-tiered-high", steps: 8_300, rate: 261, ttft: 3.0),
                model("agy", "gemini-4-neon-high", steps: 36_000, rate: 182, ttft: 5.0),
                model("claude", "claude-sonnet-5-5", steps: 22_000, rate: 177, ttft: 1.5),
                model("claude", "claude-opus-5-5", steps: 25_000, rate: 127, ttft: 1.7),
                model("codex", "gpt-6.2-astra", steps: 15_000, rate: 52, ttft: 4.6),
            ],
            collectedAt: 100
        )

        let top = snap.topModels(limit: 4)
        // Top 4 by steps: neon-high (36k), opus (25k), sonnet (22k), astra (15k) — NOT the 8-step outlier!
        // Ordered fastest-first:
        #expect(top.map(\.model) == [
            "gemini-4-neon-high",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
            "gpt-6.2-astra",
        ])

        // Model sort groups base models and orders effort levels (low -> high -> tiered-high).
        let byModel = snap.sortedModels(by: .model).map(\.model)
        #expect(byModel == [
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-tiered-high",
            "gemini-4-neon-high",
            "gpt-6.2-astra",
        ])

        // TTFT sort orders fastest first-token latency first.
        let byTtft = snap.sortedModels(by: .ttft).map(\.model)
        #expect(byTtft.first == "claude-sonnet-5-5")
        #expect(byTtft.last == "gemini-4-neon-high")
    }

    @Test("Formatting helpers handle rates, deltas, TTFT, and step counts")
    func formatting() {
        #expect(SpeedFormatting.rate(294.6) == "295 t/s")
        #expect(SpeedFormatting.rate(119.8, approximate: true) == "~120 t/s")
        #expect(SpeedFormatting.delta(27.4) == "+27% ▲")
        #expect(SpeedFormatting.delta(-11.2) == "-11% ▼")
        #expect(SpeedFormatting.delta(1.4) == "+1% ·")
        #expect(SpeedFormatting.delta(nil) == "—")
        #expect(SpeedFormatting.ttft(0.42) == "420ms")
        #expect(SpeedFormatting.ttft(2.04) == "2.0s")
        #expect(SpeedFormatting.ttft(43.2) == "43s")
        #expect(SpeedFormatting.ttft(nil) == "—")
        #expect(SpeedFormatting.steps(152_452) == "152k")
        #expect(SpeedFormatting.steps(36_387) == "36.4k")
        #expect(SpeedFormatting.steps(1_125) == "1,125")
        #expect(SpeedFormatting.steps(42) == "42")
        #expect(SpeedFormatting.shortDay("2026-12-08") == "12-08")
    }

    @Test("HeadroomModel hides speed when tool is unavailable and loads/expands when present")
    @MainActor
    func modelSpeedLifecycle() async {
        // 1. Environment without search-sessions: zero speed data.
        let noSpeedModel = HeadroomModel(environment: NoSpeedQuotaEnvironment(), store: InMemoryPreferencesStore())
        await noSpeedModel.refreshSpeed(forceSync: false).value
        #expect(noSpeedModel.hasSpeedData == false)
        #expect(noSpeedModel.visibleSpeedModels.isEmpty)
        #expect(noSpeedModel.canExpandSpeed == false)

        // 2. Demo environment with search-sessions: loads 8 models, shows top 6 collapsed, expands to all 8.
        let demoModel = HeadroomModel(environment: DemoQuotaEnvironment(), store: InMemoryPreferencesStore())
        demoModel.open()
        await demoModel.refreshSpeed(forceSync: false).value
        #expect(demoModel.hasSpeedData == true)
        #expect(demoModel.canExpandSpeed == true)
        #expect(demoModel.visibleSpeedModels.count == 6)

        demoModel.speedExpanded = true
        #expect(demoModel.visibleSpeedModels.count == 8)

        let firstID = demoModel.visibleSpeedModels[0].id
        demoModel.toggleSpeedModelDetail(firstID)
        #expect(demoModel.expandedSpeedModelID == firstID)
        #expect(demoModel.expandedSpeedDailyRowCount == 7)

        demoModel.close()
        #expect(demoModel.speedExpanded == false)
        #expect(demoModel.expandedSpeedModelID == nil)
    }

    @Test("HeadroomModel uses fast no-sync paint then respects sync TTL unless forced")
    @MainActor
    func twoPhaseAndTTLRefresh() async {
        let env = CountingSpeedEnvironment()
        let model = HeadroomModel(environment: env, store: InMemoryPreferencesStore())

        // Initial load: calls fast no-sync once, then background sync once.
        await model.refreshSpeed(forceSync: false).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 1)
        #expect(model.hasSpeedData == true)

        // Re-opening within TTL skips both no-sync (already populated) and sync.
        await model.refreshSpeed(forceSync: false).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 1)

        // Force sync (⌘R) bypasses TTL and runs incremental sync.
        await model.refreshSpeed(forceSync: true).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 2)
    }
}

private struct NoSpeedQuotaEnvironment: QuotaEnvironment {
    func collect(forceLive: Bool) async -> [SeatReading] { [] }
    func loadConfig() -> HeadroomConfig { .default }
    func saveConfig(_ config: HeadroomConfig) throws {}
    func now() -> TimeInterval { 1_796_410_800 }
    func configFileURL() -> URL { URL(fileURLWithPath: "/tmp/headroom-nospeed.json") }
}

private final class CountingSpeedEnvironment: QuotaEnvironment, @unchecked Sendable {
    private let lock = NSLock()
    private var _noSyncCalls = 0
    private var _syncCalls = 0

    var noSyncCalls: Int {
        lock.lock()
        defer { lock.unlock() }
        return _noSyncCalls
    }

    var syncCalls: Int {
        lock.lock()
        defer { lock.unlock() }
        return _syncCalls
    }

    func collect(forceLive: Bool) async -> [SeatReading] { [] }
    func loadConfig() -> HeadroomConfig { .default }
    func saveConfig(_ config: HeadroomConfig) throws {}
    func now() -> TimeInterval { 1_796_410_800 }
    func configFileURL() -> URL { URL(fileURLWithPath: "/tmp/headroom-counting.json") }
    func isSpeedToolAvailable() -> Bool { true }

    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? {
        recordCall(allowSync: allowSync)
        return SpeedSnapshot(
            sinceDay: "2026-12-01",
            totalSteps: 500,
            models: [
                ModelSpeedSummary(
                    harness: "agy",
                    model: "gemini-4-neon-high",
                    overall: SpeedRateMetrics(steps: 500, decodeTokS: 180, method: .ols, ttftSec: 4.5),
                    latestDecodeTokS: allowSync ? 185 : 180
                ),
            ],
            collectedAt: now()
        )
    }

    private func recordCall(allowSync: Bool) {
        lock.withLock {
            if allowSync {
                _syncCalls += 1
            } else {
                _noSyncCalls += 1
            }
        }
    }
}
