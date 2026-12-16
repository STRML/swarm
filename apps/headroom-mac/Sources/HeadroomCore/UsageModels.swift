import Foundation

/// Display names for the open `vendor` string `thebees` reports. Unknown vendors still render.
public enum VendorDisplay {
    private static let names: [String: String] = [
        "anthropic": "Claude",
        "openai": "Codex",
        "google": "Antigravity",
    ]

    public static func displayName(_ vendor: String) -> String {
        names[vendor] ?? vendor.capitalized
    }
}

public enum AccountState: String, Sendable, Hashable, Decodable {
    case ok
    case throttled
    case failed
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AccountState(rawValue: raw) ?? .unknown
    }
}

public enum ThrottleReason: String, Sendable, Hashable, Decodable {
    case meterFailed = "meter_failed"
    case noData = "no_data"
    case reserve
    case limit
    case floor
    case other

    public init(from decoder: any Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = ThrottleReason(rawValue: raw) ?? .other
    }
}

public struct QuotaWindow: Equatable, Hashable, Sendable, Decodable {
    public var lengthHours: Double
    /// Percentage used (0...100).
    public var used: Double
    public var leftHours: Double
    public var resetsAt: TimeInterval?
    /// True when the reset had already passed and `thebees` rolled the window forward.
    public var rolled: Bool

    public init(lengthHours: Double, used: Double, leftHours: Double, resetsAt: TimeInterval?, rolled: Bool = false) {
        self.lengthHours = lengthHours
        self.used = used
        self.leftHours = leftHours
        self.resetsAt = resetsAt
        self.rolled = rolled
    }

    enum CodingKeys: String, CodingKey {
        case lengthHours = "length_h"
        case used
        case leftHours = "left_h"
        case resetsAt = "resets_at"
        case rolled
    }

    /// A short window worth drawing: it has usage, or a reset that has not rolled.
    public var isActiveShortWindow: Bool {
        used > 0.01 || (resetsAt != nil && !rolled)
    }
}

public struct LimitWindow: Equatable, Hashable, Sendable, Decodable {
    public var window: QuotaWindow
    public var score: Double?

    private enum CodingKeys: String, CodingKey {
        case score
    }

    public init(from decoder: any Decoder) throws {
        window = try QuotaWindow(from: decoder)
        score = try decoder.container(keyedBy: CodingKeys.self).decodeIfPresent(Double.self, forKey: .score)
    }
}

public struct SeatScoreSummary: Equatable, Hashable, Sendable, Decodable {
    public var seat: String
    public var score: Double?
    public var state: AccountState
    public var reason: ThrottleReason?
    public var weight: Double
    public var reservePct: Double?
    public var blocked: Bool
    public var ageSeconds: TimeInterval?
    public var readingAt: TimeInterval?
    private var busyFlag: Bool?
    private var refreshFailedFlag: Bool?

    public var busy: Bool { busyFlag ?? false }
    public var refreshFailed: Bool { refreshFailedFlag ?? false }

    enum CodingKeys: String, CodingKey {
        case seat, score, state, reason, weight, blocked
        case reservePct = "reserve_pct"
        case ageSeconds = "age_s"
        case readingAt = "reading_at"
        case busyFlag = "busy"
        case refreshFailedFlag = "refresh_failed"
    }
}

public struct AccountReading: Identifiable, Equatable, Hashable, Sendable, Decodable {
    public var id: String
    public var name: String
    public var subtitle: String
    public var vendor: String
    public var kind: String
    public var meter: String
    public var seats: [String]
    public var seatScores: [SeatScoreSummary]
    public var windows: [QuotaWindow]
    public var limits: [String: LimitWindow]
    public var state: AccountState
    public var reason: ThrottleReason?
    public var score: Double?
    public var reservePct: Double?
    public var blocked: Bool
    public var busy: Bool
    public var rolled: Bool
    public var ageSeconds: TimeInterval?
    public var readingAt: TimeInterval?
    public var source: String?
    public var note: String
    public var command: String?
    private var refreshFailedFlag: Bool?

