import AppKit
import CoreGraphics
import Foundation
import ImageIO
import Metal
import MetalKit
import UniformTypeIdentifiers

// MARK: - Timing & State

let processStartNs = DispatchTime.now().uptimeNanoseconds

enum OracleState: String, CaseIterable {
    case idle
    case listening
    case thinking
    case speaking
    case error

    var primaryColor: SIMD3<Float> {
        switch self {
        case .idle:      return SIMD3<Float>(0.36, 0.72, 0.98) // calm sky-indigo
        case .listening: return SIMD3<Float>(0.16, 0.90, 0.62) // electric emerald
        case .thinking:  return SIMD3<Float>(0.98, 0.72, 0.22) // warm amber-gold
        case .speaking:  return SIMD3<Float>(0.62, 0.48, 1.00) // luminous violet-sky
        case .error:     return SIMD3<Float>(0.96, 0.28, 0.34) // crisp crimson
        }
    }

    var secondaryColor: SIMD3<Float> {
        switch self {
        case .idle:      return SIMD3<Float>(0.18, 0.24, 0.48)
        case .listening: return SIMD3<Float>(0.08, 0.48, 0.56)
        case .thinking:  return SIMD3<Float>(0.74, 0.36, 0.14)
        case .speaking:  return SIMD3<Float>(0.24, 0.74, 0.98)
        case .error:     return SIMD3<Float>(0.52, 0.10, 0.18)
        }
    }

    var speed: Float {
        switch self {
        case .idle:      return 1.1
        case .listening: return 2.8
        case .thinking:  return 3.4
        case .speaking:  return 4.2
        case .error:     return 5.0
        }
    }
}

struct OrbUniforms {
    var time: Float
    var audioLevel: Float
    var speed: Float
    var pad0: Float
    var primaryColor: SIMD3<Float>
    var pad1: Float
    var secondaryColor: SIMD3<Float>
    var pad2: Float
}

// MARK: - Embedded Metal Shader (120 Hz ProMotion Translucent Orb)

let orbShaderSource = """
#include <metal_stdlib>
using namespace metal;

struct VertexOut {
    float4 position [[position]];
    float2 uv;
};

struct OrbUniforms {
    float time;
    float audioLevel;
    float speed;
    float pad0;
    float3 primaryColor;
    float pad1;
    float3 secondaryColor;
    float pad2;
};

vertex VertexOut orb_vertex(uint vid [[vertex_id]]) {
    float2 positions[4] = {
        float2(-1.0, -1.0),
        float2( 1.0, -1.0),
        float2(-1.0,  1.0),
        float2( 1.0,  1.0)
    };
    VertexOut out;
    out.position = float4(positions[vid], 0.0, 1.0);
    out.uv = positions[vid];
    return out;
}

fragment float4 orb_fragment(VertexOut in [[stage_in]], constant OrbUniforms &u [[buffer(0)]]) {
    float2 p = in.uv;
    float r = length(p);
    float angle = atan2(p.y, p.x);

    float t = u.time * u.speed;
    float breath = 0.03 * sin(t * 1.4) + 0.06 * u.audioLevel * sin(t * 4.5 + angle * 3.0);
    float coreRadius = 0.52 + breath;

    // Outer translucent atmospheric glow
    float halo = exp(-4.8 * max(r - coreRadius * 0.85, 0.0)) * (0.52 + 0.30 * u.audioLevel);
    float ringWave = 0.5 + 0.5 * sin(angle * 4.0 - t * 2.2);
    float outerRing = exp(-42.0 * abs(r - (coreRadius + 0.075))) * (0.35 + 0.45 * ringWave);

    // Inner glass/plasma sphere with Fresnel rim lighting
    float sphereMask = smoothstep(coreRadius + 0.02, coreRadius - 0.02, r);
    float z = sqrt(max(0.0, 1.0 - clamp((r / max(coreRadius, 0.001)), 0.0, 1.0) * clamp((r / max(coreRadius, 0.001)), 0.0, 1.0)));
    float fresnel = pow(1.0 - z, 2.4);

    float swirl = 0.5 + 0.5 * sin(p.x * 5.0 + t * 1.3 + cos(p.y * 5.0 - t * 1.1));
    float3 coreCol = mix(u.secondaryColor * 0.55, u.primaryColor, 0.35 + 0.50 * swirl);
    // Specular highlight top-left
    float specDist = length(p - float2(-0.17, 0.19));
    float spec = exp(-28.0 * specDist * specDist) * 0.65;

    float3 orbRGB = coreCol * (0.45 + 0.55 * z) + u.primaryColor * fresnel * 0.95 + float3(1.0) * spec;
    float3 glowRGB = mix(u.secondaryColor, u.primaryColor, 0.72) * (halo + outerRing);

    float3 finalRGB = glowRGB + orbRGB * sphereMask;
    float alpha = clamp(sphereMask * 0.96 + halo * 0.65 + outerRing * 0.85, 0.0, 1.0);
    return float4(finalRGB * alpha, alpha);
}
"""

