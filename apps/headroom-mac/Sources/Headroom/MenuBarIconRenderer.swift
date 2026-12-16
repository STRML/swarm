import AppKit
import HeadroomCore

enum MenuBarIconRenderer {
    static func usageNSColor(used: Double, reserved: Bool = false) -> NSColor {
        if reserved { return NSColor(srgbRed: 0.58, green: 0.58, blue: 0.64, alpha: 0.9) }
        if used >= 90 { return NSColor(srgbRed: 1.00, green: 0.35, blue: 0.37, alpha: 1.0) }
        if used >= 75 { return NSColor(srgbRed: 1.00, green: 0.66, blue: 0.22, alpha: 1.0) }
        if used >= 45 { return NSColor(srgbRed: 0.28, green: 0.62, blue: 1.00, alpha: 1.0) }
        return NSColor(srgbRed: 0.23, green: 0.82, blue: 0.52, alpha: 1.0)
    }

    static func render(snapshot: HeadroomSnapshot, preferences: HeadroomPreferences) -> NSImage {
        let semantic = preferences.useSemanticColors
        let displayMode = preferences.displayMode
        switch preferences.iconMode {
        case .vendorRings:
            return renderVendorRings(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        case .microGrid2x2:
            return renderMicroGrid(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        case .singleConcentric:
            return renderSingleConcentric(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        case .ringPlusPercent:
            return renderRingPlusPercent(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        case .dualRingsPlusPercent:
            return renderDualRingsPlusPercent(
                snapshot: snapshot,
                semantic: semantic,
                displayMode: displayMode,
                preferredIDs: preferences.dualSeatIDs,
                titles: preferences.dualSeatTitles
            )
        case .dualBarsPlusPercent:
            return renderDualBarsPlusPercent(
                snapshot: snapshot,
                semantic: semantic,
                displayMode: displayMode,
                preferredIDs: preferences.dualSeatIDs,
                titles: preferences.dualSeatTitles
            )
        }
    }

    private static func renderVendorRings(snapshot: HeadroomSnapshot, semantic: Bool, displayMode: UsageDisplayMode) -> NSImage {
        let summaries = snapshot.vendorSummaries
        let count = max(1, summaries.count)
        let d: CGFloat = 11.5
        let gap: CGFloat = 3.5
        let pad: CGFloat = 2.0
        let width = pad * 2 + CGFloat(count) * d + CGFloat(max(0, count - 1)) * gap
        let size = NSSize(width: width, height: 18)

        let image = NSImage(size: size, flipped: false) { rect in
            if summaries.isEmpty {
                drawRing(
                    center: NSPoint(x: rect.midX, y: rect.midY),
                    diameter: d,
                    lineWidth: 2.1,
                    fraction: nil,
                    color: semantic ? NSColor.secondaryLabelColor : .black,
                    trackAlpha: 0.28
                )
                return true
            }
            for (i, item) in summaries.enumerated() {
                let cx = pad + d / 2 + CGFloat(i) * (d + gap)
                let used = item.account.primaryUsedPercent
                let color: NSColor = semantic
                    ? (used.map { usageNSColor(used: $0, reserved: item.account.isReserved) } ?? .secondaryLabelColor)
                    : .black
                let fraction = used.map { displayMode.displayPercent(fromUsed: $0) / 100.0 }
                drawRing(
                    center: NSPoint(x: cx, y: rect.midY),
                    diameter: d,
                    lineWidth: 2.2,
                    fraction: fraction,
                    color: color,
                    trackAlpha: semantic ? 0.24 : 0.28
                )
            }
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func renderMicroGrid(snapshot: HeadroomSnapshot, semantic: Bool, displayMode: UsageDisplayMode) -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let top = Array(snapshot.accounts.prefix(4))
        let d: CGFloat = 6.8
        let offsets: [(CGFloat, CGFloat)] = [(-4.2, 4.2), (4.2, 4.2), (-4.2, -4.2), (4.2, -4.2)]

        let image = NSImage(size: size, flipped: false) { rect in
            for (idx, off) in offsets.enumerated() {
                let center = NSPoint(x: rect.midX + off.0, y: rect.midY + off.1)
                if idx < top.count {
                    let account = top[idx]
                    let used = account.primaryUsedPercent
                    let color: NSColor = semantic
                        ? (used.map { usageNSColor(used: $0, reserved: account.isReserved) } ?? .secondaryLabelColor)
                        : .black
                    let fraction = used.map { displayMode.displayPercent(fromUsed: $0) / 100.0 }
                    drawRing(
                        center: center,
                        diameter: d,
                        lineWidth: 1.7,
                        fraction: fraction,
                        color: color,
                        trackAlpha: semantic ? 0.25 : 0.28
                    )
                } else {
                    drawRing(
                        center: center,
                        diameter: d,
                        lineWidth: 1.4,
                        fraction: nil,
                        color: semantic ? NSColor.secondaryLabelColor : .black,
                        trackAlpha: 0.16
                    )
                }
            }
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func renderSingleConcentric(snapshot: HeadroomSnapshot, semantic: Bool, displayMode: UsageDisplayMode) -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let account = snapshot.bestAccount ?? snapshot.accounts.first
        let w7 = account?.window7d?.used
        let w5 = account?.window5h
        let isRes = account?.isReserved ?? false

        let image = NSImage(size: size, flipped: false) { rect in
            let center = NSPoint(x: rect.midX, y: rect.midY)
            let outerColor: NSColor = semantic
                ? (w7.map { usageNSColor(used: $0, reserved: isRes) } ?? .secondaryLabelColor)
                : .black
            let outerFraction = w7.map { displayMode.displayPercent(fromUsed: $0) / 100.0 }
            drawRing(
                center: center,
                diameter: 15.0,
                lineWidth: 2.2,
                fraction: outerFraction,
                color: outerColor,
                trackAlpha: 0.25
            )
            if let w5, w5.isActiveShortWindow {
                let innerColor: NSColor = semantic ? usageNSColor(used: w5.used) : .black
                drawRing(
                    center: center,
                    diameter: 8.6,
                    lineWidth: 1.8,
                    fraction: displayMode.displayPercent(fromUsed: w5.used) / 100.0,
                    color: innerColor,
                    trackAlpha: 0.22
                )
            }
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func renderRingPlusPercent(snapshot: HeadroomSnapshot, semantic: Bool, displayMode: UsageDisplayMode) -> NSImage {
        let account = snapshot.bestAccount ?? snapshot.accounts.first
        let used = account?.primaryUsedPercent
        let shown = used.map { displayMode.displayPercent(fromUsed: $0) }
        let isRes = account?.isReserved ?? false
        let label = shown.map { "\(Int($0.rounded()))%" } ?? "—"
        let font = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .semibold)
        let textColor: NSColor = semantic ? .labelColor : .black
        let attr = NSAttributedString(string: label, attributes: [.font: font, .foregroundColor: textColor])
        let textSize = attr.size()
        let ringD: CGFloat = 12.5
        let width = 2 + ringD + 4 + ceil(textSize.width) + 2
        let size = NSSize(width: width, height: 18)

        let image = NSImage(size: size, flipped: false) { rect in
            let ringColor: NSColor = semantic
                ? (used.map { usageNSColor(used: $0, reserved: isRes) } ?? .secondaryLabelColor)
                : .black
            drawRing(
                center: NSPoint(x: 2 + ringD / 2, y: rect.midY),
                diameter: ringD,
                lineWidth: 2.0,
                fraction: shown.map { $0 / 100.0 },
                color: ringColor,
                trackAlpha: 0.26
            )
            attr.draw(at: NSPoint(x: 2 + ringD + 4, y: rect.midY - textSize.height / 2))
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func renderDualRingsPlusPercent(
        snapshot: HeadroomSnapshot,
        semantic: Bool,
        displayMode: UsageDisplayMode,
        preferredIDs: [String],
        titles: [String]
    ) -> NSImage {
        let slots = snapshot.resolvedDualSlots(preferredIDs: preferredIDs)
        guard !slots.isEmpty else {
            return renderRingPlusPercent(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        }

        let valueFont = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .semibold)
        let titleFont = NSFont.systemFont(ofSize: 7.6, weight: .medium)
        let textColor: NSColor = semantic ? .labelColor : .black

        let resolvedTitles: [String] = slots.map { entry in
            guard !entry.isFallbackForMissingPin, entry.slot < titles.count else { return "" }
            return HeadroomPreferences.clampDualTitle(titles[entry.slot])
        }
        let hasTitles = resolvedTitles.contains { !$0.isEmpty }

        // Match DiskGlance/Stats stacked proportions when titles are enabled:
        // 7.6pt medium caption over 11.5pt semibold value inside a 22pt bar height.
        let height: CGFloat = hasTitles ? 22.0 : 18.0
        let ringD: CGFloat = hasTitles ? 10.0 : 12.0
        let ringLineWidth: CGFloat = hasTitles ? 1.8 : 2.0
        let ringToText: CGFloat = hasTitles ? 2.5 : 3.0
        let pairGap: CGFloat = hasTitles ? 8.0 : 7.0
        let pad: CGFloat = 2.0

        struct Item {
            let used: Double?
            let shown: Double?
            let isReserved: Bool
            let valueAttr: NSAttributedString
            let valueSize: NSSize
            let titleAttr: NSAttributedString?
            let width: CGFloat
        }

        let items: [Item] = slots.enumerated().map { idx, entry in
            let account = entry.account
            let used = account.primaryUsedPercent
            let shown = used.map { displayMode.displayPercent(fromUsed: $0) }
            let label = shown.map { "\(Int($0.rounded()))%" } ?? "—"
            let valueAttr = NSAttributedString(string: label, attributes: [.font: valueFont, .foregroundColor: textColor])
            let valueSize = valueAttr.size()

            let titleText = resolvedTitles[idx]
            let titleAttr: NSAttributedString? = titleText.isEmpty
                ? nil
                : NSAttributedString(string: titleText, attributes: [.font: titleFont, .foregroundColor: textColor])
            let titleSize = titleAttr?.size() ?? .zero

            let bottomWidth = ringD + ringToText + ceil(valueSize.width)
            let slotWidth = max(bottomWidth, ceil(titleSize.width))
            return Item(
                used: used,
                shown: shown,
                isReserved: account.isReserved,
                valueAttr: valueAttr,
                valueSize: valueSize,
                titleAttr: titleAttr,
                width: slotWidth
            )
        }

        let pairsWidth = items.reduce(CGFloat(0)) { $0 + $1.width }
        let width = pad * 2 + pairsWidth + pairGap * CGFloat(max(0, items.count - 1))
        let size = NSSize(width: width, height: height)

        let image = NSImage(size: size, flipped: false) { rect in
            var x = pad
            for (idx, item) in items.enumerated() {
                let ringColor: NSColor = semantic
                    ? (item.used.map { usageNSColor(used: $0, reserved: item.isReserved) } ?? .secondaryLabelColor)
                    : .black
                let fraction = item.shown.map { $0 / 100.0 }
                if hasTitles {
                    // Bottom row aligns to DiskGlance VStack(spacing: -3).offset(y: 0.5).frame(height: 22)
                    let valueY: CGFloat = 0.5
                    let titleY: CGFloat = 11.5
                    let ringCenterY: CGFloat = valueY + (-valueFont.descender) + valueFont.capHeight / 2.0

                    if let titleAttr = item.titleAttr {
                        titleAttr.draw(at: NSPoint(x: x, y: titleY))
                    }
                    drawRing(
                        center: NSPoint(x: x + ringD / 2, y: ringCenterY),
                        diameter: ringD,
                        lineWidth: ringLineWidth,
                        fraction: fraction,
                        color: ringColor,
                        trackAlpha: 0.26
                    )
                    item.valueAttr.draw(at: NSPoint(x: x + ringD + ringToText, y: valueY))
                } else {
                    drawRing(
                        center: NSPoint(x: x + ringD / 2, y: rect.midY),
                        diameter: ringD,
                        lineWidth: ringLineWidth,
                        fraction: fraction,
                        color: ringColor,
                        trackAlpha: 0.26
                    )
                    item.valueAttr.draw(at: NSPoint(x: x + ringD + ringToText, y: rect.midY - item.valueSize.height / 2))
                }
                x += item.width
                if idx + 1 < items.count {
                    x += pairGap
                }
            }
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func renderDualBarsPlusPercent(
        snapshot: HeadroomSnapshot,
        semantic: Bool,
        displayMode: UsageDisplayMode,
        preferredIDs: [String],
        titles: [String]
    ) -> NSImage {
        let slots = snapshot.resolvedDualSlots(preferredIDs: preferredIDs)
        guard !slots.isEmpty else {
            return renderRingPlusPercent(snapshot: snapshot, semantic: semantic, displayMode: displayMode)
        }

        let resolvedTitles: [String] = slots.map { entry in
            guard !entry.isFallbackForMissingPin, entry.slot < titles.count else { return "" }
            return HeadroomPreferences.clampDualTitle(titles[entry.slot])
        }
        let hasTitles = resolvedTitles.contains { !$0.isEmpty }

        let valueFont = NSFont.monospacedDigitSystemFont(ofSize: hasTitles ? 11.0 : 11.5, weight: .semibold)
        let titleFont = NSFont.systemFont(ofSize: 7.6, weight: .medium)
        let textColor: NSColor = semantic ? .labelColor : .black

        let height: CGFloat = hasTitles ? 22.0 : 20.0
        let barHeight: CGFloat = 2.0
        let pairGap: CGFloat = 8.0
        let pad: CGFloat = 2.0

        struct Item {
            let used: Double?
            let shown: Double?
            let isReserved: Bool
            let valueAttr: NSAttributedString
            let titleAttr: NSAttributedString?
            let width: CGFloat
        }

        let items: [Item] = slots.enumerated().map { idx, entry in
            let account = entry.account
            let used = account.primaryUsedPercent
            let shown = used.map { displayMode.displayPercent(fromUsed: $0) }
            let label = shown.map { "\(Int($0.rounded()))%" } ?? "—"
            let valueAttr = NSAttributedString(string: label, attributes: [.font: valueFont, .foregroundColor: textColor])
            let valueSize = valueAttr.size()

            let titleText = resolvedTitles[idx]
            let titleAttr: NSAttributedString? = titleText.isEmpty
                ? nil
                : NSAttributedString(string: titleText, attributes: [.font: titleFont, .foregroundColor: textColor])
            let titleSize = titleAttr?.size() ?? .zero

            let slotWidth = max(ceil(valueSize.width), ceil(titleSize.width))
            return Item(
                used: used,
                shown: shown,
                isReserved: account.isReserved,
                valueAttr: valueAttr,
                titleAttr: titleAttr,
                width: slotWidth
            )
        }

        let pairsWidth = items.reduce(CGFloat(0)) { $0 + $1.width }
        let width = pad * 2 + pairsWidth + pairGap * CGFloat(max(0, items.count - 1))
        let size = NSSize(width: width, height: height)

        let image = NSImage(size: size, flipped: false) { _ in
            var x = pad
            for (idx, item) in items.enumerated() {
                let barColor: NSColor = semantic
                    ? (item.used.map { usageNSColor(used: $0, reserved: item.isReserved) } ?? .secondaryLabelColor)
                    : .black
                let fraction = item.shown.map { $0 / 100.0 } ?? 0
                if hasTitles {
                    let barY: CGFloat = 0.0
                    let valueBaseline: CGFloat = 3.6
                    let valueY: CGFloat = valueBaseline + valueFont.descender
                    let titleBaseline: CGFloat = 14.2
                    let titleY: CGFloat = titleBaseline + titleFont.descender

                    if let titleAttr = item.titleAttr {
                        titleAttr.draw(at: NSPoint(x: x, y: titleY))
                    }
                    item.valueAttr.draw(at: NSPoint(x: x, y: valueY))
                    drawBar(
                        rect: NSRect(x: x, y: barY, width: item.width, height: barHeight),
                        fraction: fraction,
                        color: barColor,
                        trackAlpha: 0.26
                    )
                } else {
                    let barY: CGFloat = 2.0
                    let valueBaseline: CGFloat = 6.5
                    let valueY: CGFloat = valueBaseline + valueFont.descender

                    item.valueAttr.draw(at: NSPoint(x: x, y: valueY))
                    drawBar(
                        rect: NSRect(x: x, y: barY, width: item.width, height: barHeight),
                        fraction: fraction,
                        color: barColor,
                        trackAlpha: 0.26
                    )
                }
                x += item.width
                if idx + 1 < items.count {
                    x += pairGap
                }
            }
            return true
        }
        image.isTemplate = !semantic
        return image
    }

    private static func drawBar(
        rect: NSRect,
        fraction: Double,
        color: NSColor,
        trackAlpha: CGFloat
    ) {
        let radius = rect.height / 2
        let f = min(max(fraction, 0), 1)

        color.withAlphaComponent(trackAlpha).setFill()
        NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()

        if f > 0.005 {
            let fillWidth = max(rect.height, rect.width * CGFloat(f))
            let fillRect = NSRect(x: rect.minX, y: rect.minY, width: min(rect.width, fillWidth), height: rect.height)
            color.setFill()
            NSBezierPath(roundedRect: fillRect, xRadius: radius, yRadius: radius).fill()
        }
    }

    private static func drawRing(
        center: NSPoint,
        diameter: CGFloat,
        lineWidth: CGFloat,
        fraction: Double?,
        color: NSColor,
        trackAlpha: CGFloat
    ) {
        let radius = diameter / 2 - lineWidth / 2

        let track = NSBezierPath()
        track.appendArc(withCenter: center, radius: radius, startAngle: 0, endAngle: 360, clockwise: false)
        track.lineWidth = lineWidth
        if fraction == nil {
            // Dashed ring visually distinguishes missing data from a valid 0% (empty) quota ring,
            // including in monochrome template mode.
            let dash = max(1.6, lineWidth * 1.1)
            let pattern: [CGFloat] = [dash, dash]
            track.setLineDash(pattern, count: pattern.count, phase: 0)
            color.withAlphaComponent(max(trackAlpha, 0.45)).setStroke()
            track.stroke()
            return
        }
        color.withAlphaComponent(trackAlpha).setStroke()
        track.stroke()

        let f = min(max(fraction ?? 0, 0), 1)
        if f > 0.005 {
            let sweep = max(f * 360.0, 18.0)
            let arc = NSBezierPath()
            arc.appendArc(
                withCenter: center,
                radius: radius,
                startAngle: 90,
                endAngle: 90 - CGFloat(min(360.0, sweep)),
                clockwise: true
            )
            arc.lineWidth = lineWidth
            arc.lineCapStyle = .round
            color.setStroke()
            arc.stroke()
        }
    }
}