    enum CodingKeys: String, CodingKey {
        case id, name, subtitle, vendor, kind, meter, seats, windows, limits
        case state, reason, score, blocked, busy, rolled, source, note, command
        case seatScores = "seat_scores"
        case reservePct = "reserve_pct"
        case ageSeconds = "age_s"
        case readingAt = "reading_at"
        case refreshFailedFlag = "refresh_failed"
    }

    /// True when a forced `--refresh` of this account's meter failed and the windows are the cached ones.
    /// Falls back to the legacy failure note prefix when talking to an older schema-1 CLI that omitted `refresh_failed`.
    public var refreshFailed: Bool {
        if let refreshFailedFlag { return refreshFailedFlag }
        let lower = note.lowercased()
        return lower.contains("live refresh failed")
            || lower.contains("cannot write cache")
            || lower.contains("live read output exceeded")
    }

    public var window5h: QuotaWindow? {
        windows.first { $0.lengthHours < 24 }
    }

    public var window7d: QuotaWindow? {
        windows.filter { $0.lengthHours >= 24 }.max { $0.lengthHours < $1.lengthHours }
    }

    public var primaryUsedPercent: Double? {
        window7d?.used ?? window5h?.used
    }

    public var isReady: Bool {
        state == .ok && !blocked
    }

    public var isReserved: Bool {
        reason == .reserve
    }

    public var badgeText: String {
        switch state {
        case .ok:
            guard let score else { return "ok" }
            let rounded = UsageFormatting.roundedInt(score)
            return rounded > 0 ? "+\(rounded)%" : "\(rounded)%"
        case .throttled:
            return isReserved ? "reserve" : "throttled"
        case .failed:
            return "failed"
        case .unknown:
            return "no data"
        }
    }

    /// Named model limits in name order, e.g. `fable 21%`, in the user's used/left mode.
    public func limitLabels(for displayMode: UsageDisplayMode) -> [String] {
        limits.sorted { $0.key < $1.key }.map { name, limit in
            let shown = Int(displayMode.displayPercent(fromUsed: limit.window.used).rounded())
            return "\(name) \(shown)%\(limit.window.rolled ? " (rolled)" : "")"
        }
    }

    /// Seat scores worth a tooltip line: only when sibling seats on this account disagree.
    public var differingSeatScores: [SeatScoreSummary] {
        let distinct = Set(seatScores.map { SeatVerdict(score: $0.score, state: $0.state, blocked: $0.blocked) })
        return distinct.count > 1 ? seatScores : []
    }

    private struct SeatVerdict: Hashable {
        let score: Double?
        let state: AccountState
        let blocked: Bool
    }
}

public struct VendorSummary: Equatable, Hashable, Sendable, Decodable {
    public var vendor: String
    public var accountId: String

    enum CodingKeys: String, CodingKey {
        case vendor
        case accountId = "account_id"
    }
}

/// `thebees headroom --cloud-only --json`, schema 1. `seats` is deliberately not decoded.
public struct HeadroomEnvelope: Equatable, Sendable, Decodable {
    public static let supportedSchema = 1

    public var schema: Int?
    public var now: TimeInterval
    public var dailyPct: Double
    public var floorPct: Double
    public var refreshMinutes: Double
    public var best: String?
    public var vendors: [VendorSummary]
    public var accounts: [AccountReading]
    /// The absolute config file `thebees` read for this report.
    public var configPath: String?
    private var configuredFlag: Bool?

    /// True when `thebees` loaded an existing config file; false on built-in defaults (first run).
    public var configured: Bool { configuredFlag ?? false }

