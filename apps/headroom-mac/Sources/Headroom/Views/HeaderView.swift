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
                Text(model.subtitleLine)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            Spacer(minLength: 8)
            RefreshButton(model: model)
        }
    }

    private var statusGlyph: some View {
        let bestUsed = model.snapshot.bestSeat?.reading.primaryUsedPercent
        let hasBest = model.snapshot.bestSeat != nil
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

    var body: some View {
        HStack(spacing: 6) {
            if let best = model.snapshot.bestSeat {
                Chip(
                    symbol: "sparkles",
                    text: "Best: \(best.reading.name) (\(best.score.badgeText))",
                    tint: Color(red: 0.23, green: 0.82, blue: 0.52),
                    background: Color(red: 0.23, green: 0.82, blue: 0.52).opacity(0.15)
                )
            }
            if !model.snapshot.seats.isEmpty {
                Chip(
                    symbol: "checkmark.circle.fill",
                    text: "\(model.snapshot.readyCount)/\(model.snapshot.seats.count) ready",
                    tint: Color(red: 0.28, green: 0.62, blue: 1.0)
                )
                Chip(
                    symbol: "arrow.triangle.2.circlepath",
                    text: UsageFormatting.age(model.snapshot.newestAgeSeconds)
                )
            } else {
                Text("Waiting for local usage caches")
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
    let symbol: String
    let text: String
    var tint: Color = .secondary
    var background: Color = Color.primary.opacity(0.08)

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: symbol)
                .font(.system(size: 9, weight: .semibold))
                .foregroundStyle(tint)
            Text(text)
                .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                .foregroundStyle(.secondary)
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
        .disabled(model.isRefreshing)
        .keyboardShortcut("r")
        .help("Refresh usage (⌘R)")
        .accessibilityLabel("Refresh usage")
    }
}
