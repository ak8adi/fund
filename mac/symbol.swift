// Zeichnet das Fund App-Symbol (#3 Stiller Radar) als PNG: swift mac/symbol.swift <ausgabe.png> <pixel> [vordergrund]
// «vordergrund»: nur Bögen und Kernpunkt auf transparentem Grund, verkleinert für Androids adaptive Symbole
// (sichtbar ist dort nur die Mitte; die Fläche liefert res/values/farben.xml).
import AppKit

let args = CommandLine.arguments
let px = CGFloat(Double(args[2]) ?? 1024)
let ctx = CGContext(data: nil, width: Int(px), height: Int(px), bitsPerComponent: 8, bytesPerRow: 0,
                    space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
let k = px / 1024
ctx.translateBy(x: 0, y: px)
ctx.scaleBy(x: k, y: -k)

let isForeground = args.count > 3 && args[3] == "vordergrund"
if !isForeground {
    ctx.addPath(CGPath(roundedRect: CGRect(x: 100, y: 100, width: 824, height: 824), cornerWidth: 185, cornerHeight: 185, transform: nil))
    ctx.setFillColor(CGColor(srgbRed: 0x14/255, green: 0x14/255, blue: 0x13/255, alpha: 1))
    ctx.fillPath()
    ctx.translateBy(x: 100, y: 100)
    ctx.scaleBy(x: 824.0 / 108.0, y: 824.0 / 108.0)
} else {
    // 54% sicherer Bereich im adaptiven Android-Icon (108dp Grid -> 58dp inneres Motiv)
    ctx.translateBy(x: 235, y: 235)
    ctx.scaleBy(x: 554.0 / 108.0, y: 554.0 / 108.0)
}

func radarArc(radius: CGFloat, alpha: CGFloat, lineWidth: CGFloat) {
    let path = CGMutablePath()
    // Von (-r, 0) bis (0, +r) um Zentrum (31, 77) in y-nach-unten Koordinaten:
    // (31, 77 - r) -> (31 + r, 77), im y-nach-unten System von -pi/2 nach 0
    path.addArc(center: CGPoint(x: 31, y: 77), radius: radius,
                startAngle: -.pi / 2, endAngle: 0, clockwise: false)
    ctx.addPath(path)
    if isForeground {
        ctx.setStrokeColor(CGColor(srgbRed: 1, green: 1, blue: 1, alpha: alpha))
    } else {
        ctx.setStrokeColor(CGColor(srgbRed: 0x8e/255, green: 0x8e/255, blue: 0x93/255, alpha: alpha))
    }
    ctx.setLineCap(.round)
    ctx.setLineWidth(lineWidth)
    ctx.strokePath()
}

// Äusserer Bogen (r=42 -> (31,35)..(73,77)) und innerer Bogen (r=28 -> (31,49)..(59,77))
radarArc(radius: 42, alpha: isForeground ? 0.55 : 0.55, lineWidth: 5.5)
radarArc(radius: 28, alpha: isForeground ? 0.85 : 1.0, lineWidth: 5.5)

// Kernpunkt (cx=36, cy=72, r=9.5)
if isForeground {
    ctx.setFillColor(CGColor(srgbRed: 1, green: 1, blue: 1, alpha: 1))
} else {
    ctx.setFillColor(CGColor(srgbRed: 0xf5/255, green: 0xf5/255, blue: 0xf2/255, alpha: 1))
}
ctx.fillEllipse(in: CGRect(x: 36 - 9.5, y: 72 - 9.5, width: 19, height: 19))

let rep = NSBitmapImageRep(cgImage: ctx.makeImage()!)
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: args[1]))
