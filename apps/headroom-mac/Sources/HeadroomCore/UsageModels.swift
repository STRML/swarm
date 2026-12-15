import Foundation

public enum VendorKind: String, Codable, Sendable, CaseIterable, Hashable {
    case antigravity
    case claude
    case codex

    public var displayName: String {
        switch self {
        case .antigravity: "Antigravity"
        case .claude: "Claude"
        case .codex: "Codex"
        }
    }

    public var shortCode: String {
        switch self {
        case .antigravity: "G"
        case .claude: "C"
        case .codex: "O"
        }
    }

    public var symbolName: String {
        switch self {
        case .antigravity: "sparkles"
        case .claude: "c.circle.fill"
        case .codex: "terminal.fill"
        }
    }

    public var sortOrder: Int {
        switch self {
        case .antigravity: 0
        case .claude: 1
        case .codex: 2
        }
    }
}

public struct QuotaWindow: Equatable, Hashable, Sendable, Codable {
    /// Percentage used (0...100).
    public var used: Double
    /// Window length in hours (e.g. 5 for 5-hour, 168 for 7-day).
    public var lengthHours: Double
    /// Unix epoch timestamp when this window resets, if known.
    public var resetsAt: TimeInterval?
    /// True if resetsAt had already passed and the window was rolled forward.
    public var rolled: Bool

    public init(used: Double, lengthHours: Double, resetsAt: TimeInterval?, rolled: Bool = false) {
        self.used = min(max(used, 0), 100)
        self.lengthHours = lengthHours
        self.resetsAt = resetsAt
        self.rolled = rolled
    }

    /// Remaining percentage (0...100).
    public var remaining: Double {
        max(0, 100.0 - used)
    }

    /// Fraction used (0...1).
    public var usedFraction: Double {
        min(max(used / 100.0, 0), 1)
    }

    /// Hours remaining until reset at `now`.
    public func hoursLeft(at now: TimeInterval) -> Double {
        if rolled { return lengthHours }
        guard let resetsAt else { return lengthHours }
        return max(0, (resetsAt - now) / 3600.0)
    }

    /// Rolls a window forward by whole periods when its reset timestamp has already passed.
    public static func normalized(
        used: Double,
        lengthHours: Double,
        resetsAt: TimeInterval?,
        now: TimeInterval
    ) -> QuotaWindow {
        guard var reset = resetsAt, lengthHours > 0 else {
            return QuotaWindow(used: used, lengthHours: lengthHours, resetsAt: resetsAt, rolled: false)
        }
        if reset <= now {
            let period = lengthHours * 3600.0
            let steps = floor((now - reset) / period) + 1
            reset += steps * period
            return QuotaWindow(used: 0, lengthHours: lengthHours, resetsAt: reset, rolled: true)
        }
        return QuotaWindow(used: used, lengthHours: lengthHours, resetsAt: reset, rolled: false)
    }

    /// True if a 5-hour window is meaningfully active (has a known reset or nonzero usage).
    public var isActiveShortWindow: Bool {
        used > 0.01 || (resetsAt != nil && !rolled)
    }
}

public enum HeadroomScore: Equatable, Hashable, Sendable {
    /// Projected unused % at reset (higher = more to lose if unspent; spend this first).
    case available(effective: Double, raw: Double)
    case throttled(reason: String)
    case deferred(reason: String)
    case unknown(reason: String)

    public var numericScore: Double? {
        if case let .available(effective, _) = self { return effective }
        return nil
    }

    public var rawScore: Double? {
        if case let .available(_, raw) = self { return raw }
        return nil
    }

    public var isReady: Bool {
        if case .available = self { return true }
        return false
    }

    public var isReserved: Bool {
        if case let .throttled(reason) = self {
            return reason.localizedCaseInsensitiveContains("reserve")
        }
        return false
    }

    public var badgeText: String {
        switch self {
        case let .available(_, raw):
            let rounded = Int(raw.rounded())
            return rounded > 0 ? "+\(rounded)%" : "\(rounded)%"
        case let .throttled(reason):
            if reason.localizedCaseInsensitiveContains("reserve") { return "reserve" }
            if reason.localizedCaseInsensitiveContains("credits") { return "no credits" }
            return "throttled"
        case .deferred:
            return "deferred"
        case .unknown:
            return "no data"
        }
    }
}

