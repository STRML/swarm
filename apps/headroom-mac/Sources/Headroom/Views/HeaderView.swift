import HeadroomCore
import SwiftUI

struct HeaderView: View {
    let model: HeadroomModel

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            titleRow
            StatsRow(model: model)
        }
        .padding(.horizontal, 14)
    }

    private var titleRow: some View {
        HStack(spacing: 10) {
            statusGlyph
            VStack(alignment: .leading, spacing: 2) {
                Text("Headroom")
                    .font(.system(size: 14, weight: .semibold))
                    .lineLimit(1)
                statusLine
            }
            Spacer(minLength: 8)
            RefreshButton(model: model)
        }
    }

    /// The recommendation, or the error / stale banner when the data on screen cannot be trusted as fresh.
    @ViewBuilder
    private var statusLine: some View {
        if let banner = model.bannerText {
            HStack(spacing: 4) {
                Image(systemName: model.lastError == nil ? "clock.arrow.circlepath" : "exclamationmark.triangle.fill")
                    .font(.system(size: 10, weight: .semibold))
                Text(banner)
                    .font(.system(size: 11, weight: .medium))
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            .foregroundStyle(Chip.staleTint)
            .help(banner)
            .accessibilityElement(children: .combine)
        } else {
            Text(model.subtitleLine)
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.tail)
        }
    }

    private var statusGlyph: some View {
        let bestUsed = model.snapshot.bestAccount?.primaryUsedPercent
        let hasBest = model.snapshot.bestAccount != nil
        return ZStack {
            Circle().fill(hasBest ? Color.accentColor : Color.primary.opacity(0.12))
            RingGaugeView(
                usedPercent: bestUsed ?? 0,
                diameter: 15,
                lineWidth: 2.3,
                tintOverride: hasBest ? .white : .secondary,
                displayMode: bestUsed == nil ? .used : model.preferences.displayMode
            )
        }
        .frame(width: 32, height: 32)
    }
}

private struct StatsRow: View {
    let model: HeadroomModel

    private static let bestTint = Color(red: 0.23, green: 0.82, blue: 0.52)

    /// Re-read on a timer so the age keeps counting while a snapshot sits on screen.
    var body: some View {
        TimelineView(.periodic(from: .now, by: Metrics.clockTickSeconds)) { _ in
            chips(age: model.snapshot.newestAgeSeconds(at: model.now))
        }
    }

    private func chips(age: TimeInterval?) -> some View {
        HStack(spacing: 6) {
            if let best = model.snapshot.bestAccount {
                Chip(
                    symbol: "sparkles",
                    text: "Best: \(best.name) (\(best.badgeText))",
                    tint: model.isStale ? .secondary : Self.bestTint,
                    background: model.isStale ? Chip.neutralBackground : Self.bestTint.opacity(0.15)
                )
            }
            if !model.snapshot.accounts.isEmpty {
                Chip(
                    symbol: "checkmark.circle.fill",
                    text: "\(model.snapshot.readyCount)/\(model.snapshot.accounts.count) ready",
                    tint: Color(red: 0.28, green: 0.62, blue: 1.0)
                )
                if model.isStale {
                    Chip(
                        symbol: "exclamationmark.triangle.fill",
                        text: "Stale",
                        tint: Chip.staleTint,
                        textStyle: Chip.staleTint,
                        background: Chip.staleTint.opacity(0.15)
                    )
                }
                Chip(
                    symbol: "arrow.triangle.2.circlepath",
                    text: UsageFormatting.age(age)
                )
            } else if model.lastError == nil {
                Text(model.isRefreshing ? "Waiting for thebees headroom" : "Run thebees init to add accounts")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
            }
            Spacer(minLength: 0)
        }
        .frame(height: 20)
        .lineLimit(1)
    }
}

private struct Chip: View {
    static let staleTint = Color(red: 1.0, green: 0.66, blue: 0.22)
    static let neutralBackground = Color.primary.opacity(0.08)

    let symbol: String
    let text: String
    var tint: Color = .secondary
    var textStyle: Color = .secondary
    var background: Color = Chip.neutralBackground

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: symbol)
                .font(.system(size: 9, weight: .semibold))
                .foregroundStyle(tint)
            Text(text)
                .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                .foregroundStyle(textStyle)
        }
        .padding(.horizontal, 7)
        .frame(height: 20)
        .background(Capsule().fill(background))
        .fixedSize()
    }
}

private struct RefreshButton: View {
    let model: HeadroomModel

    var body: some View {
        Button {
            model.refresh(forceLive: true)
        } label: {
            ZStack {
                if model.isRefreshing {
                    ProgressView()
                        .controlSize(.small)
                } else {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 12.5, weight: .medium))
                }
            }
            .frame(width: 24, height: 24)
        }
        .buttonStyle(.borderless)
        .focusEffectDisabled()
        .disabled(model.isForcedRefreshing)
        .keyboardShortcut("r")
        .help("Refresh usage (⌘R)")
        .accessibilityLabel("Refresh usage")
    }
}
