import HeadroomCore
import SwiftUI

struct SpeedSectionView: View {
    let model: HeadroomModel

    private static let colDecodeWidth: CGFloat = 94
    private static let colDeltaWidth: CGFloat = 54
    private static let colTtftWidth: CGFloat = 38
    private static let colSparkWidth: CGFloat = 58

    var body: some View {
        if let snapshot = model.speedSnapshot, snapshot.isAvailable {
            let rows = model.visibleSpeedModels
            let slots = snapshot.daySlots(maxSlots: 14)
            let maxRate = rows.map(\.displayRate).max() ?? snapshot.maxDisplayRate

            VStack(spacing: 0) {
                Rectangle()
                    .fill(.separator)
                    .frame(height: Metrics.separatorHeight)
                    .padding(.top, 2)

                sectionHeader(snapshot: snapshot)
                columnHeader(slots: slots)

                VStack(spacing: Metrics.speedRowSpacing) {
                    ForEach(rows) { item in
                        let isFastest = maxRate > 0 && abs(item.displayRate - maxRate) < 0.5
                        let isDetailOpen = model.expandedSpeedModelID == item.id

                        SpeedRowView(
                            summary: item,
                            maxRate: maxRate,
                            daySlots: slots,
                            isFastest: isFastest,
                            isExpanded: isDetailOpen,
                            colDecodeWidth: Self.colDecodeWidth,
                            colDeltaWidth: Self.colDeltaWidth,
                            colTtftWidth: Self.colTtftWidth,
                            colSparkWidth: Self.colSparkWidth
                        ) {
                            model.toggleSpeedModelDetail(item.id)
                        }

                        if isDetailOpen {
                            SpeedDailyDetailView(summary: item)
                        }
                    }
                }
                .padding(.bottom, Metrics.bodyVerticalPadding)
            }
        }
    }

    private func sectionHeader(snapshot: SpeedSnapshot) -> some View {
        HStack(spacing: 6) {
            Image(systemName: "bolt.fill")
                .font(.system(size: 9, weight: .semibold))
                .foregroundStyle(SpeedPalette.cyan)

            Text("MODEL SPEED")
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundStyle(.tertiary)

            Text("· 14d · \(SpeedFormatting.steps(snapshot.totalSteps)) steps")
                .font(.system(size: 9.5).monospacedDigit())
                .foregroundStyle(.tertiary)
                .lineLimit(1)

            Spacer(minLength: 4)

            if model.speedExpanded {
                HStack(spacing: 2) {
                    ForEach(SpeedSortOrder.allCases) { order in
                        let active = model.speedSortOrder == order
                        Button {
                            model.speedSortOrder = order
                        } label: {
                            Text(order.title)
                                .font(.system(size: 9, weight: active ? .semibold : .medium))
                                .foregroundStyle(active ? .primary : .secondary)
                                .padding(.horizontal, 5)
                                .frame(height: 16)
                                .background(
                                    Capsule().fill(active ? Color.primary.opacity(0.14) : .clear)
                                )
                        }
                        .buttonStyle(.plain)
                        .focusEffectDisabled()
                    }
                }
            }

            if model.canExpandSpeed {
                Button {
                    model.speedExpanded.toggle()
                } label: {
                    HStack(spacing: 3) {
                        Text(model.speedExpanded ? "Top \(HeadroomModel.collapsedSpeedLimit)" : "All \(snapshot.models.count)")
                            .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
                        Image(systemName: model.speedExpanded ? "chevron.up" : "chevron.down")
                            .font(.system(size: 7.5, weight: .bold))
                    }
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 6)
                    .frame(height: 17)
                    .background(Capsule().fill(Color.primary.opacity(0.08)))
                }
                .buttonStyle(.plain)
                .focusEffectDisabled()
                .help(model.speedExpanded ? "Show top \(HeadroomModel.collapsedSpeedLimit) models" : "Show all \(snapshot.models.count) models")
            }
        }
        .padding(.horizontal, 16)
        .frame(height: Metrics.speedSectionHeaderHeight)
    }

    private func columnHeader(slots: [String]) -> some View {
        let trendTitle = slots.count >= 2 ? "\(slots.count)D" : "TREND"

        return HStack(spacing: 0) {
            Text("MODEL")
                .frame(maxWidth: .infinity, alignment: .leading)
            Text("DECODE")
                .frame(width: Self.colDecodeWidth, alignment: .leading)
            Text("VS PREV")
                .frame(width: Self.colDeltaWidth, alignment: .trailing)
            Text("TTFT")
                .frame(width: Self.colTtftWidth, alignment: .trailing)
            Text(trendTitle)
                .frame(width: Self.colSparkWidth, alignment: .trailing)
        }
        .font(.system(size: 8.5, weight: .semibold).monospacedDigit())
        .foregroundStyle(.quaternary)
        .padding(.horizontal, 16)
        .frame(height: Metrics.speedColumnHeaderHeight)
    }
}

