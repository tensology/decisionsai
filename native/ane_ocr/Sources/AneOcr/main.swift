import CoreGraphics
import Foundation
import ImageIO
import Vision

struct OCRBox: Codable {
    let text: String
    let confidence: Float
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct OCRResult: Codable {
    let ok: Bool
    let ocr_ms: Double
    let count: Int
    let boxes: [OCRBox]
    let error: String?
}

func recognizeTextBoxes(cgImage: CGImage, accurate: Bool = false) -> OCRResult {
    let t0 = DispatchTime.now().uptimeNanoseconds
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = accurate ? .accurate : .fast
    req.usesLanguageCorrection = true
    req.minimumTextHeight = 0.008

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([req])
    } catch {
        let ms = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0
        return OCRResult(ok: false, ocr_ms: round(ms * 100.0) / 100.0, count: 0, boxes: [], error: "\(error)")
    }

    var boxes: [OCRBox] = []
    if let obsList = req.results {
        boxes.reserveCapacity(obsList.count)
        for obs in obsList {
            guard let top = obs.topCandidates(1).first else { continue }
            let txt = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if txt.isEmpty { continue }
            let bb = obs.boundingBox
            // Convert Vision normalized bottom-left coordinates to top-left 0.0..1.0 coordinates
            let x = max(0.0, min(1.0, Double(bb.minX)))
            let y = max(0.0, min(1.0, Double(1.0 - bb.maxY)))
            let w = max(0.0, min(1.0 - x, Double(bb.width)))
            let h = max(0.0, min(1.0 - y, Double(bb.height)))
            boxes.append(OCRBox(text: txt, confidence: top.confidence, x: x, y: y, w: w, h: h))
        }
    }

    let ms = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0
    return OCRResult(ok: true, ocr_ms: round(ms * 100.0) / 100.0, count: boxes.count, boxes: boxes, error: nil)
}

func loadCGImage(path: String) -> CGImage? {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
}

@_silgen_name("shm_open")
func c_shm_open(_ name: UnsafePointer<CChar>, _ oflag: Int32, _ mode: mode_t) -> Int32

func loadCGImageFromShm(shmName: String, width: Int, height: Int, bytesPerRow: Int) -> CGImage? {
    guard width > 0, height > 0, bytesPerRow >= width * 4 else { return nil }
    let byteCount = bytesPerRow * height
    guard byteCount > 0 else { return nil }

    let fd = shmName.withCString { c_shm_open($0, O_RDONLY, 0) }
    guard fd >= 0 else { return nil }
    defer { close(fd) }

    guard let rawPtr = mmap(nil, byteCount, PROT_READ, MAP_SHARED, fd, 0), rawPtr != MAP_FAILED else {
        return nil
    }
    let copied = Data(bytes: rawPtr, count: byteCount)
    munmap(rawPtr, byteCount)

    guard let provider = CGDataProvider(data: copied as CFData) else { return nil }
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipLast.rawValue)
    return CGImage(
        width: width,
        height: height,
        bitsPerComponent: 8,
        bitsPerPixel: 32,
        bytesPerRow: bytesPerRow,
        space: colorSpace,
        bitmapInfo: bitmapInfo,
        provider: provider,
        decode: nil,
        shouldInterpolate: false,
        intent: .defaultIntent
    )
}

func encodeResult(_ res: OCRResult) -> Data {
    let enc = JSONEncoder()
    return (try? enc.encode(res)) ?? Data("{\"ok\":false,\"error\":\"encode_failed\"}".utf8)
}

func runUDSServer(sockPath: String) {
    let dir = (sockPath as NSString).deletingLastPathComponent
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    unlink(sockPath)

    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { exit(1) }

    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(sockPath.utf8)
    let maxLen = MemoryLayout.size(ofValue: addr.sun_path) - 1
    guard pathBytes.count <= maxLen else { close(fd); exit(1) }
    withUnsafeMutableBytes(of: &addr.sun_path) { rawBuf in
        for (idx, b) in pathBytes.enumerated() { rawBuf[idx] = b }
        rawBuf[pathBytes.count] = 0
    }

    let bindRes = withUnsafePointer(to: &addr) { ptr -> Int32 in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sptr in
            bind(fd, sptr, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard bindRes == 0, listen(fd, 8) == 0 else { close(fd); exit(1) }
    chmod(sockPath, 0o600)

    signal(SIGTERM) { _ in exit(0) }
    signal(SIGINT) { _ in exit(0) }

    while true {
        let client = accept(fd, nil, nil)
        if client < 0 { break }
        DispatchQueue.global(qos: .userInteractive).async {
            defer { close(client) }
            var buf = [UInt8](repeating: 0, count: 8192)
            var acc = Data()
            while true {
                let n = read(client, &buf, buf.count)
                if n <= 0 { break }
                acc.append(contentsOf: buf[0..<n])
                while let nl = acc.firstIndex(of: 0x0A) {
                    let line = acc.subdata(in: 0..<nl)
                    acc.removeSubrange(0...nl)
                    var out: Data
                    if let req = try? JSONSerialization.jsonObject(with: line) as? [String: Any] {
                        let op = (req["op"] as? String) ?? "ocr"
                        if op == "ping" {
                            out = Data("{\"ok\":true,\"engine\":\"apple_vision_ane\",\"shm\":true}".utf8)
                        } else if op == "quit" {
                            out = Data("{\"ok\":true}".utf8)
                            out.append(0x0A)
                            _ = out.withUnsafeBytes { write(client, $0.baseAddress, out.count) }
                            unlink(sockPath)
                            exit(0)
                        } else if op == "ocr_shm",
                                  let shmName = req["shm_name"] as? String,
                                  let w = req["width"] as? Int,
                                  let h = req["height"] as? Int,
                                  let bpr = req["bytes_per_row"] as? Int,
                                  let cg = loadCGImageFromShm(shmName: shmName, width: w, height: h, bytesPerRow: bpr) {
                            let accMode = (req["accurate"] as? Bool) ?? false
                            out = encodeResult(recognizeTextBoxes(cgImage: cg, accurate: accMode))
                        } else if let imgPath = req["image_path"] as? String, let cg = loadCGImage(path: imgPath) {
                            let accMode = (req["accurate"] as? Bool) ?? false
                            out = encodeResult(recognizeTextBoxes(cgImage: cg, accurate: accMode))
                        } else {
                            out = Data("{\"ok\":false,\"error\":\"invalid_image_path\"}".utf8)
                        }
                    } else {
                        out = Data("{\"ok\":false,\"error\":\"invalid_json\"}".utf8)
                    }
                    out.append(0x0A)
                    _ = out.withUnsafeBytes { write(client, $0.baseAddress, out.count) }
                }
            }
        }
    }
}

func argVal(_ flag: String) -> String? {
    let args = CommandLine.arguments
    if let i = args.firstIndex(of: flag), i + 1 < args.count {
        return args[i + 1]
    }
    return nil
}

if let sock = argVal("--socket") {
    runUDSServer(sockPath: sock)
    exit(0)
}

if let imgPath = argVal("--image") {
    guard let cg = loadCGImage(path: imgPath) else {
        print("{\"ok\":false,\"error\":\"failed_to_load_image\"}")
        exit(1)
    }
    let accurate = CommandLine.arguments.contains("--accurate")
    let res = recognizeTextBoxes(cgImage: cg, accurate: accurate)
    if let str = String(data: encodeResult(res), encoding: .utf8) {
        print(str)
    }
    exit(res.ok ? 0 : 1)
}

print("{\"ok\":false,\"error\":\"usage: decisionsai-ane-ocr --image <path> | --socket <path>\"}")
exit(2)