// MARK: - Shared Controller

final class OracleController {
    private let lock = NSLock()
    private var _state: OracleState = .idle
    private var _audioLevel: Float = 0.15
    private var _caption: String = ""
    var onCaptionChanged: ((String) -> Void)?

    var state: OracleState {
        get { lock.lock(); defer { lock.unlock() }; return _state }
        set { lock.lock(); _state = newValue; lock.unlock() }
    }

    var audioLevel: Float {
        get { lock.lock(); defer { lock.unlock() }; return _audioLevel }
        set { lock.lock(); _audioLevel = max(0.0, min(1.0, newValue)); lock.unlock() }
    }

    var caption: String {
        get { lock.lock(); defer { lock.unlock() }; return _caption }
        set {
            lock.lock()
            _caption = newValue
            let cb = onCaptionChanged
            lock.unlock()
            if let cb = cb {
                DispatchQueue.main.async { cb(newValue) }
            }
        }
    }
}

// MARK: - Metal Renderer (Live MTKView + Offscreen Snapshot)

final class MetalOrbRenderer: NSObject, MTKViewDelegate {
    let device: MTLDevice
    let commandQueue: MTLCommandQueue
    let pipelineState: MTLRenderPipelineState
    let controller: OracleController
    private let startTime = CACurrentMediaTime()

    init?(controller: OracleController) {
        guard let dev = MTLCreateSystemDefaultDevice(),
              let queue = dev.makeCommandQueue() else {
            return nil
        }
        self.device = dev
        self.commandQueue = queue
        self.controller = controller

        do {
            let lib = try dev.makeLibrary(source: orbShaderSource, options: nil)
            guard let vfn = lib.makeFunction(name: "orb_vertex"),
                  let ffn = lib.makeFunction(name: "orb_fragment") else {
                return nil
            }
            let desc = MTLRenderPipelineDescriptor()
            desc.vertexFunction = vfn
            desc.fragmentFunction = ffn
            desc.colorAttachments[0].pixelFormat = .bgra8Unorm
            desc.colorAttachments[0].isBlendingEnabled = true
            desc.colorAttachments[0].sourceRGBBlendFactor = .one
            desc.colorAttachments[0].destinationRGBBlendFactor = .oneMinusSourceAlpha
            desc.colorAttachments[0].sourceAlphaBlendFactor = .one
            desc.colorAttachments[0].destinationAlphaBlendFactor = .oneMinusSourceAlpha
            self.pipelineState = try dev.makeRenderPipelineState(descriptor: desc)
        } catch {
            fputs("Metal shader compilation failed: \(error)\n", stderr)
            return nil
        }
        super.init()
    }

    private func currentUniforms(overrideTime: Float? = nil) -> OrbUniforms {
        let st = controller.state
        let t = overrideTime ?? Float(CACurrentMediaTime() - startTime)
        return OrbUniforms(
            time: t,
            audioLevel: controller.audioLevel,
            speed: st.speed,
            pad0: 0,
            primaryColor: st.primaryColor,
            pad1: 0,
            secondaryColor: st.secondaryColor,
            pad2: 0
        )
    }