    public init(
        schema: Int? = HeadroomEnvelope.supportedSchema,
        now: TimeInterval,
        dailyPct: Double,
        floorPct: Double,
        refreshMinutes: Double,
        best: String?,
        vendors: [VendorSummary],
        accounts: [AccountReading],
        configPath: String? = nil,
        configured: Bool = false
    ) {
        self.schema = schema
        self.now = now
        self.dailyPct = dailyPct
        self.floorPct = floorPct
        self.refreshMinutes = refreshMinutes
        self.best = best
        self.vendors = vendors
        self.accounts = accounts
        self.configPath = configPath
        self.configuredFlag = configured
    }

    enum CodingKeys: String, CodingKey {
        case schema, now, best, vendors, accounts
        case dailyPct = "daily_pct"
        case floorPct = "floor_pct"
        case refreshMinutes = "refresh_minutes"
        case configPath = "config_path"
        case configuredFlag = "configured"
    }

    private struct SchemaProbe: Decodable {
        let schema: Int?
    }

    /// Decodes one JSON object, refusing any schema other than 1 before touching the rest.
    public static func decode(from data: Data) -> Result<HeadroomEnvelope, ThebeesClientError> {
        let decoder = JSONDecoder()
        let probe: SchemaProbe
        do {
            probe = try decoder.decode(SchemaProbe.self, from: data)
        } catch {
            return .failure(.invalidOutput(Self.describe(error)))
        }
        guard let schema = probe.schema, schema >= supportedSchema else {
            return .failure(.needsThebeesUpdate)
        }
        guard schema == supportedSchema else {
            return .failure(.needsAppUpdate)
        }
        do {
            let envelope = try decoder.decode(HeadroomEnvelope.self, from: data)
            guard envelope.configuredFlag != nil else {
                return .failure(.needsThebeesUpdate)
            }
            if envelope.accounts.contains(where: { !Self.isSafeAccount($0) || !Self.hasUnclippedTimestamps($0) }) {
                return .failure(.needsThebeesUpdate)
            }
            return .success(envelope)
        } catch {
            return .failure(.invalidOutput(Self.describe(error)))
        }
    }

    /// Requires unclipped `reading_at` epochs whenever an account or seat reports an `age_s`,
    /// refusing older CLIs that only exposed clipped ages.
    private static func hasUnclippedTimestamps(_ account: AccountReading) -> Bool {
        if account.ageSeconds != nil && account.readingAt == nil { return false }
        return account.seatScores.allSatisfy { $0.ageSeconds == nil || $0.readingAt != nil }
    }

    /// Validates `agy:` account IDs against the exact closed schema-1 grammar (`default` or a 12–16 hex
    /// SHA-1 digest for `cmd-`, `pool-`, or `invalid-`), rejecting every legacy raw-command or unhashed ID.
    static func isSafeAgyAccountID(_ id: String) -> Bool {
        guard id.hasPrefix("agy:") else { return true }
        let rest = id.dropFirst(4)
        guard let colon = rest.firstIndex(of: ":") else { return false }
        let namespace = rest[..<colon]
        if namespace == "default" { return true }
        for prefix in ["cmd-", "pool-", "invalid-"] where namespace.hasPrefix(prefix) {
            let digest = namespace.dropFirst(prefix.count)
            return (12...16).contains(digest.count)
                && digest.allSatisfy { ("0"..."9").contains($0) || ("a"..."f").contains($0) }
        }
        return false
    }

    private static func isSafeAccount(_ account: AccountReading) -> Bool {
        if account.id.hasPrefix("agy:"), !Self.isSafeAgyAccountID(account.id) {
            return false
        }
        if let command = account.command, !isSafeCommand(command) {
            return false
        }
        return true
    }

