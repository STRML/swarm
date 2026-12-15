import HeadroomCore
import SwiftUI

struct MatrixView: View {
    let model: HeadroomModel

    private static let col5hWidth: CGFloat = 90
    private static let col7dWidth: CGFloat = 92
    private static let colScoreWidth: CGFloat = 72

    var body: some View {
        let accounts = model.snapshot.accounts
        if accounts.isEmpty && !model.hasSpeedData {
            VStack(spacing: 0) {
                columnHeader
                emptyState
            }
        } else {
            ScrollView {
                VStack(spacing: 0) {
                    if !accounts.isEmpty {
                        columnHeader
                        VStack(spacing: Metrics.rowSpacing) {
                            ForEach(Array(accounts.enumerated()), id: \.element.id) { index, account in
                                if index > 0 && accounts[index - 1].vendor != account.vendor {
                                    vendorDivider
                                }
                                AccountRowView(
                                    account: account,
                                    isBest: model.snapshot.isBest(account),
                                    now: model.now,
                                    displayMode: model.preferences.displayMode,
                                    isFocused: model.focusedSeatID == account.id,
                                    col5hWidth: Self.col5hWidth,
                                    col7dWidth: Self.col7dWidth,
                                    colScoreWidth: Self.colScoreWidth
                                ) {
                                    model.copySeatCommand(account)
                                }
                            }
                        }
                        .padding(.vertical, Metrics.bodyVerticalPadding)
                    }

                    SpeedSectionView(model: model)
                }
            }
        }
    }

    private var vendorDivider: some View {
        Rectangle()
            .fill(Color.primary.opacity(0.07))
            .frame(height: 1)
            .padding(.horizontal, 14)
            .padding(.vertical, 3)
    }

    private var columnHeader: some View {
        let modeSuffix = model.preferences.displayMode.shortLabel
        let dailyPct = Int(model.snapshot.dailyPct.rounded())
        return HStack(spacing: 0) {
            Text("SUBSCRIPTION")
                .frame(maxWidth: .infinity, alignment: .leading)
            Text("5-HOUR")
                .frame(width: Self.col5hWidth, alignment: .leading)
                .help("5-hour window (% \(modeSuffix))")
            Text("7-DAY")
                .frame(width: Self.col7dWidth, alignment: .leading)
                .help("7-day window (% \(modeSuffix))")
            Text("HEADROOM")
                .frame(width: Self.colScoreWidth, alignment: .trailing)
                .help("thebees score: projected 7-day % unused at reset at \(dailyPct)%/day (★ is its pick)")
        }
        .font(.system(size: 9.5, weight: .semibold))
        .foregroundStyle(.tertiary)
        .padding(.horizontal, 16)
        .frame(height: Metrics.columnHeaderHeight)
    }

    private var emptyState: some View {
        let failure = model.lastError
        return VStack(spacing: 6) {
            Image(systemName: failure == nil ? "gauge.with.dots.needle.0percent" : "exclamationmark.triangle")
                .font(.system(size: 22))
                .foregroundStyle(.tertiary)
            Text(failure?.title ?? "No metered accounts yet")
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.secondary)
            Text(failure?.detail ?? "Run thebees init in a terminal to set up your seats, then press ⌘R.")
                .font(.system(size: 11))
                .foregroundStyle(.tertiary)
                .multilineTextAlignment(.center)
                .lineLimit(3)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(20)
    }
}

private struct AccountRowView: View {
    let account: AccountReading
    let isBest: Bool
    let now: TimeInterval
    let displayMode: UsageDisplayMode
    let isFocused: Bool
    let col5hWidth: CGFloat
    let col7dWidth: CGFloat
    let colScoreWidth: CGFloat
    let activate: () -> Void
    @State private var hovering = false

    private var subtitleText: String {
        var parts = [account.subtitle.isEmpty ? VendorDisplay.displayName(account.vendor) : account.subtitle]
        if account.state == .failed {
            parts.append(account.note)
        }
        parts.append(contentsOf: account.limitLabels(for: displayMode))
        return parts.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    var body: some View {
        Button(action: activate) {
            HStack(spacing: 0) {
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 5) {
                        Text(account.name)
                            .font(.system(size: 12, weight: isBest ? .semibold : .medium))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                        if account.blocked {
                            BlockedBadge()
                        }
                    }
                    Text(subtitleText)
                        .font(.system(size: 9.5))
                        .foregroundStyle(account.state == .failed ? ScorePill.failedTint : Color.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.trailing, 6)

                windowCell(account.window5h, isShort: true, reserved: false)
                    .frame(width: col5hWidth, alignment: .leading)

                windowCell(account.window7d, isShort: false, reserved: account.isReserved)
                    .frame(width: col7dWidth, alignment: .leading)

                ScorePill(account: account, isBest: isBest)
                    .frame(width: colScoreWidth, alignment: .trailing)
            }
            .padding(.horizontal, 8)
            .frame(height: Metrics.rowHeight)
            .contentShape(Rectangle())
        }
        .buttonStyle(AccountRowButtonStyle(isBest: isBest, isFocused: isFocused, hovering: hovering))
        .focusEffectDisabled()
        .onHover { hovering = $0 }
        .padding(.horizontal, 8)
        .help(tooltipText)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(account.name)
        .accessibilityValue(accessibilitySummary)
    }