    func mtkView(_ view: MTKView, drawableSizeWillChange size: CGSize) {}

    func draw(in view: MTKView) {
        guard let rpd = view.currentRenderPassDescriptor,
              let drawable = view.currentDrawable,
              let cmd = commandQueue.makeCommandBuffer(),
              let enc = cmd.makeRenderCommandEncoder(descriptor: rpd) else {
            return
        }
        var u = currentUniforms()
        enc.setRenderPipelineState(pipelineState)
        enc.setFragmentBytes(&u, length: MemoryLayout<OrbUniforms>.stride, index: 0)
        enc.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 4)
        enc.endEncoding()
        cmd.present(drawable)
        cmd.commit()
    }

    /// Render a single offscreen Retina frame to PNG (for headless visual verification & benchmarks).
    func renderSnapshotPNG(to path: String, size: Int = 512, caption: String = "") -> Bool {
        let texDesc = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .bgra8Unorm,
            width: size,
            height: size,
            mipmapped: false
        )
        texDesc.usage = [.renderTarget, .shaderRead]
        texDesc.storageMode = .shared
        guard let tex = device.makeTexture(descriptor: texDesc),
              let cmd = commandQueue.makeCommandBuffer() else {
            return false
        }

        let rpd = MTLRenderPassDescriptor()
        rpd.colorAttachments[0].texture = tex
        rpd.colorAttachments[0].loadAction = .clear
        rpd.colorAttachments[0].clearColor = MTLClearColor(red: 0.05, green: 0.06, blue: 0.10, alpha: 1.0)
        rpd.colorAttachments[0].storeAction = .store

        guard let enc = cmd.makeRenderCommandEncoder(descriptor: rpd) else { return false }
        var u = currentUniforms(overrideTime: 1.25)
        enc.setRenderPipelineState(pipelineState)
        enc.setFragmentBytes(&u, length: MemoryLayout<OrbUniforms>.stride, index: 0)
        enc.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 4)
        enc.endEncoding()
        cmd.commit()
        cmd.waitUntilCompleted()

        let bpr = size * 4
        var pixels = [UInt8](repeating: 0, count: bpr * size)
        tex.getBytes(&pixels, bytesPerRow: bpr, from: MTLRegionMake2D(0, 0, size, size), mipmapLevel: 0)

        let cs = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
        guard let ctx = CGContext(
            data: &pixels,
            width: size,
            height: size,
            bitsPerComponent: 8,
            bytesPerRow: bpr,
            space: cs,
            bitmapInfo: bitmapInfo
        ) else {
            return false
        }

        // Composite crisp Retina status badge / caption pill if provided
        if !caption.isEmpty {
            let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = nsCtx
            let pillRect = NSRect(x: 40, y: 24, width: size - 80, height: 48)
            let pillPath = NSBezierPath(roundedRect: pillRect, xRadius: 24, yRadius: 24)
            NSColor(calibratedWhite: 0.08, alpha: 0.84).setFill()
            pillPath.fill()
            NSColor(calibratedWhite: 1.0, alpha: 0.18).setStroke()
            pillPath.lineWidth = 1.5
            pillPath.stroke()

            let para = NSMutableParagraphStyle()
            para.alignment = .center
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: 18, weight: .semibold),
                .foregroundColor: NSColor.white,
                .paragraphStyle: para
            ]
            let textRect = NSRect(x: pillRect.minX + 16, y: pillRect.minY + 12, width: pillRect.width - 32, height: 26)
            (caption as NSString).draw(in: textRect, withAttributes: attrs)
            NSGraphicsContext.restoreGraphicsState()
        }

        guard let cgImg = ctx.makeImage() else { return false }
        let url = URL(fileURLWithPath: path)
        guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
            return false
        }
        CGImageDestinationAddImage(dest, cgImg, nil)
        return CGImageDestinationFinalize(dest)
    }
}

// MARK: - Unix Domain Socket Control Server

final class OracleSocketServer {
    let sockPath: String
    let controller: OracleController
    private var serverFd: Int32 = -1
    private var running = false

