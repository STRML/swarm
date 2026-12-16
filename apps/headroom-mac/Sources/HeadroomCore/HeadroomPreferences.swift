import CryptoKit
import Foundation

public enum UsageDisplayMode: String, CaseIterable, Codable, Sendable, Identifiable {
    case used
    case remaining

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .used: "Used %"
        case .remaining: "Left %"
        }
    }

    public var shortLabel: String {
        switch self {
        case .used: "used"
        case .remaining: "left"
        }
    }

    /// Percentage (0...100) to render for a window's `used` percentage.
    public func displayPercent(fromUsed used: Double) -> Double {
        let clamped = min(max(used, 0), 100)
        return self == .used ? clamped : max(0, 100.0 - clamped)
    }
}

public enum MenuBarIconMode: String, CaseIterable, Codable, Sendable, Identifiable {
    case vendorRings
    case microGrid2x2
    case singleConcentric
    case ringPlusPercent
    case dualRingsPlusPercent
    case dualBarsPlusPercent

    public var id: String { rawValue }

    public var isDualMode: Bool {
        self == .dualRingsPlusPercent || self == .dualBarsPlusPercent
    }

    public var title: String {
        switch self {
        case .vendorRings: "Vendor Rings"
        case .microGrid2x2: "2×2 Micro Rings"
        case .singleConcentric: "Single Concentric"
        case .ringPlusPercent: "Ring + Best %"
        case .dualRingsPlusPercent: "2 Rings + %"
        case .dualBarsPlusPercent: "2 Bars + %"
        }
    }

    public var subtitle: String {
        switch self {
        case .vendorRings: "1 ring per vendor, in thebees config order"
        case .microGrid2x2: "Top 4 seats packed into one 16 pt icon"
        case .singleConcentric: "Best seat 7d outer + 5h inner (Wi-Fi width)"
        case .ringPlusPercent: "Compact ring + % of best seat"
        case .dualRingsPlusPercent: "2 selected seats side-by-side with rings (○55% ○39%)"
        case .dualBarsPlusPercent: "Compact stacked title, %, and usage bar for 2 seats"
        }
    }
}

public enum RefreshCadence: Int, CaseIterable, Codable, Sendable, Identifiable {
    case manual = 0
    case twoMinutes = 120
    case fiveMinutes = 300
    case fifteenMinutes = 900

    public var id: Int { rawValue }

    public var label: String {
        switch self {
        case .manual: "On open only"
        case .twoMinutes: "2 min"
        case .fiveMinutes: "5 min"
        case .fifteenMinutes: "15 min"
        }
    }
}

public struct HeadroomPreferences: Equatable, Sendable {
    public static let maxDualTitleLength = 6

    public var iconMode: MenuBarIconMode
    public var useSemanticColors: Bool
    public var refreshCadence: RefreshCadence
    public var displayMode: UsageDisplayMode
    /// Up to 2 `account.id` values pinned for dual menu bar modes (empty string / omitted slot = Auto).
    public var dualSeatIDs: [String]
    /// Up to 2 optional short titles (max 6 chars each) drawn above the left/right dual slots.
    public var dualSeatTitles: [String]
    /// Path to the `thebees` binary; empty means look it up on the login-shell `PATH`.
    public var thebeesPath: String

    public init(
        iconMode: MenuBarIconMode = .vendorRings,
        useSemanticColors: Bool = true,
        refreshCadence: RefreshCadence = .fiveMinutes,
        displayMode: UsageDisplayMode = .used,
        dualSeatIDs: [String] = [],
        dualSeatTitles: [String] = [],
        thebeesPath: String = ""
    ) {
        self.iconMode = iconMode
        self.useSemanticColors = useSemanticColors
        self.refreshCadence = refreshCadence
        self.displayMode = displayMode
        let (normalizedIDs, normalizedTitles) = Self.normalizedDualSlots(ids: dualSeatIDs, titles: dualSeatTitles)
        self.dualSeatIDs = normalizedIDs
        self.dualSeatTitles = normalizedTitles
        self.thebeesPath = thebeesPath
    }

    public func dualSeatID(at slot: Int) -> String? {
        guard slot >= 0, slot < dualSeatIDs.count else { return nil }
        let value = dualSeatIDs[slot].trimmingCharacters(in: .whitespacesAndNewlines)
        return value.isEmpty ? nil : value
    }

