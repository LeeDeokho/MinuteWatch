import AppKit

// Draw the same pulse and dial as the in-app header at each AppKit icon scale.
let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let n = size * scale
        let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: n, pixelsHigh: n,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: image)
        let context = NSGraphicsContext.current!.cgContext
        context.scaleBy(x: CGFloat(n)/128, y: CGFloat(n)/128)
        let tile = NSBezierPath(roundedRect: NSRect(x: 11, y: 11, width: 106, height: 106),
                                xRadius: 24, yRadius: 24)
        NSGradient(starting: NSColor(srgbRed: 0.05, green: 0.16, blue: 0.22, alpha: 1),
                   ending: NSColor(srgbRed: 0.06, green: 0.36, blue: 0.36, alpha: 1))!.draw(in: tile, angle: 65)
        let circle = NSBezierPath(ovalIn: NSRect(x: 27, y: 27, width: 74, height: 74))
        circle.lineWidth = 6
        NSColor.white.withAlphaComponent(0.93).setStroke()
        circle.stroke()
        let pulse = NSBezierPath()
        pulse.move(to: NSPoint(x: 37, y: 58))
        for (x,y) in [(50,58),(59,82),(70,46),(79,68),(91,68)] {
            pulse.line(to: NSPoint(x: x, y: y))
        }
        pulse.lineCapStyle = .round
        pulse.lineJoinStyle = .round
        pulse.lineWidth = 7
        NSColor(srgbRed: 0.43, green: 0.97, blue: 0.78, alpha: 1).setStroke()
        pulse.stroke()
        NSGraphicsContext.restoreGraphicsState()
        let file = "icon_\(size)x\(size)\(scale == 2 ? "@2x" : "").png"
        try image.representation(using: .png, properties: [:])!.write(to: folder.appendingPathComponent(file))
    }
}