    @ViewBuilder
    private func windowCell(_ window: QuotaWindow?, isShort: Bool, reserved: Bool) -> some View {
        if let window, !isShort || window.isActiveShortWindow {
            let shown = displayMode.displayPercent(fromUsed: window.used)
            let countdown = UsageFormatting.countdown(until: window.resetsAt, now: now)
            HStack(spacing: 6) {
                RingGaugeView(
                    usedPercent: window.used,
                    diameter: 14,
                    lineWidth: 2.2,
                    reserved: reserved,
                    displayMode: displayMode
                )
                VStack(alignment: .leading, spacing: 0.5) {
                    Text("\(Int(shown.rounded()))%")
                        .font(.system(size: 11, weight: .semibold).monospacedDigit())
                        .foregroundStyle(.primary)
                    Text(window.rolled ? "\(countdown) (rolled)" : countdown)
                        .font(.system(size: 9).monospacedDigit())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                }
            }
        } else {
            Text("—")
                .font(.system(size: 11).monospacedDigit())
                .foregroundStyle(.quaternary)
                .padding(.leading, 4)
        }
    }

    private var tooltipText: String {
        var parts: [String] = []
        if !account.note.isEmpty { parts.append(account.note) }
        if account.blocked { parts.append("Blocked: thebees will not pick this account") }
        let seatScores = account.differingSeatScores.map { seat in
            "\(seat.seat) \(Self.verdict(seat))\(seat.blocked ? " (blocked)" : "")"
        }
        if !seatScores.isEmpty { parts.append(seatScores.joined(separator: ", ")) }
        if let command = account.command { parts.append("Click to copy: \(command)") }
        return parts.joined(separator: " · ")
    }

    private static func verdict(_ seat: SeatScoreSummary) -> String {
        if let score = seat.score {
            let rounded = UsageFormatting.roundedInt(score)
            return rounded > 0 ? "+\(rounded)%" : "\(rounded)%"
        }
        return seat.reason == .reserve ? "reserve" : seat.state.rawValue
    }

    private var accessibilitySummary: String {
        var parts: [String] = []
        let label = displayMode.shortLabel
        if let w5 = account.window5h, w5.isActiveShortWindow {
            let pct = Int(displayMode.displayPercent(fromUsed: w5.used).rounded())
            parts.append("5-hour \(pct) percent \(label)")
        }
        if let w7 = account.window7d {
            let pct = Int(displayMode.displayPercent(fromUsed: w7.used).rounded())
            parts.append("7-day \(pct) percent \(label)")
        }
        parts.append("score \(account.badgeText)")
        if account.blocked { parts.append("blocked") }
        return parts.joined(separator: ", ")
    }
}

private struct BlockedBadge: View {
    var body: some View {
        Text("blocked")
            .font(.system(size: 8.5, weight: .semibold))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 4)
            .padding(.vertical, 1)
            .background(Capsule().fill(Color.primary.opacity(0.10)))
            .fixedSize()
    }
}

private struct ScorePill: View {
    static let failedTint = Color(red: 1.0, green: 0.45, blue: 0.45)
    private static let quiet = (fg: Color.secondary, bg: Color.primary.opacity(0.07))
    private static let alarm = (fg: failedTint, bg: Color(red: 1.0, green: 0.35, blue: 0.37).opacity(0.16))

    let account: AccountReading
    let isBest: Bool

    private var text: String {
        isBest ? "★ \(account.badgeText)" : account.badgeText
    }

    private var colors: (fg: Color, bg: Color) {
        if isBest {
            return (Color(red: 0.32, green: 0.90, blue: 0.60), Color(red: 0.23, green: 0.82, blue: 0.52).opacity(0.18))
        }
        switch account.state {
        case .ok:
            return okColors(score: account.score ?? 0)
        case .throttled where account.isReserved:
            return (Color(red: 1.0, green: 0.72, blue: 0.30), Color(red: 1.0, green: 0.66, blue: 0.22).opacity(0.15))
        case .throttled, .failed:
            return Self.alarm
        case .unknown:
            return Self.quiet
        }
    }

    private func okColors(score: Double) -> (fg: Color, bg: Color) {
        if account.blocked { return Self.quiet }
        if score >= 1 {
            return (Color(red: 0.55, green: 0.78, blue: 1.0), Color(red: 0.28, green: 0.62, blue: 1.0).opacity(0.15))
        }
        if score <= -1 {
            return (Color(red: 1.0, green: 0.60, blue: 0.48), Color(red: 1.0, green: 0.38, blue: 0.35).opacity(0.15))
        }
        return Self.quiet
    }

    var body: some View {
        Text(text)
            .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
            .foregroundStyle(colors.fg)
            .padding(.horizontal, 6)
            .frame(height: 17)
            .background(Capsule().fill(colors.bg))
            .fixedSize()
    }
}

private struct AccountRowButtonStyle: ButtonStyle {
    let isBest: Bool
    let isFocused: Bool
    let hovering: Bool

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background {
                ZStack {
                    RoundedRectangle(cornerRadius: 6).fill(Color.accentColor.opacity(isBest ? 0.22 : 0))
                    RoundedRectangle(cornerRadius: 6).fill(.quaternary).opacity(hovering ? 1 : 0)
                    RoundedRectangle(cornerRadius: 6).fill(.tertiary).opacity(configuration.isPressed ? 1 : 0)
                }
            }
            .overlay {
                RoundedRectangle(cornerRadius: 6)
                    .strokeBorder(Color.accentColor, lineWidth: 1.8)
                    .opacity(isFocused ? 1 : 0)
            }
    }
}
