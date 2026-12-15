// Composites a captured Headroom panel PNG onto a macOS wallpaper and menu bar.
// Usage: swift scripts/make-screenshot.swift <panel.png> <out.png>
import AppKit

let args = Array(CommandLine.arguments.dropFirst())
guard args.count == 2 else { fatalError("usage: make-screenshot.swift <panel.png> <out.png>") }
guard let panelImage = NSImage(contentsOfFile: args[0]),
      let panelRep = panelImage.representations.first else {
    fatalError("could not load \(args[0])")
}

let scale: CGFloat = 2
let panelSize = NSSize(width: panelRep.pixelsWide, height: panelRep.pixelsHigh)
let barHeight = 24 * scale
let rightPad: CGFloat = 26 * scale
let leftPad: CGFloat = 140 * scale
let panelTopInset = barHeight + 10 * scale
let canvas = NSSize(width: max(panelSize.width + leftPad + rightPad, 640 * scale), height: panelTopInset + panelSize.height + 44 * scale)
let bounds = NSRect(origin: .zero, size: canvas)

func rgba(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1) -> NSColor {
    NSColor(srgbRed: r, green: g, blue: b, alpha: a)
}

func drawWallpaper() {
    NSGradient(colors: [rgba(0.06, 0.09, 0.30), rgba(0.30, 0.14, 0.52), rgba(0.86, 0.38, 0.42)])!
        .draw(in: bounds, angle: -35)
    let glow = NSGradient(colors: [rgba(0.40, 0.75, 1.0, 0.45), rgba(0.40, 0.75, 1.0, 0)])!
    glow.draw(fromCenter: NSPoint(x: canvas.width * 0.18, y: canvas.height * 0.25), radius: 0,
              toCenter: NSPoint(x: canvas.width * 0.18, y: canvas.height * 0.25), radius: canvas.width * 0.45, options: [])
}

func drawRing(cx: CGFloat, cy: CGFloat, d: CGFloat, lw: CGFloat, frac: Double, color: NSColor) {
    let r = (d * scale) / 2 - (lw * scale) / 2
    let track = NSBezierPath()
    track.appendArc(withCenter: NSPoint(x: cx, y: cy), radius: r, startAngle: 0, endAngle: 360, clockwise: false)
    track.lineWidth = lw * scale
    color.withAlphaComponent(0.26).setStroke()
    track.stroke()

    let arc = NSBezierPath()
    arc.appendArc(withCenter: NSPoint(x: cx, y: cy), radius: r,
                  startAngle: 90, endAngle: 90 - CGFloat(max(frac * 360, 20)), clockwise: true)
    arc.lineWidth = lw * scale
    arc.lineCapStyle = .round
    color.setStroke()
    arc.stroke()
}

func symbol(_ name: String, size: CGFloat, weight: NSFont.Weight = .regular) -> NSImage {
    let cfg = NSImage.SymbolConfiguration(pointSize: size * scale, weight: weight)
    let base = NSImage(systemSymbolName: name, accessibilityDescription: nil)!.withSymbolConfiguration(cfg)!
    return NSImage(size: base.size, flipped: false) { rect in
        base.draw(in: rect)
        NSColor.white.set()
        rect.fill(using: .sourceAtop)
        return true
    }
}

@discardableResult
func drawText(_ text: String, x: CGFloat, midY: CGFloat, bold: Bool = false, alignRight: Bool = false) -> CGFloat {
    let font = NSFont.systemFont(ofSize: 13 * scale, weight: bold ? .bold : .medium)
    let attr = NSAttributedString(string: text, attributes: [.font: font, .foregroundColor: NSColor.white])
    let sz = attr.size()
    let ox = alignRight ? x - sz.width : x
    attr.draw(at: NSPoint(x: ox, y: midY - sz.height / 2))
    return sz.width
}

func drawMenuBar() {
    rgba(0, 0, 0, 0.24).setFill()
    NSRect(x: 0, y: canvas.height - barHeight, width: canvas.width, height: barHeight).fill()

    let midY = canvas.height - barHeight / 2
    var x: CGFloat = 18 * scale
    let apple = symbol("apple.logo", size: 13.5, weight: .semibold)
    apple.draw(in: NSRect(x: x - apple.size.width / 2, y: midY - apple.size.height / 2, width: apple.size.width, height: apple.size.height))
    x += 22 * scale
    x += drawText("Finder", x: x, midY: midY, bold: true) + 18 * scale
    for item in ["File", "Edit", "View"] {
        x += drawText(item, x: x, midY: midY) + 18 * scale
    }

    var right = canvas.width - 14 * scale
    right -= drawText("Fri Dec 4  2:05 PM", x: right, midY: midY, alignRight: true) + 16 * scale
    for (name, sz) in [("switch.2", 13.0), ("battery.100percent", 13.0), ("wifi", 13.5)] {
        let s = symbol(name, size: sz, weight: name == "battery.100percent" ? .regular : .semibold)
        s.draw(in: NSRect(x: right - s.size.width, y: midY - s.size.height / 2, width: s.size.width, height: s.size.height))
        right -= s.size.width + 16 * scale
    }

    let pillW: CGFloat = 52 * scale
    let pillX = right - pillW
    rgba(1, 1, 1, 0.25).setFill()
    NSBezierPath(roundedRect: NSRect(x: pillX, y: canvas.height - barHeight + 2 * scale, width: pillW, height: barHeight - 4 * scale),
                 xRadius: 5 * scale, yRadius: 5 * scale).fill()

    let center = pillX + pillW / 2
    let step: CGFloat = 14.5 * scale
    drawRing(cx: center - step, cy: midY, d: 11, lw: 2.1, frac: 0.45, color: rgba(0.28, 0.62, 1.0))
    drawRing(cx: center,        cy: midY, d: 11, lw: 2.1, frac: 0.81, color: rgba(1.0, 0.66, 0.22))
    drawRing(cx: center + step, cy: midY, d: 11, lw: 2.1, frac: 0.04, color: rgba(0.23, 0.82, 0.52))
}

let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: Int(canvas.width),
    pixelsHigh: Int(canvas.height),
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
NSBezierPath(roundedRect: bounds, xRadius: 24, yRadius: 24).addClip()
drawWallpaper()
drawMenuBar()

let panelFrame = NSRect(
    x: canvas.width - rightPad - panelSize.width,
    y: canvas.height - panelTopInset - panelSize.height,
    width: panelSize.width,
    height: panelSize.height
)
let outline = NSBezierPath(roundedRect: panelFrame, xRadius: 12 * scale, yRadius: 12 * scale)
NSGraphicsContext.saveGraphicsState()
let shadow = NSShadow()
shadow.shadowColor = rgba(0, 0, 0, 0.55)
shadow.shadowBlurRadius = 22 * scale
shadow.shadowOffset = NSSize(width: 0, height: -8 * scale)
shadow.set()
rgba(0.165, 0.168, 0.180, 0.96).setFill()
outline.fill()
NSGraphicsContext.restoreGraphicsState()

NSGraphicsContext.saveGraphicsState()
outline.addClip()
panelImage.draw(in: panelFrame)
NSGraphicsContext.restoreGraphicsState()
rgba(1, 1, 1, 0.18).setStroke()
outline.lineWidth = scale
outline.stroke()

NSGraphicsContext.restoreGraphicsState()
try rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: args[1]))
print("wrote \(args[1]) (\(Int(canvas.width))x\(Int(canvas.height)))")