    /// Accepts only the exact interactive command shapes `thebees` emits (no control chars, flags, or secrets).
    private static func isSafeCommand(_ command: String) -> Bool {
        guard let words = parseShellWords(command), !words.isEmpty else { return false }
        if words.count == 1 {
            let word = words[0]
            if word.hasPrefix("-") { return false }
            if word.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) {
                return false
            }
            var prevWhitespace = false
            for ch in word {
                if prevWhitespace && ch == "-" { return false }
                prevWhitespace = ch.isWhitespace
            }
            if let eq = word.firstIndex(of: "="), !word[..<eq].contains("/") {
                return false
            }
            if let base = word.split(separator: "/").last, base.contains("=") {
                return false
            }
            return true
        }
        if words == ["env", "-u", "CLAUDE_CONFIG_DIR", "claude"]
            || words == ["env", "-u", "CODEX_HOME", "codex"] {
            return true
        }
        if words.count == 2 {
            return (words[0].hasPrefix("CLAUDE_CONFIG_DIR=") && words[1] == "claude")
                || (words[0].hasPrefix("CODEX_HOME=") && words[1] == "codex")
        }
        return false
    }

    /// Minimal POSIX shell word splitter supporting `shlex.quote`'s `'...'` and `"` quoting. Returns `nil` on unbalanced quotes.
    private static func parseShellWords(_ text: String) -> [String]? {
        var words: [String] = []
        var current = ""
        var inToken = false
        var inSingle = false
        var inDouble = false
        var escaped = false
        for ch in text {
            if escaped {
                current.append(ch)
                escaped = false
                inToken = true
            } else if inSingle {
                if ch == "'" { inSingle = false } else { current.append(ch) }
            } else if inDouble {
                if ch == "\"" { inDouble = false }
                else if ch == "\\" { escaped = true }
                else { current.append(ch) }
            } else if ch == "'" {
                inSingle = true
                inToken = true
            } else if ch == "\"" {
                inDouble = true
                inToken = true
            } else if ch == "\\" {
                escaped = true
                inToken = true
            } else if ch.isWhitespace {
                if inToken {
                    words.append(current)
                    current = ""
                    inToken = false
                }
            } else {
                current.append(ch)
                inToken = true
            }
        }
        guard !inSingle, !inDouble, !escaped else { return nil }
        if inToken { words.append(current) }
        return words
    }

    private static func describe(_ error: any Error) -> String {
        switch error {
        case let DecodingError.keyNotFound(key, _):
            "missing key \(key.stringValue)"
        case let DecodingError.typeMismatch(_, context) where !context.codingPath.isEmpty,
             let DecodingError.valueNotFound(_, context) where !context.codingPath.isEmpty:
            "wrong type at \(context.codingPath.map(\.stringValue).joined(separator: "."))"
        default:
            "output is not a JSON object"
        }
    }
}

public struct HeadroomSnapshot: Equatable, Sendable {
    public struct VendorRing: Equatable, Sendable {
        public let vendor: String
        public let account: AccountReading
    }

    public let accounts: [AccountReading]
    public let bestAccount: AccountReading?
    public let vendorSummaries: [VendorRing]
    public let collectedAt: TimeInterval
    public let dailyPct: Double
    public let floorPct: Double
    public let refreshMinutes: Double
    public let configPath: String?
    public let configured: Bool