    init(sockPath: String, controller: OracleController) {
        self.sockPath = sockPath
        self.controller = controller
    }

    func start() {
        let dir = (sockPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        unlink(sockPath)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(sockPath.utf8)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path) - 1
        guard pathBytes.count <= maxLen else {
            close(fd)
            return
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { rawBuf in
            for (idx, b) in pathBytes.enumerated() {
                rawBuf[idx] = b
            }
            rawBuf[pathBytes.count] = 0
        }

        let bindRes = withUnsafePointer(to: &addr) { ptr -> Int32 in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sptr in
                bind(fd, sptr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindRes == 0, listen(fd, 8) == 0 else {
            close(fd)
            return
        }
        chmod(sockPath, 0o600)
        self.serverFd = fd
        self.running = true

        DispatchQueue.global(qos: .userInteractive).async { [weak self] in
            while let self = self, self.running {
                let client = accept(self.serverFd, nil, nil)
                if client < 0 { break }
                DispatchQueue.global(qos: .userInteractive).async {
                    self.handleClient(client)
                }
            }
        }
    }

    private func handleClient(_ fd: Int32) {
        defer { close(fd) }
        var buf = [UInt8](repeating: 0, count: 4096)
        var acc = Data()
        while true {
            let n = read(fd, &buf, buf.count)
            if n <= 0 { break }
            acc.append(contentsOf: buf[0..<n])
            while let nlIdx = acc.firstIndex(of: 0x0A) {
                let lineData = acc.subdata(in: 0..<nlIdx)
                acc.removeSubrange(0...nlIdx)
                let reply = processCommand(lineData)
                var out = reply
                out.append(0x0A)
                _ = out.withUnsafeBytes { ptr in
                    write(fd, ptr.baseAddress, out.count)
                }
            }
        }
    }

    private func processCommand(_ data: Data) -> Data {
        let bootMs = Double(DispatchTime.now().uptimeNanoseconds - processStartNs) / 1_000_000.0
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return Data("{\"ok\":false,\"error\":\"invalid_json\"}".utf8)
        }
        let op = (obj["op"] as? String) ?? "ping"
        switch op {
        case "state":
            if let s = obj["state"] as? String, let st = OracleState(rawValue: s.lowercased()) {
                controller.state = st
            }
            if let lvl = obj["level"] as? Double {
                controller.audioLevel = Float(lvl)
            }
            if let cap = obj["caption"] as? String {
                controller.caption = cap
            }
        case "quit":
            DispatchQueue.main.async { NSApp.terminate(nil) }
        default:
            break
        }
        let resp: [String: Any] = [
            "ok": true,
            "state": controller.state.rawValue,
            "caption": controller.caption,
            "fps": 120,
            "boot_ms": round(bootMs * 100.0) / 100.0
        ]
        return (try? JSONSerialization.data(withJSONObject: resp)) ?? Data("{\"ok\":true}".utf8)
    }

    func stop() {
        running = false
        if serverFd >= 0 {
            close(serverFd)
            serverFd = -1
        }
        unlink(sockPath)
    }
}

// MARK: - Floating Translucent Panel

final class OraclePanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    let controller: OracleController
    let sockServer: OracleSocketServer?
    var panel: OraclePanel?
    var renderer: MetalOrbRenderer?
    var captionLabel: NSTextField?
    var captionPill: NSVisualEffectView?

    init(controller: OracleController, sockServer: OracleSocketServer?) {
        self.controller = controller
        self.sockServer = sockServer
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let orbSize: CGFloat = 156
        let totalW: CGFloat = 280
        let totalH: CGFloat = 216
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let origin = NSPoint(x: screenFrame.maxX - totalW - 28, y: screenFrame.minY + 32)

        let p = OraclePanel(
            contentRect: NSRect(origin: origin, size: NSSize(width: totalW, height: totalH)),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.level = .floating
        p.isMovableByWindowBackground = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let root = NSView(frame: NSRect(x: 0, y: 0, width: totalW, height: totalH))
        root.wantsLayer = true
        root.layer?.backgroundColor = NSColor.clear.cgColor

        if let r = MetalOrbRenderer(controller: controller) {
            self.renderer = r
            let mtk = MTKView(
                frame: NSRect(x: (totalW - orbSize) / 2.0, y: 52, width: orbSize, height: orbSize),
                device: r.device
            )
            mtk.clearColor = MTLClearColor(red: 0, green: 0, blue: 0, alpha: 0)
            mtk.layer?.isOpaque = false
            mtk.preferredFramesPerSecond = 120
            mtk.delegate = r
            root.addSubview(mtk)
        }

        let pill = NSVisualEffectView(frame: NSRect(x: 16, y: 8, width: totalW - 32, height: 34))
        pill.material = .hudWindow
        pill.blendingMode = .behindWindow
        pill.state = .active
        pill.wantsLayer = true
        pill.layer?.cornerRadius = 17
        pill.layer?.masksToBounds = true
        pill.isHidden = controller.caption.isEmpty

        let label = NSTextField(labelWithString: controller.caption)
        label.frame = NSRect(x: 12, y: 7, width: pill.frame.width - 24, height: 20)
        label.alignment = .center
        label.textColor = .white
        label.font = .systemFont(ofSize: 12, weight: .semibold)
        label.lineBreakMode = .byTruncatingTail
        pill.addSubview(label)
        root.addSubview(pill)

        self.captionPill = pill
        self.captionLabel = label

        controller.onCaptionChanged = { [weak self] text in
            self?.captionLabel?.stringValue = text
            self?.captionPill?.isHidden = text.isEmpty
        }

        p.contentView = root
        p.orderFrontRegardless()
        self.panel = p
        sockServer?.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        sockServer?.stop()
    }
}

// MARK: - CLI Entrypoint

func argValue(_ flag: String) -> String? {
    let args = CommandLine.arguments
    if let idx = args.firstIndex(of: flag), idx + 1 < args.count {
        return args[idx + 1]
    }
    return nil
}

let controller = OracleController()
if let s = argValue("--state"), let st = OracleState(rawValue: s.lowercased()) {
    controller.state = st
}
if let lvl = argValue("--level"), let f = Float(lvl) {
    controller.audioLevel = f
}
if let cap = argValue("--caption") {
    controller.caption = cap
}

// Fast headless/offscreen Metal snapshot mode for visual inspection & cold-boot benchmarking
if let snapPath = argValue("--snapshot") {
    let tRender0 = DispatchTime.now().uptimeNanoseconds
    guard let renderer = MetalOrbRenderer(controller: controller) else {
        fputs("{\"ok\":false,\"error\":\"metal_unavailable\"}\n", stderr)
        exit(1)
    }
    let ok = renderer.renderSnapshotPNG(to: snapPath, size: 512, caption: controller.caption)
    let nowNs = DispatchTime.now().uptimeNanoseconds
    let bootMs = Double(nowNs - processStartNs) / 1_000_000.0
    let renderMs = Double(nowNs - tRender0) / 1_000_000.0
    let out: [String: Any] = [
        "ok": ok,
        "gpu": renderer.device.name,
        "state": controller.state.rawValue,
        "boot_to_png_ms": round(bootMs * 100.0) / 100.0,
        "metal_render_ms": round(renderMs * 100.0) / 100.0,
        "path": snapPath
    ]
    if let data = try? JSONSerialization.data(withJSONObject: out), let str = String(data: data, encoding: .utf8) {
        print(str)
    }
    exit(ok ? 0 : 1)
}

// Optional headless UDS daemon mode (no visible window) for automated socket tests
let sockPath = argValue("--socket") ?? (NSHomeDirectory() + "/.decisions/cache/oracle_shell.sock")
let sockServer = OracleSocketServer(sockPath: sockPath, controller: controller)

if CommandLine.arguments.contains("--headless-rpc") {
    sockServer.start()
    signal(SIGTERM) { _ in exit(0) }
    signal(SIGINT) { _ in exit(0) }
    RunLoop.main.run()
    exit(0)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate(controller: controller, sockServer: sockServer)
app.delegate = delegate
app.run()
