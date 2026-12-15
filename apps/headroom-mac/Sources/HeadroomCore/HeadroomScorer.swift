import Foundation

public enum HeadroomScorer {
    public static let longWindowThresholdHours: Double = 24.0
    public static let outOfCreditsNote = "out of credits"

    public static func score(
        readings: [SeatReading],
        config: HeadroomConfig = .default,
        now: TimeInterval
    ) -> HeadroomSnapshot {
        // Apply visibility and label/subtitle/command overrides from config.
        let visibleReadings: [SeatReading] = readings.compactMap { reading in
            if config.isDisabled(reading.id) { return nil }
            let policy = config.seats[reading.id]
            var copy = reading
            if let label = policy?.label, !label.isEmpty { copy.name = label }
            if let subtitle = policy?.subtitle, !subtitle.isEmpty { copy.subtitle = subtitle }
            if let command = policy?.command, !command.isEmpty { copy.command = command }
            return copy
        }

        // First pass: raw score per seat (so deferWhileUsable rules can check target seat usability).
        var rawScores: [String: HeadroomScore] = [:]
        for reading in visibleReadings {
            rawScores[reading.id] = computeRawScore(reading, config: config, now: now)
        }

        // Second pass: apply deferral, weighting, and bonuses.
        struct Intermediate {
            let reading: SeatReading
            let score: HeadroomScore
            let tier: Int
            let inlineNote: String
            let detailNote: String
        }

        var items: [Intermediate] = []
        for reading in visibleReadings {
            let policy = config.seats[reading.id]
            let raw = rawScores[reading.id] ?? .unknown(reason: "no data")
            let tier = rankTier(for: reading)

            if let targetId = policy?.deferWhileUsable,
               let targetScore = rawScores[targetId],
               targetScore.isReady {
                let reason = "deferred while \(targetId) is usable"
                let detail: String
                if case let .available(_, rawVal) = raw {
                    detail = "Deferred while \(targetId) is usable (\(projectionSummary(raw: rawVal, reservePct: nil)))"
                } else {
                    detail = "Deferred while \(targetId) is usable"
                }
                items.append(Intermediate(
                    reading: reading,
                    score: .deferred(reason: reason),
                    tier: tier,
                    inlineNote: "waits for \(targetId)",
                    detailNote: detail
                ))
                continue
            }

            switch raw {
            case let .available(_, rawVal):
                let weight = policy?.weight ?? 1.0
                let weighted: Double
                if weight == 1.0 {
                    weighted = rawVal
                } else {
                    weighted = rawVal >= 0 ? rawVal * weight : rawVal / weight
                }
                let vendorBonus = reading.isAuxiliaryPool ? 0.0 : (config.vendorBonus[reading.vendor.rawValue] ?? 0.0)
                let seatBonus = policy?.bonus ?? 0.0
                let totalBonus = vendorBonus + seatBonus
                let effective = weighted + totalBonus

                let reservePct: Int? = {
                    guard let reserve = policy?.weeklyReservePct, reserve > config.floorPct else { return nil }
                    return Int(reserve.rounded())
                }()

                var inlineParts: [String] = []
                if let reservePct, !reading.subtitle.localizedCaseInsensitiveContains("res") {
                    inlineParts.append("\(reservePct)% res")
                }
                if weight != 1.0 {
                    inlineParts.append("\(formatWeight(weight))×")
                }
                if totalBonus != 0 {
                    let b = Int(totalBonus.rounded())
                    inlineParts.append(b > 0 ? "+\(b) pref" : "\(b) pref")
                }

                var detailParts: [String] = [projectionSummary(raw: rawVal, reservePct: reservePct)]
                var modifierParts: [String] = []
                if weight != 1.0 { modifierParts.append("\(formatWeight(weight))× weight") }
                if totalBonus != 0 {
                    let b = Int(totalBonus.rounded())
                    modifierParts.append(b > 0 ? "+\(b) preference" : "\(b) preference")
                }
                if !modifierParts.isEmpty {
                    detailParts.append("\(modifierParts.joined(separator: ", ")) (rank \(formatSigned(effective)))")
                }
                if reading.isAuxiliaryPool {
                    detailParts.append("auxiliary pool")
                }

                items.append(Intermediate(
                    reading: reading,
                    score: .available(effective: effective, raw: rawVal),
                    tier: tier,
                    inlineNote: inlineParts.joined(separator: " · "),
                    detailNote: detailParts.joined(separator: " · ")
                ))
            case let .throttled(reason):
                items.append(Intermediate(reading: reading, score: .throttled(reason: reason), tier: tier, inlineNote: "", detailNote: reason))
            case let .deferred(reason):
                items.append(Intermediate(reading: reading, score: .deferred(reason: reason), tier: tier, inlineNote: "", detailNote: reason))
            case let .unknown(reason):
                items.append(Intermediate(reading: reading, score: .unknown(reason: reason), tier: tier, inlineNote: "", detailNote: reason))
            }
        }

        // Choose the single best primary seat (auxiliary pools don't compete for #1 recommendation unless no primary exists).
        let primaryUsable = items.filter { !$0.reading.isAuxiliaryPool && $0.score.isReady }
        let usablePool = primaryUsable.isEmpty ? items.filter { $0.score.isReady } : primaryUsable
        let bestId = usablePool.max { lhs, rhs in
            let ls = lhs.score.numericScore ?? -.infinity
            let rs = rhs.score.numericScore ?? -.infinity
            if abs(ls - rs) > 1e-9 { return ls < rs }
            if lhs.tier != rhs.tier { return lhs.tier > rhs.tier }
            return lhs.reading.id > rhs.reading.id
        }?.reading.id

        // Deterministic ordering: by vendor sortOrder, then by seat id (with primary before auxiliary within vendor).
        let sorted = items.sorted { a, b in
            if a.reading.vendor.sortOrder != b.reading.vendor.sortOrder {
                return a.reading.vendor.sortOrder < b.reading.vendor.sortOrder
            }
            return a.reading.id.localizedStandardCompare(b.reading.id) == .orderedAscending
        }

        let scored = sorted.map { item in
            ScoredSeat(
                reading: item.reading,
                score: item.score,
                rankTier: item.tier,
                isBest: item.reading.id == bestId,
                inlineNote: item.inlineNote,
                detailNote: item.detailNote
            )
        }
        return HeadroomSnapshot(seats: scored, collectedAt: now)
    }

