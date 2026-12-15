import HeadroomCore
import SwiftUI

enum UsageTint {
    static func color(used: Double, reserved: Bool = false) -> Color {
        if reserved { return Color(red: 0.62, green: 0.62, blue: 0.68) }
        if used >= 90 { return Color(red: 1.00, green: 0.35, blue: 0.37) }
        if used >= 75 { return Color(red: 1.00, green: 0.66, blue: 0.22) }
        if used >= 45 { return Color(red: 0.28, green: 0.62, blue: 1.00) }
        return Color(red: 0.23, green: 0.82, blue: 0.52)
    }
}

struct RingGaugeView: View {
    let usedPercent: Double
    var diameter: CGFloat = 14
    var lineWidth: CGFloat = 2.2
    var reserved: Bool = false
    var tintOverride: Color? = nil
    var displayMode: UsageDisplayMode = .used

    private var fraction: Double {
        let shown = displayMode.displayPercent(fromUsed: usedPercent)
        let clamped = min(max(shown / 100.0, 0), 1)
        return clamped > 0.004 ? max(clamped, 0.04) : 0
    }

    private var strokeColor: Color {
        tintOverride ?? UsageTint.color(used: usedPercent, reserved: reserved)
    }

    var body: some View {
        ZStack {
            Circle()
                .stroke(Color.primary.opacity(0.14), lineWidth: lineWidth)
            if fraction > 0 {
                Circle()
                    .trim(from: 0, to: fraction)
                    .stroke(strokeColor, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
                    .rotationEffect(.degrees(-90))
            }
        }
        .frame(width: diameter, height: diameter)
    }
}