    public mutating func setDualSeatID(_ id: String?, at slot: Int) {
        guard slot == 0 || slot == 1 else { return }
        var slots = [dualSeatID(at: 0) ?? "", dualSeatID(at: 1) ?? ""]
        let rawCleaned = id?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let cleaned = rawCleaned.isEmpty ? "" : (Self.normalizeAccountPin(rawCleaned) ?? "")
        let previous = slots[slot]
        slots[slot] = cleaned
        // Avoid pinning the exact same seat in both slots: swap (along with custom titles) if needed.
        let other = 1 - slot
        var titles = [dualSeatTitle(at: 0), dualSeatTitle(at: 1)]
        if !cleaned.isEmpty && slots[other] == cleaned {
            slots[other] = previous
            titles.swapAt(0, 1)
        } else if !rawCleaned.isEmpty && cleaned.isEmpty {
            titles[slot] = ""
        }
        let (normalizedIDs, normalizedTitles) = Self.normalizedDualSlots(ids: slots, titles: titles)
        dualSeatIDs = normalizedIDs
        dualSeatTitles = normalizedTitles
    }

    public func dualSeatTitle(at slot: Int) -> String {
        guard slot >= 0, slot < dualSeatTitles.count else { return "" }
        return dualSeatTitles[slot]
    }

    public mutating func setDualSeatTitle(_ title: String, at slot: Int) {
        guard slot == 0 || slot == 1 else { return }
        var titles = [dualSeatTitle(at: 0), dualSeatTitle(at: 1)]
        titles[slot] = Self.clampDualTitle(title)
        dualSeatTitles = Self.normalizedDualSeatTitles(titles)
    }

    public static func clampDualTitle(_ raw: String) -> String {
        let singleLine = raw
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
        if singleLine.trimmingCharacters(in: .whitespaces).isEmpty {
            return ""
        }
        return String(singleLine.prefix(maxDualTitleLength))
    }

    /// Validates an account pin, deterministically migrating legacy unhashed `agy:pool-<name>:<meter>`
    /// and `agy:invalid-<seat>:<meter>` pins to the current 12-hex SHA-1 format while dropping unsafe pins.
    static func normalizeAccountPin(_ id: String) -> String? {
        guard !id.isEmpty else { return nil }
        if !id.hasPrefix("agy:") { return id }
        if HeadroomEnvelope.isSafeAgyAccountID(id) { return id }
        let rest = id.dropFirst(4)
        guard let colon = rest.firstIndex(of: ":") else { return nil }
        let namespace = rest[..<colon]
        let meter = rest[rest.index(after: colon)...]
        guard !meter.isEmpty,
              !meter.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) else {
            return nil
        }
        let kind: String
        let encoded: Substring
        if namespace.hasPrefix("pool-") {
            kind = "pool"
            encoded = namespace.dropFirst(5)
        } else if namespace.hasPrefix("invalid-") {
            kind = "invalid"
            encoded = namespace.dropFirst(8)
        } else {
            return nil
        }
        guard !encoded.isEmpty,
              !encoded.hasPrefix("-"),
              !encoded.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) else {
            return nil
        }
        var prevWhitespace = false
        for ch in encoded {
            if prevWhitespace && ch == "-" { return nil }
            prevWhitespace = ch.isWhitespace
        }
        let raw = unescapeLegacyAgyToken(encoded)
        let payload = Data("\(kind)\0\(raw)".utf8)
        let hex = Insecure.SHA1.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        return "agy:\(kind)-\(hex.prefix(12)):\(meter)"
    }

    /// Single-pass inverse of Python's legacy `.replace("%", "%25").replace(":", "%3A")`.
    private static func unescapeLegacyAgyToken(_ token: Substring) -> String {
        var out = ""
        var i = token.startIndex
        while i < token.endIndex {
            if token[i] == "%", let end = token.index(i, offsetBy: 3, limitedBy: token.endIndex) {
                let seq = token[i..<end]
                if seq == "%3A" || seq == "%3a" {
                    out.append(":")
                    i = end
                    continue
                }
                if seq == "%25" {
                    out.append("%")
                    i = end
                    continue
                }
            }
            out.append(token[i])
            i = token.index(after: i)
        }
        return out
    }

    private static func normalizedDualSlots(ids rawIDs: [String], titles rawTitles: [String]) -> ([String], [String]) {
        var outIDs = ["", ""]
        var outTitles = [
            rawTitles.count > 0 ? clampDualTitle(rawTitles[0]) : "",
            rawTitles.count > 1 ? clampDualTitle(rawTitles[1]) : "",
        ]
        for idx in 0..<min(2, rawIDs.count) {
            let trimmed = rawIDs[idx].trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty {
                outIDs[idx] = ""
            } else if let migrated = normalizeAccountPin(trimmed) {
                outIDs[idx] = migrated
            } else {
                outIDs[idx] = ""
                outTitles[idx] = ""
            }
        }
        let compactIDs: [String]
        if outIDs.allSatisfy(\.isEmpty) {
            compactIDs = []
        } else if outIDs[1].isEmpty {
            compactIDs = [outIDs[0]]
        } else {
            compactIDs = outIDs
        }
        return (compactIDs, normalizedDualSeatTitles(outTitles))
    }

    private static func normalizedDualSeatTitles(_ raw: [String]) -> [String] {
        let clamped = raw.prefix(2).map(clampDualTitle)
        if clamped.allSatisfy(\.isEmpty) { return [] }
        if clamped.count == 2 && clamped[1].isEmpty {
            return [clamped[0]]
        }
        return Array(clamped)
    }
}