public struct ModelQuotaLabel: Equatable, Hashable, Sendable, Codable {
    public var name: String
    /// Exact percentage used (0...100), unrounded so remaining-mode conversion matches main windows.
    public var used: Double

    public init(name: String, used: Double) {
        self.name = name
        self.used = min(max(used, 0), 100)
    }

    public func formatted(for displayMode: UsageDisplayMode) -> String {
        let shown = Int(displayMode.displayPercent(fromUsed: used).rounded())
        return "\(name) \(shown)%"
    }
}

public struct SeatReading: Equatable, Hashable, Sendable {
    public var id: String
    public var vendor: VendorKind
    public var name: String
    public var subtitle: String
    public var windows: [QuotaWindow]
    public var extraLabel: String?
    public var extraQuota: ModelQuotaLabel?
    public var ageSeconds: TimeInterval?
    public var note: String
    public var limitReached: String?
    public var command: String
    public var isAuxiliaryPool: Bool

    public init(
        id: String,
        vendor: VendorKind,
        name: String,
        subtitle: String,
        windows: [QuotaWindow],
        extraLabel: String? = nil,
        extraQuota: ModelQuotaLabel? = nil,
        ageSeconds: TimeInterval? = nil,
        note: String = "",
        limitReached: String? = nil,
        command: String,
        isAuxiliaryPool: Bool = false
    ) {
        self.id = id
        self.vendor = vendor
        self.name = name
        self.subtitle = subtitle
        self.windows = windows
        self.extraLabel = extraLabel ?? extraQuota?.formatted(for: .used)
        self.extraQuota = extraQuota
        self.ageSeconds = ageSeconds
        self.note = note
        self.limitReached = limitReached
        self.command = command
        self.isAuxiliaryPool = isAuxiliaryPool
    }

    public func formattedExtraLabel(for displayMode: UsageDisplayMode) -> String? {
        if let extraQuota {
            return extraQuota.formatted(for: displayMode)
        }
        guard let extraLabel, !extraLabel.isEmpty else { return nil }
        return extraLabel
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
}

public struct ScoredSeat: Identifiable, Equatable, Hashable, Sendable {
    public var id: String { reading.id }
    public let reading: SeatReading
    public let score: HeadroomScore
    public let rankTier: Int
    public let isBest: Bool
    public let inlineNote: String
    public let detailNote: String

    public init(
        reading: SeatReading,
        score: HeadroomScore,
        rankTier: Int,
        isBest: Bool,
        inlineNote: String = "",
        detailNote: String = ""
    ) {
        self.reading = reading
        self.score = score
        self.rankTier = rankTier
        self.isBest = isBest
        self.inlineNote = inlineNote
        self.detailNote = detailNote
    }
}

public struct HeadroomSnapshot: Equatable, Sendable {
    public let seats: [ScoredSeat]
    public let collectedAt: TimeInterval

    public init(seats: [ScoredSeat], collectedAt: TimeInterval) {
        self.seats = seats
        self.collectedAt = collectedAt
    }

    public static let empty = HeadroomSnapshot(seats: [], collectedAt: 0)

    public var bestSeat: ScoredSeat? {
        seats.first(where: \.isBest)
    }

    public var readyCount: Int {
        seats.filter { $0.score.isReady }.count
    }

    public var newestAgeSeconds: TimeInterval? {
        seats.compactMap(\.reading.ageSeconds).min()
    }

    public func nextResetInterval(at now: TimeInterval) -> TimeInterval? {
        let resets = seats.flatMap(\.reading.windows).compactMap { window -> TimeInterval? in
            guard let resetsAt = window.resetsAt else { return nil }
            let delta = resetsAt - now
            return delta > 0 ? delta : nil
        }
        return resets.min()
    }

    /// Best seat per vendor (for the compact vendor-rings menu bar icon).
    public var vendorSummaries: [(vendor: VendorKind, usedPercent: Double?, isReserved: Bool, isThrottled: Bool)] {
        VendorKind.allCases.compactMap { vendor in
            let vendorSeats = seats.filter { $0.reading.vendor == vendor && !$0.reading.isAuxiliaryPool }
            let pool = vendorSeats.isEmpty ? seats.filter { $0.reading.vendor == vendor } : vendorSeats
            guard !pool.isEmpty else { return nil }
            let representative = pool.first(where: \.isBest)
                ?? pool.filter { $0.score.isReady }.max { ($0.score.numericScore ?? -999) < ($1.score.numericScore ?? -999) }
                ?? pool.min { ($0.reading.window7d?.used ?? 100) < ($1.reading.window7d?.used ?? 100) }
            guard let seat = representative else { return nil }
            return (
                vendor: vendor,
                usedPercent: seat.reading.primaryUsedPercent,
                isReserved: seat.score.isReserved,
                isThrottled: !seat.score.isReady
            )
        }
    }