private struct SpeedRowView: View {
    let summary: ModelSpeedSummary
    let maxRate: Double
    let daySlots: [String]
    let isFastest: Bool
    let isExpanded: Bool
    let colDecodeWidth: CGFloat
    let colDeltaWidth: CGFloat
    let colTtftWidth: CGFloat
    let colSparkWidth: CGFloat
    let toggle: () -> Void
    @State private var hovering = false

    private var ratio: Double {
        guard maxRate > 0 else { return 0 }
        return min(max(summary.displayRate / maxRate, 0), 1)
    }

    var body: some View {
        Button(action: toggle) {
            HStack(spacing: 0) {
                HStack(spacing: 5) {
                    Circle()
                        .fill(SpeedPalette.harnessColor(summary.harness))
                        .frame(width: 5.5, height: 5.5)
                    Text(summary.model)
                        .font(.system(size: 11, weight: isExpanded ? .semibold : .medium))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.trailing, 6)

                HStack(spacing: 5) {
                    Text(SpeedFormatting.rate(summary.displayRate, approximate: summary.isApproximate))
                        .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(isFastest ? SpeedPalette.gold : .primary)
                        .frame(width: 48, alignment: .trailing)
                        .lineLimit(1)
                    SpeedBarView(ratio: ratio)
                        .frame(width: 40, height: 5.5)
                }
                .frame(width: colDecodeWidth, alignment: .leading)

                DeltaPill(deltaPct: summary.deltaPct)
                    .frame(width: colDeltaWidth, alignment: .trailing)

                Text(SpeedFormatting.ttft(summary.overall.ttftSec))
                    .font(.system(size: 10).monospacedDigit())
                    .foregroundStyle(summary.overall.ttftSec == nil ? .quaternary : .secondary)
                    .frame(width: colTtftWidth, alignment: .trailing)

                HStack(spacing: 0) {
                    Spacer(minLength: 0)
                    SparklineView(
                        daily: summary.daily,
                        slots: daySlots,
                        deltaPct: summary.deltaPct
                    )
                    .frame(width: 50, height: 13)
                }
                .frame(width: colSparkWidth, alignment: .trailing)
            }
            .padding(.horizontal, 8)
            .frame(height: Metrics.speedRowHeight)
            .contentShape(Rectangle())
        }
        .buttonStyle(SpeedRowButtonStyle(isExpanded: isExpanded, hovering: hovering))
        .focusEffectDisabled()
        .onHover { hovering = $0 }
        .padding(.horizontal, 8)
        .help(tooltipText)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(summary.model) on \(summary.harness)")
        .accessibilityValue(accessibilitySummary)
    }

    private var tooltipText: String {
        var parts = ["\(summary.model) (\(summary.harness))"]
        parts.append("Decode: \(SpeedFormatting.rate(summary.displayRate, approximate: summary.isApproximate))")
        if let e2e = summary.overall.e2eLargeTokS {
            parts.append("E2E ≥2k: \(SpeedFormatting.rate(e2e))")
        }
        if let r2 = summary.overall.r2 {
            parts.append(String(format: "R² %.2f", r2))
        }
        parts.append("\(SpeedFormatting.steps(summary.overall.steps)) steps")
        parts.append("Click for daily breakdown")
        return parts.joined(separator: " · ")
    }

    private var accessibilitySummary: String {
        var parts = [SpeedFormatting.rate(summary.displayRate, approximate: summary.isApproximate)]
        if let d = summary.deltaPct {
            parts.append(SpeedFormatting.delta(d))
        }
        if let ttft = summary.overall.ttftSec {
            parts.append("TTFT \(SpeedFormatting.ttft(ttft))")
        }
        return parts.joined(separator: ", ")
    }
}

private struct SpeedDailyDetailView: View {
    let summary: ModelSpeedSummary

    private var recentDays: [SpeedDailyRow] {
        Array(summary.daily.suffix(7))
    }