public protocol PreferencesStore: Sendable {
    func load() -> HeadroomPreferences
    func save(_ prefs: HeadroomPreferences)
}

public struct UserDefaultsPreferencesStore: PreferencesStore {
    private let suiteName: String?

    public init(suiteName: String? = nil) {
        self.suiteName = suiteName
    }

    private var defaults: UserDefaults {
        suiteName.flatMap(UserDefaults.init(suiteName:)) ?? .standard
    }

    public func load() -> HeadroomPreferences {
        let d = defaults
        let mode = d.string(forKey: "headroom.iconMode").flatMap(MenuBarIconMode.init(rawValue:)) ?? .vendorRings
        let semantic: Bool = d.object(forKey: "headroom.semanticColors") == nil ? true : d.bool(forKey: "headroom.semanticColors")
        let cadence: RefreshCadence = d.object(forKey: "headroom.refreshCadence") == nil
            ? .fiveMinutes
            : (RefreshCadence(rawValue: d.integer(forKey: "headroom.refreshCadence")) ?? .fiveMinutes)
        let display = d.string(forKey: "headroom.displayMode").flatMap(UsageDisplayMode.init(rawValue:)) ?? .used
        let dualSeats = d.stringArray(forKey: "headroom.dualSeatIDs") ?? []
        let dualTitles = d.stringArray(forKey: "headroom.dualSeatTitles") ?? []
        let prefs = HeadroomPreferences(
            iconMode: mode,
            useSemanticColors: semantic,
            refreshCadence: cadence,
            displayMode: display,
            dualSeatIDs: dualSeats,
            dualSeatTitles: dualTitles,
            thebeesPath: d.string(forKey: "headroom.thebeesPath") ?? ""
        )
        if d.object(forKey: "headroom.dualSeatIDs") != nil && prefs.dualSeatIDs != dualSeats {
            d.set(prefs.dualSeatIDs, forKey: "headroom.dualSeatIDs")
            if d.object(forKey: "headroom.dualSeatTitles") != nil || !prefs.dualSeatTitles.isEmpty {
                d.set(prefs.dualSeatTitles, forKey: "headroom.dualSeatTitles")
            }
        }
        return prefs
    }

    public func save(_ prefs: HeadroomPreferences) {
        let d = defaults
        d.set(prefs.iconMode.rawValue, forKey: "headroom.iconMode")
        d.set(prefs.useSemanticColors, forKey: "headroom.semanticColors")
        d.set(prefs.refreshCadence.rawValue, forKey: "headroom.refreshCadence")
        d.set(prefs.displayMode.rawValue, forKey: "headroom.displayMode")
        d.set(prefs.dualSeatIDs, forKey: "headroom.dualSeatIDs")
        d.set(prefs.dualSeatTitles, forKey: "headroom.dualSeatTitles")
        d.set(prefs.thebeesPath, forKey: "headroom.thebeesPath")
    }
}

public final class InMemoryPreferencesStore: PreferencesStore, @unchecked Sendable {
    private let lock = NSLock()
    private var prefs: HeadroomPreferences

    public init(_ prefs: HeadroomPreferences = HeadroomPreferences()) {
        self.prefs = prefs
    }

    public func load() -> HeadroomPreferences {
        lock.lock()
        defer { lock.unlock() }
        return prefs
    }

    public func save(_ prefs: HeadroomPreferences) {
        lock.lock()
        self.prefs = prefs
        lock.unlock()
    }
}