    /// Top up-to-4 primary seats for the 2x2 micro-ring menu bar icon.
    public var topFourSeats: [ScoredSeat] {
        let primary = seats.filter { !$0.reading.isAuxiliaryPool }
        let ordered = (primary.isEmpty ? seats : primary)
        return Array(ordered.prefix(4))
    }

    public struct ResolvedDualSlot: Equatable, Sendable {
        public let slot: Int
        public let seat: ScoredSeat
        /// True when the user pinned an explicit seat ID for this slot, that seat was unavailable,
        /// and a fallback seat was substituted.
        public let isFallbackForMissingPin: Bool

        public init(slot: Int, seat: ScoredSeat, isFallbackForMissingPin: Bool) {
            self.slot = slot
            self.seat = seat
            self.isFallbackForMissingPin = isFallbackForMissingPin
        }
    }

    /// Resolves up to 2 seats for dual menu bar modes, preserving each seat's slot index (0 or 1).
    /// Explicit non-empty IDs in `preferredIDs` (slot 0, slot 1) are honored in order;
    /// empty or missing slots fall back to primary seats first, then auxiliary seats, without duplicates.
    public func resolvedDualSlots(preferredIDs: [String]) -> [ResolvedDualSlot] {
        guard !seats.isEmpty else { return [] }
        let primary = seats.filter { !$0.reading.isAuxiliaryPool }
        let byID = Dictionary(seats.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })

        func rawPin(at slot: Int) -> String? {
            guard preferredIDs.indices.contains(slot) else { return nil }
            let trimmed = preferredIDs[slot].trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? nil : trimmed
        }

        let pin0 = rawPin(at: 0)
        let pin1 = rawPin(at: 1)
        let explicit0: ScoredSeat? = pin0.flatMap { byID[$0] }
        let explicit1: ScoredSeat? = pin1.flatMap { byID[$0] }

        var claimed = Set<String>()
        if let s = explicit0 { claimed.insert(s.id) }
        if let s = explicit1 { claimed.insert(s.id) }

        func nextFallback() -> ScoredSeat? {
            if let candidate = primary.first(where: { !claimed.contains($0.id) }) {
                claimed.insert(candidate.id)
                return candidate
            }
            if let candidate = seats.first(where: { !claimed.contains($0.id) }) {
                claimed.insert(candidate.id)
                return candidate
            }
            return nil
        }

        var result: [ResolvedDualSlot] = []
        if let first = explicit0 {
            result.append(ResolvedDualSlot(slot: 0, seat: first, isFallbackForMissingPin: false))
        } else if let first = nextFallback() {
            result.append(ResolvedDualSlot(slot: 0, seat: first, isFallbackForMissingPin: pin0 != nil))
        }

        let validExplicit1 = explicit1?.id != result.first?.seat.id ? explicit1 : nil
        if let second = validExplicit1 {
            result.append(ResolvedDualSlot(slot: 1, seat: second, isFallbackForMissingPin: false))
        } else if let second = nextFallback() {
            result.append(ResolvedDualSlot(slot: 1, seat: second, isFallbackForMissingPin: pin1 != nil))
        }
        return result
    }

    /// Resolves up to 2 seats for dual menu bar modes.
    public func resolvedDualSeats(preferredIDs: [String]) -> [ScoredSeat] {
        resolvedDualSlots(preferredIDs: preferredIDs).map(\.seat)
    }
}

public enum UsageFormatting {
    public static func countdown(until resetsAt: TimeInterval?, now: TimeInterval) -> String {
        guard let resetsAt else { return "—" }
        let seconds = Int(resetsAt - now)
        if seconds <= 0 { return "now" }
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
        let s = max(0, Int(seconds))
        if s < 60 { return "just now" }
        if s < 7200 { return "\(s / 60)m ago" }
        return "\(s / 3600)h ago"
    }
}