    public init(envelope: HeadroomEnvelope) {
        let byID = Dictionary(envelope.accounts.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        accounts = envelope.accounts
        bestAccount = envelope.best.flatMap { byID[$0] }
        vendorSummaries = envelope.vendors.compactMap { summary in
            byID[summary.accountId].map { VendorRing(vendor: summary.vendor, account: $0) }
        }
        collectedAt = envelope.now
        dailyPct = envelope.dailyPct
        floorPct = envelope.floorPct
        refreshMinutes = envelope.refreshMinutes
        configPath = envelope.configPath
        configured = envelope.configured
    }

    public static let empty = HeadroomSnapshot(envelope: HeadroomEnvelope(
        schema: HeadroomEnvelope.supportedSchema,
        now: 0,
        dailyPct: 0,
        floorPct: 0,
        refreshMinutes: 0,
        best: nil,
        vendors: [],
        accounts: []
    ))

    public func isBest(_ account: AccountReading) -> Bool {
        account.id == bestAccount?.id
    }

    public var readyCount: Int {
        accounts.filter(\.isReady).count
    }

    public var newestAgeSeconds: TimeInterval? {
        accounts.compactMap(\.ageSeconds).min()
    }

    /// The newest reading's age as of `now`, so a retained snapshot keeps ageing after it was collected.
    public func newestAgeSeconds(at now: TimeInterval) -> TimeInterval? {
        newestAgeSeconds.map { $0 + max(0, now - collectedAt) }
    }

    /// True only when `thebees` has no config file yet (`configured == false`) and no account has
    /// any cached windows. Configured setups with failing or uncached meters are never misdiagnosed as first run.
    public var needsSetup: Bool {
        !configured && !accounts.isEmpty && accounts.allSatisfy { $0.windows.isEmpty }
    }

    /// Count of contiguous vendor runs, i.e. one more than the dividers the matrix draws.
    public var vendorRunCount: Int {
        zip(accounts, accounts.dropFirst()).filter { $0.vendor != $1.vendor }.count + (accounts.isEmpty ? 0 : 1)
    }

    public struct ResolvedDualSlot: Equatable, Sendable {
        public let slot: Int
        public let account: AccountReading
        /// True when the pinned account for this slot is gone and another account stands in.
        public let isFallbackForMissingPin: Bool
    }

    /// Up to two accounts for the dual menu bar modes, keeping each one's slot index (0 or 1).
    /// A pinned `account.id` wins its slot; an empty or missing pin takes the next unclaimed account.
    public func resolvedDualSlots(preferredIDs: [String]) -> [ResolvedDualSlot] {
        let byID = Dictionary(accounts.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let pins = (0..<2).map { slot -> String? in
            guard preferredIDs.indices.contains(slot) else { return nil }
            let trimmed = preferredIDs[slot].trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? nil : trimmed
        }
        var pinned = pins.map { $0.flatMap { byID[$0] } }
        if pinned[1]?.id == pinned[0]?.id { pinned[1] = nil }
        var claimed = Set(pinned.compactMap { $0?.id })

        return (0..<2).compactMap { slot in
            if let account = pinned[slot] {
                return ResolvedDualSlot(slot: slot, account: account, isFallbackForMissingPin: false)
            }
            guard let fallback = accounts.first(where: { !claimed.contains($0.id) }) else { return nil }
            claimed.insert(fallback.id)
            return ResolvedDualSlot(slot: slot, account: fallback, isFallbackForMissingPin: pins[slot] != nil)
        }
    }
}

public enum UsageFormatting {
    public static func roundedInt(_ value: Double) -> Int {
        guard value.isFinite else { return 0 }
        let clamped = min(max(value, -999_999), 999_999)
        return Int(clamped.rounded())
    }

    public static func countdown(until resetsAt: TimeInterval?, now: TimeInterval) -> String {
        guard let resetsAt, resetsAt.isFinite, now.isFinite else { return "—" }
        let delta = resetsAt - now
        if delta <= 0 { return "now" }
        let seconds = Int(min(delta, 365.0 * 10.0 * 86_400.0))
        if seconds < 3600 {
            return "\(max(1, seconds / 60))m"
        }
        if seconds < 86_400 {
            let h = seconds / 3600
            let m = (seconds % 3600) / 60
            return m == 0 ? "\(h)h" : "\(h)h \(m)m"
        }
        let d = seconds / 86_400
        let h = (seconds % 86_400) / 3600
        return h == 0 ? "\(d)d" : "\(d)d \(h)h"
    }

    public static func age(_ seconds: TimeInterval?) -> String {
        guard let seconds, seconds.isFinite else { return "stale" }
        let s = Int(min(max(0, seconds), 365.0 * 10.0 * 86_400.0))
        if s < 60 { return "just now" }
        if s < 7200 { return "\(s / 60)m ago" }
        return "\(s / 3600)h ago"
    }
}