    private var maxDayRate: Double {
        recentDays.map(\.metrics.decodeTokS).max() ?? summary.displayRate
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(summary.harness)
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(SpeedPalette.harnessColor(summary.harness))
                    .padding(.horizontal, 5)
                    .padding(.vertical, 1)
                    .background(Capsule().fill(SpeedPalette.harnessColor(summary.harness).opacity(0.16)))

                if !summary.provider.isEmpty {
                    Text(summary.provider)
                        .font(.system(size: 9.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }

                Text("\(SpeedFormatting.steps(summary.overall.steps)) steps")
                    .font(.system(size: 9.5).monospacedDigit())
                    .foregroundStyle(.secondary)

                if let r2 = summary.overall.r2 {
                    Text(String(format: "· R² %.2f", r2))
                        .font(.system(size: 9.5).monospacedDigit())
                        .foregroundStyle(.tertiary)
                } else {
                    Text("· \(summary.overall.method.label)")
                        .font(.system(size: 9.5))
                        .foregroundStyle(.tertiary)
                }

                Spacer(minLength: 4)

                if let e2e = summary.overall.e2eLargeTokS {
                    Text("E2E ≥2k \(SpeedFormatting.rate(e2e))")
                        .font(.system(size: 9.5).monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
            .frame(height: Metrics.speedDetailHeaderHeight - 4)

            ForEach(recentDays) { row in
                let ratio = maxDayRate > 0 ? min(max(row.metrics.decodeTokS / maxDayRate, 0), 1) : 0
                HStack(spacing: 6) {
                    Text(SpeedFormatting.shortDay(row.day))
                        .font(.system(size: 9.5).monospacedDigit())
                        .foregroundStyle(.secondary)
                        .frame(width: 36, alignment: .leading)

                    Text(SpeedFormatting.rate(row.metrics.decodeTokS, approximate: row.metrics.method == .e2e))
                        .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(.primary)
                        .frame(width: 48, alignment: .trailing)

                    SpeedBarView(ratio: ratio)
                        .frame(maxWidth: .infinity)
                        .frame(height: 5)

                    Text(fitLabel(row.metrics))
                        .font(.system(size: 9).monospacedDigit())
                        .foregroundStyle(.tertiary)
                        .frame(width: 42, alignment: .trailing)

                    Text(SpeedFormatting.ttft(row.metrics.ttftSec))
                        .font(.system(size: 9.5).monospacedDigit())
                        .foregroundStyle(.secondary)
                        .frame(width: 34, alignment: .trailing)

                    Text(SpeedFormatting.steps(row.metrics.steps))
                        .font(.system(size: 9).monospacedDigit())
                        .foregroundStyle(.tertiary)
                        .frame(width: 38, alignment: .trailing)
                }
                .frame(height: Metrics.speedDetailRowHeight)
            }

            if !summary.contextTtft.isEmpty {
                HStack(spacing: 6) {
                    Text("TTFT")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(.tertiary)
                    ForEach(summary.contextTtft.prefix(4)) { bucket in
                        Text("\(bucket.label) \(SpeedFormatting.ttft(bucket.medianSec))")
                            .font(.system(size: 9).monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.top, 2)
                .frame(height: Metrics.speedDetailContextHeight)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(
            RoundedRectangle(cornerRadius: 6)
                .fill(Color.primary.opacity(0.045))
        )
        .padding(.horizontal, 14)
        .padding(.bottom, 2)
    }

    private func fitLabel(_ m: SpeedRateMetrics) -> String {
        switch m.method {
        case .exact: return "exact"
        case .ols:
            if let r2 = m.r2 { return String(format: "R² %.2f", r2) }
            return "ols"
        case .e2e: return "e2e"
        }
    }
}

private struct SpeedBarView: View {
    let ratio: Double

    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let h = geo.size.height
            let filled = max(ratio > 0 ? 3 : 0, w * min(max(ratio, 0), 1))
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(Color.primary.opacity(0.10))
                if filled > 0 {
                    Capsule()
                        .fill(SpeedPalette.barColor(ratio: ratio))
                        .frame(width: min(w, filled), height: h)
                }
            }
        }
    }
}

private struct SparklineView: View {
    let daily: [SpeedDailyRow]
    let slots: [String]
    let deltaPct: Double?

    var body: some View {
        Canvas { context, size in
            guard !slots.isEmpty, size.width > 0, size.height > 0 else { return }
            let byDay = Dictionary(
                daily.map { ($0.day, $0.metrics.decodeTokS) },
                uniquingKeysWith: { _, latest in latest }
            )
            let active = slots.compactMap { byDay[$0] }
            let minV = active.min() ?? 0
            let maxV = active.max() ?? 0
            let span = maxV - minV
            let lastActiveDay = daily.last?.day

            let count = slots.count
            let gap: CGFloat = 1.2
            let totalGap = gap * CGFloat(max(0, count - 1))
            let barW = max(1.5, (size.width - totalGap) / CGFloat(count))
            let maxH = size.height

            for (idx, day) in slots.enumerated() {
                let x = CGFloat(idx) * (barW + gap)
                if let val = byDay[day] {
                    let norm: Double = span <= 1e-6 ? 0.6 : (val - minV) / span
                    let barH = max(3.0, CGFloat(0.22 + norm * 0.78) * maxH)
                    let rect = CGRect(x: x, y: maxH - barH, width: barW, height: barH)
                    let path = Path(roundedRect: rect, cornerRadius: min(1.0, barW / 2))
                    let color: Color
                    if day == lastActiveDay {
                        if let d = deltaPct, d >= 5.0 {
                            color = SpeedPalette.green
                        } else if let d = deltaPct, d <= -5.0 {
                            color = SpeedPalette.red
                        } else {
                            color = SpeedPalette.cyan
                        }
                    } else {
                        color = SpeedPalette.sparkBlue
                    }
                    context.fill(path, with: .color(color))
                } else {
                    let dotH: CGFloat = 1.5
                    let rect = CGRect(x: x, y: maxH - dotH, width: barW, height: dotH)
                    context.fill(Path(rect), with: .color(Color.primary.opacity(0.14)))
                }
            }
        }
    }
}

private struct DeltaPill: View {
    let deltaPct: Double?

    private var style: (fg: Color, bg: Color) {
        guard let d = deltaPct, d.isFinite else {
            return (.secondary.opacity(0.45), .clear)
        }
        if d >= 5.0 {
            return (Color(red: 0.32, green: 0.90, blue: 0.60), Color(red: 0.23, green: 0.82, blue: 0.52).opacity(0.16))
        }
        if d <= -5.0 {
            return (Color(red: 1.0, green: 0.48, blue: 0.48), Color(red: 1.0, green: 0.35, blue: 0.37).opacity(0.16))
        }
        return (.secondary, .clear)
    }

    var body: some View {
        let text = SpeedFormatting.delta(deltaPct)
        Text(text)
            .font(.system(size: 9, weight: .semibold).monospacedDigit())
            .foregroundStyle(style.fg)
            .padding(.horizontal, style.bg == .clear ? 2 : 5)
            .frame(height: 16)
            .background(Capsule().fill(style.bg))
            .fixedSize()
    }
}

private struct SpeedRowButtonStyle: ButtonStyle {
    let isExpanded: Bool
    let hovering: Bool

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background {
                ZStack {
                    RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(isExpanded ? 0.08 : 0))
                    RoundedRectangle(cornerRadius: 6).fill(.quaternary).opacity(hovering ? 1 : 0)
                    RoundedRectangle(cornerRadius: 6).fill(.tertiary).opacity(configuration.isPressed ? 1 : 0)
                }
            }
    }
}

enum SpeedPalette {
    static let cyan = Color(red: 0.36, green: 0.92, blue: 0.98)
    static let green = Color(red: 0.30, green: 0.89, blue: 0.58)
    static let gold = Color(red: 0.97, green: 0.82, blue: 0.34)
    static let coral = Color(red: 0.95, green: 0.48, blue: 0.36)
    static let red = Color(red: 1.0, green: 0.42, blue: 0.44)
    static let sparkBlue = Color(red: 0.37, green: 0.68, blue: 1.0)

    static func barColor(ratio: Double) -> Color {
        if ratio >= 0.82 { return cyan }
        if ratio >= 0.55 { return green }
        if ratio >= 0.32 { return gold }
        return coral
    }

    static func harnessColor(_ harness: String) -> Color {
        switch harness.lowercased() {
        case "agy": return cyan
        case "claude": return Color(red: 0.97, green: 0.65, blue: 0.30)
        case "codex": return green
        case "omp": return Color(red: 0.72, green: 0.55, blue: 0.98)
        default: return .secondary
        }
    }
}
