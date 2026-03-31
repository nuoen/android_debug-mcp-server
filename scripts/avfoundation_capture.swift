#!/usr/bin/env swift

import AVFoundation
import CoreImage
import Foundation
import ImageIO
import UniformTypeIdentifiers

struct Config {
    var listDevices = false
    var deviceName: String?
    var outputPath = "frame.jpg"
    var timeoutSeconds: Double = 8.0
}

enum CaptureError: Error, CustomStringConvertible {
    case deviceNotFound(String?)
    case invalidArgument(String)
    case imageEncodingFailed
    case timeout(Double)

    var description: String {
        switch self {
        case .deviceNotFound(let name):
            if let name {
                return "未找到视频设备: \(name)"
            }
            return "未找到任何视频设备"
        case .invalidArgument(let arg):
            return "无效参数: \(arg)"
        case .imageEncodingFailed:
            return "无法编码 JPEG 图像"
        case .timeout(let seconds):
            return "在 \(seconds)s 内未收到视频帧"
        }
    }
}

final class FrameCaptureDelegate: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    private let outputPath: String
    private let timeoutSeconds: Double
    private let ciContext = CIContext()
    private let finish: (Result<String, Error>) -> Void
    private var didFinish = false

    init(outputPath: String, timeoutSeconds: Double, finish: @escaping (Result<String, Error>) -> Void) {
        self.outputPath = outputPath
        self.timeoutSeconds = timeoutSeconds
        self.finish = finish
    }

    func armTimeout() {
        DispatchQueue.global().asyncAfter(deadline: .now() + timeoutSeconds) { [weak self] in
            guard let self, !self.didFinish else { return }
            self.didFinish = true
            self.finish(.failure(CaptureError.timeout(self.timeoutSeconds)))
        }
    }

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        guard !didFinish else { return }
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }

        let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
        guard let cgImage = ciContext.createCGImage(ciImage, from: ciImage.extent) else { return }

        let url = URL(fileURLWithPath: outputPath)
        guard let destination = CGImageDestinationCreateWithURL(
            url as CFURL,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            didFinish = true
            finish(.failure(CaptureError.imageEncodingFailed))
            return
        }

        CGImageDestinationAddImage(destination, cgImage, [kCGImageDestinationLossyCompressionQuality: 0.9] as CFDictionary)
        guard CGImageDestinationFinalize(destination) else {
            didFinish = true
            finish(.failure(CaptureError.imageEncodingFailed))
            return
        }

        didFinish = true
        finish(.success(outputPath))
    }
}

func parseArgs() throws -> Config {
    var config = Config()
    var i = 1
    let args = CommandLine.arguments

    while i < args.count {
        let arg = args[i]
        switch arg {
        case "--list":
            config.listDevices = true
        case "--device-name":
            i += 1
            guard i < args.count else { throw CaptureError.invalidArgument(arg) }
            config.deviceName = args[i]
        case "--output":
            i += 1
            guard i < args.count else { throw CaptureError.invalidArgument(arg) }
            config.outputPath = args[i]
        case "--timeout":
            i += 1
            guard i < args.count, let value = Double(args[i]) else {
                throw CaptureError.invalidArgument(arg)
            }
            config.timeoutSeconds = value
        default:
            throw CaptureError.invalidArgument(arg)
        }
        i += 1
    }

    return config
}

func videoDevices() -> [AVCaptureDevice] {
    AVCaptureDevice.DiscoverySession(
        deviceTypes: [.externalUnknown, .builtInWideAngleCamera, .continuityCamera],
        mediaType: .video,
        position: .unspecified
    ).devices
}

func printDevices(_ devices: [AVCaptureDevice]) {
    if devices.isEmpty {
        print("未发现视频设备")
        return
    }
    for (idx, device) in devices.enumerated() {
        print("[\(idx)] \(device.localizedName) | uniqueID=\(device.uniqueID)")
        let formats = device.formats.prefix(12)
        for format in formats {
            let desc = format.formatDescription
            let dimensions = CMVideoFormatDescriptionGetDimensions(desc)
            let ranges = format.videoSupportedFrameRateRanges
            let fps = ranges.map { range in
                String(format: "%.3f-%.3f", range.minFrameRate, range.maxFrameRate)
            }.joined(separator: ",")
            print("    \(dimensions.width)x\(dimensions.height) fps=\(fps)")
        }
    }
}

func findDevice(named needle: String?, devices: [AVCaptureDevice]) throws -> AVCaptureDevice {
    guard !devices.isEmpty else { throw CaptureError.deviceNotFound(nil) }
    guard let needle, !needle.isEmpty else { return devices[0] }

    if let exact = devices.first(where: { $0.localizedName == needle || $0.uniqueID == needle }) {
        return exact
    }
    if let fuzzy = devices.first(where: { $0.localizedName.localizedCaseInsensitiveContains(needle) }) {
        return fuzzy
    }
    throw CaptureError.deviceNotFound(needle)
}

let config: Config
do {
    config = try parseArgs()
} catch {
    fputs("参数错误: \(error)\n", stderr)
    exit(2)
}

let devices = videoDevices()
if config.listDevices {
    printDevices(devices)
    exit(0)
}

do {
    let device = try findDevice(named: config.deviceName, devices: devices)
    let session = AVCaptureSession()
    session.beginConfiguration()
    if session.canSetSessionPreset(.high) {
        session.sessionPreset = .high
    }

    let input = try AVCaptureDeviceInput(device: device)
    guard session.canAddInput(input) else {
        throw CaptureError.invalidArgument("无法为设备 \(device.localizedName) 添加输入")
    }
    session.addInput(input)

    let output = AVCaptureVideoDataOutput()
    output.alwaysDiscardsLateVideoFrames = true
    output.videoSettings = [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA
    ]
    guard session.canAddOutput(output) else {
        throw CaptureError.invalidArgument("无法添加视频输出")
    }
    session.addOutput(output)
    session.commitConfiguration()

    let semaphore = DispatchSemaphore(value: 0)
    var result: Result<String, Error>?
    let delegate = FrameCaptureDelegate(outputPath: config.outputPath, timeoutSeconds: config.timeoutSeconds) { captureResult in
        result = captureResult
        semaphore.signal()
    }

    let queue = DispatchQueue(label: "avfoundation.capture.frame")
    output.setSampleBufferDelegate(delegate, queue: queue)
    delegate.armTimeout()
    session.startRunning()
    _ = semaphore.wait(timeout: .now() + config.timeoutSeconds + 2.0)
    session.stopRunning()

    switch result {
    case .success(let path):
        print("CAPTURE_OK \(path)")
        exit(0)
    case .failure(let error):
        fputs("CAPTURE_FAILED \(error)\n", stderr)
        exit(1)
    case .none:
        fputs("CAPTURE_FAILED 未获得结果\n", stderr)
        exit(1)
    }
} catch {
    fputs("CAPTURE_FAILED \(error)\n", stderr)
    exit(1)
}
