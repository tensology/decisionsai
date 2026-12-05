import Foundation
import ScreenCaptureKit
import CoreMedia
import AVFoundation

// Streams macOS system audio as 48 kHz 16-bit signed little-endian stereo PCM to stdout.
// Uses ScreenCaptureKit (same Screen & System Audio Recording permission DecisionsAI holds).

final class AudioOutputHandler: NSObject, SCStreamOutput, SCStreamDelegate {
    private let stdoutFd = FileHandle.standardOutput.fileDescriptor
    private let sampleRate: Double = 48000
    private let channelCount: Int = 2

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio else { return }
        guard CMSampleBufferDataIsReady(sampleBuffer),
              let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc) else {
            return
        }
        let asbd = asbdPtr.pointee
        let numFrames = CMSampleBufferGetNumSamples(sampleBuffer)
        guard numFrames > 0 else { return }

        var blockBuffer: CMBlockBuffer?
        var bufferListSize = 0
        CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer,
            bufferListSizeNeededOut: &bufferListSize,
            bufferListOut: nil,
            bufferListSize: 0,
            blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil,
            flags: 0,
            blockBufferOut: nil
        )
        guard bufferListSize > 0 else { return }
        let rawList = UnsafeMutableRawPointer.allocate(byteCount: bufferListSize, alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { rawList.deallocate() }
        let audioBufferList = rawList.assumingMemoryBound(to: AudioBufferList.self)

        let status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer,
            bufferListSizeNeededOut: nil,
            bufferListOut: audioBufferList,
            bufferListSize: bufferListSize,
            blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil,
            flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment,
            blockBufferOut: &blockBuffer
        )
        guard status == noErr else { return }

        let buffers = UnsafeMutableAudioBufferListPointer(audioBufferList)
        guard !buffers.isEmpty else { return }

        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let isNonInterleaved = (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        let srcChannels = max(1, Int(asbd.mChannelsPerFrame))

        var out = [Int16](repeating: 0, count: numFrames * channelCount)

        if isFloat {
            if isNonInterleaved {
                let leftPtr = buffers[0].mData?.assumingMemoryBound(to: Float.self)
                let rightPtr = (buffers.count > 1 ? buffers[1].mData : buffers[0].mData)?.assumingMemoryBound(to: Float.self)
                guard let l = leftPtr, let r = rightPtr else { return }
                for i in 0..<numFrames {
                    let lv = max(-1.0, min(1.0, l[i]))
                    let rv = max(-1.0, min(1.0, r[i]))
                    out[i * 2] = Int16(lv * 32767.0)
                    out[i * 2 + 1] = Int16(rv * 32767.0)
                }
            } else {
                guard let ptr = buffers[0].mData?.assumingMemoryBound(to: Float.self) else { return }
                for i in 0..<numFrames {
                    let lv = max(-1.0, min(1.0, ptr[i * srcChannels]))
                    let rv = max(-1.0, min(1.0, ptr[i * srcChannels + (srcChannels > 1 ? 1 : 0)]))
                    out[i * 2] = Int16(lv * 32767.0)
                    out[i * 2 + 1] = Int16(rv * 32767.0)
                }
            }
        } else {
            // 16-bit integer PCM fallback
            if isNonInterleaved {
                let leftPtr = buffers[0].mData?.assumingMemoryBound(to: Int16.self)
                let rightPtr = (buffers.count > 1 ? buffers[1].mData : buffers[0].mData)?.assumingMemoryBound(to: Int16.self)
                guard let l = leftPtr, let r = rightPtr else { return }
                for i in 0..<numFrames {
                    out[i * 2] = l[i]
                    out[i * 2 + 1] = r[i]
                }
            } else {
                guard let ptr = buffers[0].mData?.assumingMemoryBound(to: Int16.self) else { return }
                for i in 0..<numFrames {
                    out[i * 2] = ptr[i * srcChannels]
                    out[i * 2 + 1] = ptr[i * srcChannels + (srcChannels > 1 ? 1 : 0)]
                }
            }
        }

        let written = out.withUnsafeBytes { rawBuf -> Int in
            guard let base = rawBuf.baseAddress else { return -1 }
            var total = 0
            while total < rawBuf.count {
                let n = Darwin.write(stdoutFd, base.advanced(by: total), rawBuf.count - total)
                if n <= 0 { return -1 }
                total += n
            }
            return total
        }
        if written < 0 {
            exit(0)
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fputs("SCStream stopped: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

func parseExcludedPids() -> Set<pid_t> {
    var pids = Set<pid_t>()
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        if args[i] == "--exclude-pid", i + 1 < args.count, let p = Int32(args[i + 1]) {
            pids.insert(p)
            i += 2
        } else {
            i += 1
        }
    }
    return pids
}

@main
struct DecisionsSystemAudioMain {
    static func main() async {
        signal(SIGPIPE, SIG_IGN)
        let excludedPids = parseExcludedPids()
        let handler = AudioOutputHandler()
        let audioQueue = DispatchQueue(label: "com.tensology.decisions.system-audio", qos: .userInteractive)

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let display = content.displays.first else {
                fputs("No display available for ScreenCaptureKit audio capture\n", stderr)
                exit(2)
            }
            let excludedApps = content.applications.filter { excludedPids.contains($0.processID) }
            let filter = SCContentFilter(display: display, excludingApplications: excludedApps, exceptingWindows: [])

            let config = SCStreamConfiguration()
            config.capturesAudio = true
            config.excludesCurrentProcessAudio = true
            config.sampleRate = 48000
            config.channelCount = 2
            // Minimal video stream required by SCStream; audio frames drive output.
            config.width = 2
            config.height = 2
            config.minimumFrameInterval = CMTime(value: 1, timescale: 1)
            config.queueDepth = 1

            let stream = SCStream(filter: filter, configuration: config, delegate: handler)
            try stream.addStreamOutput(handler, type: .audio, sampleHandlerQueue: audioQueue)
            try await stream.startCapture()

            // Wait until SIGTERM/SIGINT or stdout closes.
            let stopSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
            let intSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
            signal(SIGTERM, SIG_IGN)
            signal(SIGINT, SIG_IGN)

            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                let finish = {
                    stopSource.cancel()
                    intSource.cancel()
                    continuation.resume()
                }
                stopSource.setEventHandler(handler: finish)
                intSource.setEventHandler(handler: finish)
                stopSource.resume()
                intSource.resume()
            }

            try? await stream.stopCapture()
        } catch {
            fputs("System audio capture failed: \(error.localizedDescription)\n", stderr)
            exit(1)
        }
    }
}