    public static func computeRawScore(
        _ reading: SeatReading,
        config: HeadroomConfig,
        now: TimeInterval
    ) -> HeadroomScore {
        if reading.note == outOfCreditsNote {
            return .throttled(reason: "out of credits")
        }
        guard !reading.windows.isEmpty else {
            return .unknown(reason: reading.note.isEmpty ? "no data" : reading.note)
        }

        let policy = config.seats[reading.id]
        let longFloor = max(config.floorPct, policy?.weeklyReservePct ?? config.floorPct)

        let reached = (reading.limitReached?.isEmpty == false) && !reading.windows.contains(where: \.rolled)
        let minFree = reading.windows.map(\.remaining).min() ?? 0
        if reached || minFree < config.floorPct {
            return .throttled(reason: "under \(Int(config.floorPct.rounded()))% floor")
        }

        let longs = reading.windows.filter { $0.lengthHours >= longWindowThresholdHours }
        guard let longWindow = longs.max(by: { $0.lengthHours < $1.lengthHours }) else {
            return .available(effective: 0, raw: 0)
        }

        let free = longWindow.remaining
        if longFloor > config.floorPct && free <= longFloor {
            return .throttled(reason: "keeping >=\(Int(longFloor.rounded()))% weekly reserve")
        }

        let leftHours = longWindow.hoursLeft(at: now)
        let raw: Double
        if longFloor > config.floorPct {
            let spendableCap = 100.0 - longFloor
            raw = (free - longFloor) - (config.dailyPacePct * spendableCap / 100.0) / 24.0 * leftHours
        } else {
            raw = free - config.dailyPacePct / 24.0 * leftHours
        }
        return .available(effective: raw, raw: raw)
    }

    private static func rankTier(for reading: SeatReading) -> Int {
        switch reading.vendor {
        case .antigravity: 0
        case .codex: 1
        case .claude: 2
        }
    }

    private static func projectionSummary(raw: Double, reservePct: Int?) -> String {
        let rounded = Int(raw.rounded())
        let scope = reservePct.map { " above \($0)% reserve" } ?? ""
        if rounded > 0 {
            return "Projected +\(rounded)% unused\(scope) at reset"
        }
        if rounded < 0 {
            return "Projected \(abs(rounded))% ahead of pace\(scope)"
        }
        return "On pace\(scope)"
    }

    private static func formatWeight(_ weight: Double) -> String {
        let rounded = (weight * 100).rounded() / 100
        if rounded == rounded.rounded() {
            return "\(Int(rounded))"
        }
        if (rounded * 10).rounded() == rounded * 10 {
            return String(format: "%.1f", rounded)
        }
        return String(format: "%.2f", rounded)
    }

    private static func formatSigned(_ value: Double) -> String {
        let rounded = Int(value.rounded())
        return rounded > 0 ? "+\(rounded)" : "\(rounded)"
    }
}
