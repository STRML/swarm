import Foundation

public struct SeatPolicy: Codable, Equatable, Sendable {
    public var label: String?
    public var subtitle: String?
    public var weight: Double?
    public var weeklyReservePct: Double?
    public var bonus: Double?
    public var deferWhileUsable: String?
    public var command: String?
    public var hidden: Bool?

    public init(
        label: String? = nil,
        subtitle: String? = nil,
        weight: Double? = nil,
        weeklyReservePct: Double? = nil,
        bonus: Double? = nil,
        deferWhileUsable: String? = nil,
        command: String? = nil,
        hidden: Bool? = nil
    ) {
        self.label = label
        self.subtitle = subtitle
        self.weight = weight
        self.weeklyReservePct = weeklyReservePct
        self.bonus = bonus
        self.deferWhileUsable = deferWhileUsable
        self.command = command
        self.hidden = hidden
    }
}

public struct SubscriptionEntry: Codable, Equatable, Hashable, Sendable, Identifiable {
    public var id: String
    public var vendor: VendorKind
    public var label: String?
    public var subtitle: String?
    /// Optional profile directory (e.g. `~/.claude-work`, `~/.codex-work`, `~/.agy-work`). Supports `~`.
    public var configDir: String?
    /// Optional CLI binary name or path (e.g. `claude-work`, `agy-work`, `/opt/homebrew/bin/codex`). Supports `~`.
    public var binary: String?
    /// Optional command copied when clicking the row.
    public var command: String?
    /// Whether this entry is enabled (defaults to true when omitted in JSON).
    public var enabled: Bool?

    public init(
        id: String,
        vendor: VendorKind,
        label: String? = nil,
        subtitle: String? = nil,
        configDir: String? = nil,
        binary: String? = nil,
        command: String? = nil,
        enabled: Bool? = nil
    ) {
        self.id = id
        self.vendor = vendor
        self.label = label
        self.subtitle = subtitle
        self.configDir = configDir
        self.binary = binary
        self.command = command
        self.enabled = enabled
    }

    public var isEnabled: Bool {
        enabled ?? true
    }
}

public struct HeadroomConfig: Codable, Equatable, Sendable {
    /// Expected daily burn of a 7-day window in percentage points (default 14%/day).
    public var dailyPacePct: Double
    /// Minimum free % in any window before a seat is considered throttled (default 5%).
    public var floorPct: Double
    /// Cache age in seconds before live CLI refresh is triggered on refresh (default 600s).
    public var staleAfterSeconds: TimeInterval
    /// Automatically discover `~/.claude*`, `~/.codex`, and `agy`/`~/.agy-*` (default true).
    public var autoDiscover: Bool
    /// Seat IDs hidden/excluded from tracking and display.
    public var disabled: [String]
    /// Explicitly added subscriptions (or overrides of auto-discovered profiles).
    public var subscriptions: [SubscriptionEntry]
    /// Per-seat policy overrides keyed by seat id (e.g. "claude-work", "agy").
    public var seats: [String: SeatPolicy]
    /// Vendor-level preference bonuses (e.g. {"antigravity": 15}).
    public var vendorBonus: [String: Double]

    public init(
        dailyPacePct: Double = 14.0,
        floorPct: Double = 5.0,
        staleAfterSeconds: TimeInterval = 600.0,
        autoDiscover: Bool = true,
        disabled: [String] = [],
        subscriptions: [SubscriptionEntry] = [],
        seats: [String: SeatPolicy] = [:],
        vendorBonus: [String: Double] = [:]
    ) {
        self.dailyPacePct = dailyPacePct
        self.floorPct = floorPct
        self.staleAfterSeconds = staleAfterSeconds
        self.autoDiscover = autoDiscover
        self.disabled = disabled
        self.subscriptions = subscriptions
        self.seats = seats
        self.vendorBonus = vendorBonus
    }

    public static let `default` = HeadroomConfig()

    public func isDisabled(_ seatID: String) -> Bool {
        if disabled.contains(seatID) { return true }
        if seats[seatID]?.hidden == true { return true }
        if let sub = subscriptions.first(where: { $0.id == seatID }), !sub.isEnabled { return true }
        return false
    }

    public mutating func setSeatEnabled(_ seatID: String, enabled: Bool) {
        if let idx = subscriptions.firstIndex(where: { $0.id == seatID }) {
            subscriptions[idx].enabled = enabled ? nil : false
        }
        if enabled {
            disabled.removeAll { $0 == seatID }
            if seats[seatID]?.hidden == true {
                seats[seatID]?.hidden = nil
            }
        } else if !disabled.contains(seatID) && !subscriptions.contains(where: { $0.id == seatID }) {
            disabled.append(seatID)
            disabled.sort()
        }
    }

    public mutating func addSubscription(_ entry: SubscriptionEntry) {
        let trimmedID = entry.id.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedID.isEmpty else { return }
        var normalized = entry
        normalized.id = trimmedID
        if let idx = subscriptions.firstIndex(where: { $0.id == trimmedID }) {
            subscriptions[idx] = normalized
        } else {
            subscriptions.append(normalized)
        }
        disabled.removeAll { $0 == trimmedID }
        if seats[trimmedID]?.hidden == true {
            seats[trimmedID]?.hidden = nil
        }
    }

    public mutating func removeSubscription(id: String) {
        subscriptions.removeAll { $0.id == id }
        disabled.removeAll { $0 == id }
    }

    public static func defaultConfigURL(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
        home.appendingPathComponent(".config/headroom/config.json")
    }

    public static func load(from url: URL = defaultConfigURL()) -> HeadroomConfig {
        guard let data = try? Data(contentsOf: url) else { return .default }
        let decoder = JSONDecoder()
        guard let partial = try? decoder.decode(PartialHeadroomConfig.self, from: data) else {
            return .default
        }
        return HeadroomConfig(
            dailyPacePct: partial.dailyPacePct ?? 14.0,
            floorPct: partial.floorPct ?? 5.0,
            staleAfterSeconds: partial.staleAfterSeconds ?? 600.0,
            autoDiscover: partial.autoDiscover ?? true,
            disabled: partial.disabled ?? [],
            subscriptions: partial.subscriptions ?? [],
            seats: partial.seats ?? [:],
            vendorBonus: partial.vendorBonus ?? [:]
        )
    }

    public func save(to url: URL = defaultConfigURL()) throws {
        let fm = FileManager.default
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(self)
        let tmp = url.appendingPathExtension("tmp.\(ProcessInfo.processInfo.processIdentifier)")
        try data.write(to: tmp, options: .atomic)
        _ = try fm.replaceItemAt(url, withItemAt: tmp)
    }
}

private struct PartialHeadroomConfig: Codable {
    var dailyPacePct: Double?
    var floorPct: Double?
    var staleAfterSeconds: TimeInterval?
    var autoDiscover: Bool?
    var disabled: [String]?
    var subscriptions: [SubscriptionEntry]?
    var seats: [String: SeatPolicy]?
    var vendorBonus: [String: Double]?
}
