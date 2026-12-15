import Foundation

/// Fixed sample data for `--demo` and screenshots: zero personal data, no child processes.
public enum DemoData {
    public static let referenceNow: TimeInterval = 1_796_410_800

    /// A `schema: 1` envelope shaped exactly like `thebees headroom --cloud-only --json`.
    public static let envelopeJSON = """
    {"schema":1,"now":1796410800,"configured":true,"daily_pct":14,"floor_pct":5,"refresh_minutes":10,"best":"codex:~/.codex",\
    "vendors":[{"vendor":"google","account_id":"agy:default:Gemini Models"},\
    {"vendor":"anthropic","account_id":"claude:claude"},{"vendor":"openai","account_id":"codex:~/.codex"}],\
    "accounts":[\
    {"id":"agy:default:Gemini Models","name":"agy","subtitle":"agy, agy-worker","vendor":"google","kind":"agy",\
    "meter":"agy","seats":["agy","agy-worker"],"seat_scores":[\
    {"seat":"agy","score":6.6,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":180,"reading_at":1796410620,"busy":false,"refresh_failed":false},\
    {"seat":"agy-worker","score":3.3,"state":"ok","reason":null,"weight":0.5,"reserve_pct":null,"blocked":false,"age_s":180,"reading_at":1796410620,"busy":false,"refresh_failed":false}],\
    "windows":[{"length_h":168,"used":45,"left_h":83,"resets_at":1796709600,"rolled":false},\
    {"length_h":5,"used":5,"left_h":3.37,"resets_at":1796422932,"rolled":false}],"limits":{},\
    "state":"ok","reason":null,"score":6.6,"reserve_pct":null,"blocked":false,"busy":false,"refresh_failed":false,"rolled":false,\
    "age_s":180,"reading_at":1796410620,"source":"live","note":"","command":"agy"},\
    {"id":"claude:claude","name":"claude","subtitle":"","vendor":"anthropic","kind":"claude","meter":"claude",\
    "seats":["claude"],"seat_scores":[\
    {"seat":"claude","score":12.6,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":180,"reading_at":1796410620,"busy":false,"refresh_failed":false}],\
    "windows":[{"length_h":168,"used":81,"left_h":10.92,"resets_at":1796450112,"rolled":false}],\
    "limits":{"sonnet":{"length_h":168,"used":18,"left_h":10.92,"resets_at":1796450112,"rolled":false,"score":75.6}},\
    "state":"ok","reason":null,"score":12.6,"reserve_pct":null,"blocked":false,"busy":false,"refresh_failed":false,"rolled":false,\
    "age_s":180,"reading_at":1796410620,"source":"session","note":"","command":"claude"},\
    {"id":"claude:claude-pro","name":"claude-pro","subtitle":"","vendor":"anthropic","kind":"claude",\
    "meter":"claude","seats":["claude-pro"],"seat_scores":[\
    {"seat":"claude-pro","score":-10.2,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":220,"reading_at":1796410580,"busy":false,"refresh_failed":false}],\
    "windows":[{"length_h":168,"used":91,"left_h":32.9,"resets_at":1796529240,"rolled":false}],\
    "limits":{"sonnet":{"length_h":168,"used":23,"left_h":32.9,"resets_at":1796529240,"rolled":false,"score":57.8}},\
    "state":"ok","reason":null,"score":-10.2,"reserve_pct":null,"blocked":false,"busy":false,"refresh_failed":false,"rolled":false,\
    "age_s":220,"reading_at":1796410580,"source":"live","note":"","command":"claude-pro"},\
    {"id":"claude:claude-team","name":"claude-team","subtitle":"","vendor":"anthropic","kind":"claude",\
    "meter":"claude","seats":["claude-team"],"seat_scores":[\
    {"seat":"claude-team","score":null,"state":"throttled","reason":"reserve","weight":0.5,"reserve_pct":80,\
    "blocked":false,"age_s":420,"reading_at":1796410380,"busy":false,"refresh_failed":false}],\
    "windows":[{"length_h":5,"used":1,"left_h":4.25,"resets_at":1796426100,"rolled":false},\
    {"length_h":168,"used":81,"left_h":12.92,"resets_at":1796457312,"rolled":false}],\
    "limits":{"sonnet":{"length_h":168,"used":29,"left_h":12.92,"resets_at":1796457312,"rolled":false,"score":63.5}},\
    "state":"throttled","reason":"reserve","score":null,"reserve_pct":80,"blocked":false,"busy":false,\
    "rolled":false,"age_s":420,"reading_at":1796410380,"source":"live","note":"19% left is inside the 80% reserve",\
    "command":"claude-team"},\
    {"id":"codex:~/.codex","name":"codex","subtitle":"","vendor":"openai","kind":"codex","meter":"codex",\
    "seats":["codex"],"seat_scores":[\
    {"seat":"codex","score":14.0,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":220,"reading_at":1796410580,"busy":false,"refresh_failed":false}],\
    "windows":[{"length_h":168,"used":1,"left_h":145.7,"resets_at":1796935320,"rolled":false}],"limits":{},\
    "state":"ok","reason":null,"score":14.0,"reserve_pct":null,"blocked":false,"busy":false,"refresh_failed":false,"rolled":false,\
    "age_s":220,"reading_at":1796410580,"source":"session","note":"","command":"codex"}]}
    """
}

public struct DemoQuotaClient: QuotaClient {
    public init() {}

    public func fetch(forceLive: Bool, thebeesPath: String) async -> QuotaFetch {
        QuotaFetch(result: HeadroomEnvelope.decode(from: Data(DemoData.envelopeJSON.utf8)))
    }

    public func configFileURL() async -> URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/thebees/config.yaml")
    }
}

public struct DemoSpeedEnvironment: SpeedEnvironment {
    public init() {}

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
            collectedAt: DemoData.referenceNow
        )
    }
}
