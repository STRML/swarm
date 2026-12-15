// Renders Resources/AppIcon.icns and docs/icon.png. Run: swift scripts/make-icon.swift
import AppKit

let sizes = [16, 32, 64, 128, 256, 512, 1024]
let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()

func ring(center: NSPoint, radius: CGFloat, lineWidth: CGFloat, fraction: CGFloat, color: NSColor) {
    let track = NSBezierPath()
    track.appendArc(withCenter: center, radius: radius, startAngle: 0, endAngle: 360, clockwise: false)
    track.lineWidth = lineWidth
    color.withAlphaComponent(0.20).setStroke()
    track.stroke()

    let arc = NSBezierPath()
    arc.appendArc(withCenter: center, radius: radius, startAngle: 90, endAngle: 90 - fraction * 360, clockwise: true)
    arc.lineWidth = lineWidth
    arc.lineCapStyle = .round
    color.setStroke()
    arc.stroke()
}

func render(_ px: Int) -> Data {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: px,
        pixelsHigh: px,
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

    let s = CGFloat(px)
    let inset = s * 0.1
    let tile = NSRect(x: inset, y: inset, width: s - 2 * inset, height: s - 2 * inset)
    let path = NSBezierPath(roundedRect: tile, xRadius: tile.width * 0.225, yRadius: tile.width * 0.225)
    NSGradient(colors: [
        NSColor(srgbRed: 0.10, green: 0.12, blue: 0.18, alpha: 1),
        NSColor(srgbRed: 0.16, green: 0.18, blue: 0.26, alpha: 1),
    ])!.draw(in: path, angle: -60)

    NSColor.white.withAlphaComponent(0.14).setStroke()
    path.lineWidth = max(1, s * 0.012)
    path.stroke()

    let center = NSPoint(x: tile.midX, y: tile.midY)
    let stroke = tile.width * 0.088
    ring(center: center, radius: tile.width * 0.34, lineWidth: stroke, fraction: 0.80,
         color: NSColor(srgbRed: 1.00, green: 0.66, blue: 0.22, alpha: 1))
    ring(center: center, radius: tile.width * 0.22, lineWidth: stroke, fraction: 0.52,
         color: NSColor(srgbRed: 0.28, green: 0.62, blue: 1.00, alpha: 1))
    ring(center: center, radius: tile.width * 0.10, lineWidth: stroke, fraction: 0.24,
         color: NSColor(srgbRed: 0.23, green: 0.82, blue: 0.52, alpha: 1))

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

/// Builds the `.icns` from a per-run iconset, so concurrent runs never share inputs, and returns iconutil's status.
func writeIcons() throws -> Int32 {
    let iconset = FileManager.default.temporaryDirectory
        .appendingPathComponent("HeadroomAppIcon-\(UUID().uuidString).iconset")
    try FileManager.default.createDirectory(at: iconset, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: iconset) }

    for size in sizes where size <= 512 {
        try render(size).write(to: iconset.appendingPathComponent("icon_\(size)x\(size).png"))
        try render(size * 2).write(to: iconset.appendingPathComponent("icon_\(size)x\(size)@2x.png"))
    }
    try render(1024).write(to: root.appendingPathComponent("docs/icon.png"))

    let task = Process()
    task.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
    task.arguments = ["-c", "icns", iconset.path, "-o", root.appendingPathComponent("Resources/AppIcon.icns").path]
    try task.run()
    task.waitUntilExit()
    return task.terminationStatus
}

let status = try writeIcons()
guard status == 0 else {
    FileHandle.standardError.write(Data("make-icon: iconutil exited with status \(status)\n".utf8))
    exit(status)
}
print("wrote Resources/AppIcon.icns and docs/icon.png")
