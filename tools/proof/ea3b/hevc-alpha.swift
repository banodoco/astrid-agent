// EA-3b: genuine Apple VideoToolbox alpha witness.
//
// 1. Writes a ~2 s moving RGBA source (opaque moving shapes over a transparent
//    background) as ProRes 4444 with alpha through AVAssetWriter.
// 2. Transcodes that source to HEVC with alpha (AVVideoCodecType.hevcWithAlpha)
//    through AVAssetReader -> AVAssetWriter.
// 3. Decodes the produced clip-copy-alpha-hevc.mov with AVAssetReader and checks
//    the alpha channel per pixel: 0 outside the artwork, 255 inside it.
// 4. Prints the decoded pixel samples, the codec fourcc of the sample description
//    (`hvc1` box in stsd) and the file size, and exports the first decoded frame
//    as clip-copy-alpha-still.png for the still fallback the Safari witness needs.
//
// Exits non-zero when alpha is absent, the encoder is unavailable, or the motion
// the source carries does not survive the encode.

import AVFoundation
import CoreGraphics
import CoreImage
import CoreVideo
import Foundation
import ImageIO
import UniformTypeIdentifiers
import VideoToolbox

let width = 320
let height = 180
let fps: Int32 = 15
let frameCount = 30          // 2.0 s
let shapeSize = 60
let shapeTop = 60
let redSampleY = shapeTop + shapeSize / 2
let greenSize = 40

func shapeLeft(_ frame: Int) -> Int { 20 + frame * 8 }               // 20 px -> 252 px
func greenLeft(_ frame: Int) -> Int { min(shapeLeft(frame) + 180, width - greenSize) }

func emit(_ line: String) { print(line); fflush(stdout) }

func fail(_ message: String) -> Never {
  FileHandle.standardError.write(Data("EA3B-FAIL: \(message)\n".utf8))
  exit(1)
}

func fourcc(_ code: FourCharCode) -> String {
  let bytes = [UInt8((code >> 24) & 0xff), UInt8((code >> 16) & 0xff), UInt8((code >> 8) & 0xff), UInt8(code & 0xff)]
  return String(bytes: bytes, encoding: .ascii) ?? String(code)
}

func fileSize(_ url: URL) -> Int {
  (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? -1
}

let sourcePixelBufferAttributes: [String: Any] = [
  kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA),
  kCVPixelBufferIOSurfacePropertiesKey as String: [String: Any](),
  kCVPixelBufferWidthKey as String: width,
  kCVPixelBufferHeightKey as String: height,
]

func safeDelete(_ url: URL) {
  try? FileManager.default.removeItem(at: url)
}

var outDir = "artifacts"
let arguments = CommandLine.arguments
if let index = arguments.firstIndex(of: "--out"), index + 1 < arguments.count { outDir = arguments[index + 1] }
do {
  try FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
} catch {
  fail("cannot create the output directory \(outDir): \(error)")
}
let outURL = URL(fileURLWithPath: outDir, isDirectory: true)
let proResURL = outURL.appendingPathComponent("proof-125-ea3b-prores4444-alpha.mov")
let hevcURL = outURL.appendingPathComponent("clip-copy-alpha-hevc.mov")
let stillURL = outURL.appendingPathComponent("clip-copy-alpha-still.png")

// MARK: - Source frame

func drawSourceFrame(into buffer: CVPixelBuffer, frame: Int) {
  CVPixelBufferLockBaseAddress(buffer, [])
  defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
  guard let base = CVPixelBufferGetBaseAddress(buffer) else { fail("the source pixel buffer has no base address") }
  guard let context = CGContext(
    data: base, width: width, height: height, bitsPerComponent: 8,
    bytesPerRow: CVPixelBufferGetBytesPerRow(buffer), space: CGColorSpaceCreateDeviceRGB(),
    bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue
  ) else { fail("cannot draw into a \(width)x\(height) BGRA buffer") }
  // Top-left origin, so drawing coordinates match the decoded buffer's rows.
  context.translateBy(x: 0, y: CGFloat(height))
  context.scaleBy(x: 1, y: -1)
  context.clear(CGRect(x: 0, y: 0, width: width, height: height))
  context.setFillColor(CGColor(red: 0.93, green: 0.10, blue: 0.10, alpha: 1))
  context.fill(CGRect(x: shapeLeft(frame), y: shapeTop, width: shapeSize, height: shapeSize))
  context.setFillColor(CGColor(red: 0.10, green: 0.85, blue: 0.30, alpha: 1))
  context.fill(CGRect(x: greenLeft(frame), y: shapeTop, width: greenSize, height: greenSize))
}

// MARK: - ProRes 4444 with alpha

func writeSource() {
  safeDelete(proResURL)
  let writer: AVAssetWriter
  do { writer = try AVAssetWriter(outputURL: proResURL, fileType: .mov) }
  catch { fail("cannot create the ProRes 4444 AVAssetWriter at \(proResURL.path): \(error)") }
  let settings: [String: Any] = [
    AVVideoCodecKey: AVVideoCodecType.proRes4444,
    AVVideoWidthKey: width,
    AVVideoHeightKey: height,
  ]
  let input = AVAssetWriterInput(mediaType: .video, outputSettings: settings, sourcePixelBufferAttributes: sourcePixelBufferAttributes)
  input.expectsMediaDataInRealTime = false
  guard writer.canAdd(input) else { fail("the ProRes 4444 AVAssetWriter refuses a video input") }
  writer.add(input)
  let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: sourcePixelBufferAttributes)
  guard writer.startWriting() else { fail("ProRes 4444 startWriting failed: \(writer.error.map { "\($0)" } ?? "no error")") }
  writer.startSession(atSourceTime: .zero)

  let queue = DispatchQueue(label: "ea3b.prores")
  let finished = DispatchSemaphore(value: 0)
  var frame = 0
  input.requestMediaDataWhenReady(on: queue) {
    while input.isReadyForMoreMediaData {
      if frame >= frameCount {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      guard let pool = adaptor.pixelBufferPool else {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      var buffer: CVPixelBuffer?
      CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, pool, &buffer)
      guard let pixelBuffer = buffer else {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      drawSourceFrame(into: pixelBuffer, frame: frame)
      let time = CMTime(value: CMTimeValue(frame), timescale: fps)
      if !adaptor.append(pixelBuffer, withPresentationTime: time) {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      frame += 1
    }
  }
  finished.wait()
  guard writer.status == .completed else {
    fail("the ProRes 4444 write did not complete: status=\(writer.status.rawValue) appendedFrames=\(frame) error=\(writer.error.map { "\($0)" } ?? "none")")
  }
  emit("EA3B prores file=\(proResURL.path) bytes=\(fileSize(proResURL)) frames=\(frame)")
}

// MARK: - HEVC with alpha

func transcodeToHEVCWithAlpha() {
  safeDelete(hevcURL)
  var encoderID: CFString?
  var supported: CFDictionary?
  let probe = VTCopySupportedPropertyDictionaryForEncoder(
    width: Int32(width), height: Int32(height), codecType: kCMVideoCodecType_HEVC,
    encoderSpecification: nil, encoderIDOut: &encoderID, supportedPropertiesOut: &supported)
  emit("EA3B vt hevc-encoder-probe status=\(probe) encoder=\(encoderID.map { "\($0)" } ?? "none") hardware-decode=\(VTIsHardwareDecodeSupported(kCMVideoCodecType_HEVC))")

  let asset = AVURLAsset(url: proResURL)
  guard let track = asset.tracks(withMediaType: .video).first else { fail("the ProRes 4444 source has no video track") }
  let reader: AVAssetReader
  do { reader = try AVAssetReader(asset: asset) }
  catch { fail("cannot create an AVAssetReader for the ProRes 4444 source: \(error)") }
  let readerOutput = AVAssetReaderTrackOutput(track: track, outputSettings: [
    kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)])
  readerOutput.alwaysCopiesSampleData = false
  guard reader.canAdd(readerOutput) else { fail("the AVAssetReader refuses the ProRes 4444 track") }
  reader.add(readerOutput)

  let writer: AVAssetWriter
  do { writer = try AVAssetWriter(outputURL: hevcURL, fileType: .mov) }
  catch { fail("cannot create the HEVC-with-alpha AVAssetWriter at \(hevcURL.path): \(error)") }
  let settings: [String: Any] = [
    AVVideoCodecKey: AVVideoCodecType.hevcWithAlpha,
    AVVideoWidthKey: width,
    AVVideoHeightKey: height,
    AVVideoCompressionPropertiesKey: [kVTCompressionPropertyKey_TargetQualityForAlpha as String: 0.75] as [String: Any],
  ]
  let input = AVAssetWriterInput(mediaType: .video, outputSettings: settings, sourcePixelBufferAttributes: nil)
  input.expectsMediaDataInRealTime = false
  guard writer.canAdd(input) else {
    fail("the AVAssetWriter refuses AVVideoCodecType.hevcWithAlpha on this machine: status=\(probe)")
  }
  writer.add(input)
  guard reader.startReading() else { fail("the AVAssetReader refuses to start: \(reader.error.map { "\($0)" } ?? "no error")") }
  guard writer.startWriting() else { fail("the HEVC-with-alpha write refuses to start: \(writer.error.map { "\($0)" } ?? "no error")") }
  writer.startSession(atSourceTime: .zero)

  let queue = DispatchQueue(label: "ea3b.hevc")
  let finished = DispatchSemaphore(value: 0)
  var frames = 0
  input.requestMediaDataWhenReady(on: queue) {
    while input.isReadyForMoreMediaData {
      guard let sample = readerOutput.copyNextSampleBuffer() else {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      if !input.append(sample) {
        input.markAsFinished()
        writer.finishWriting { finished.signal() }
        return
      }
      frames += 1
    }
  }
  finished.wait()
  if reader.status == .failed {
    fail("the AVAssetReader failed while transcoding: \(reader.error.map { "\($0)" } ?? "no error")")
  }
  guard writer.status == .completed else {
    fail("the HEVC-with-alpha write did not complete: status=\(writer.status.rawValue) appendedFrames=\(frames) error=\(writer.error.map { "\($0)" } ?? "none")")
  }
  emit("EA3B hevc file=\(hevcURL.path) bytes=\(fileSize(hevcURL)) frames=\(frames)")
}

// MARK: - Per-pixel decode

struct FrameRecord {
  let index: Int
  let background: [(x: Int, y: Int, alpha: UInt8)]
  let centre: (x: Int, y: Int, r: UInt8, g: UInt8, b: UInt8, a: UInt8)
  let redCentroidX: Double
  let greenCentroidX: Double
  let minAlpha: UInt8
  let maxAlpha: UInt8
  let transparentPixels: Int
  let opaquePixels: Int
}

func inspect(_ buffer: CVPixelBuffer, index: Int) -> FrameRecord {
  CVPixelBufferLockBaseAddress(buffer, .readOnly)
  defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
  guard let base = CVPixelBufferGetBaseAddress(buffer)?.assumingMemoryBound(to: UInt8.self) else {
    fail("a decoded frame has no base address")
  }
  let row = CVPixelBufferGetBytesPerRow(buffer)
  var minAlpha: UInt8 = 255
  var maxAlpha: UInt8 = 0
  var redSum = 0.0, redCount = 0.0, greenSum = 0.0, greenCount = 0.0
  var transparentPixels = 0, opaquePixels = 0
  for y in 0..<height {
    for x in 0..<width {
      let offset = y * row + x * 4
      let b = base[offset], g = base[offset + 1], r = base[offset + 2], a = base[offset + 3]
      minAlpha = min(minAlpha, a)
      maxAlpha = max(maxAlpha, a)
      if a <= 8 { transparentPixels += 1 }
      if a >= 247 { opaquePixels += 1 }
      if a >= 200 && r >= 150 && g <= 120 && b <= 120 { redSum += Double(x); redCount += 1 }
      if a >= 200 && g >= 150 && r <= 120 && b <= 150 { greenSum += Double(x); greenCount += 1 }
    }
  }
  let points = [(5, 5), (width - 6, 5), (5, height - 6), (width / 2, 8)]
  var background: [(x: Int, y: Int, alpha: UInt8)] = []
  for (x, y) in points { background.append((x, y, base[y * row + x * 4 + 3])) }
  let cx = min(shapeLeft(index) + shapeSize / 2, width - 1)
  let offset = redSampleY * row + cx * 4
  let centre = (x: cx, y: redSampleY, r: base[offset + 2], g: base[offset + 1], b: base[offset], a: base[offset + 3])
  return FrameRecord(
    index: index, background: background, centre: centre,
    redCentroidX: redCount > 0 ? redSum / redCount : -1,
    greenCentroidX: greenCount > 0 ? greenSum / greenCount : -1,
    minAlpha: minAlpha, maxAlpha: maxAlpha,
    transparentPixels: transparentPixels, opaquePixels: opaquePixels)
}

func describe(_ record: FrameRecord) -> String {
  let points = record.background.map { "(\($0.x),\($0.y)):\($0.alpha)" }.joined(separator: " ")
  let time = String(format: "%.3f", Double(record.index) / Double(fps))
  return "EA3B decode frame=\(record.index) t=\(time)s background-alpha=\(points) "
    + "min-alpha=\(record.minAlpha) max-alpha=\(record.maxAlpha) transparent-px=\(record.transparentPixels) opaque-px=\(record.opaquePixels) "
    + "red-centroid-x=\(String(format: "%.1f", record.redCentroidX)) green-centroid-x=\(String(format: "%.1f", record.greenCentroidX)) "
    + "artwork-centre=(\(record.centre.x),\(record.centre.y)) rgba=(\(record.centre.r),\(record.centre.g),\(record.centre.b),\(record.centre.a))"
}

func exportStill(from buffer: CVPixelBuffer) {
  let image = CIImage(cvPixelBuffer: buffer)
  let context = CIContext(options: [.workingColorSpace: NSNull()])
  guard let cgImage = context.createCGImage(image, from: image.extent) else {
    fail("cannot turn the decoded frame into a CGImage for \(stillURL.path)")
  }
  safeDelete(stillURL)
  guard let destination = CGImageDestinationCreateWithURL(stillURL as CFURL, UTType.png.identifier as CFString, 1, nil) else {
    fail("cannot create the PNG destination \(stillURL.path)")
  }
  CGImageDestinationAddImage(destination, cgImage, nil)
  guard CGImageDestinationFinalize(destination) else { fail("cannot write \(stillURL.path)") }
  emit("EA3B still file=\(stillURL.path) bytes=\(fileSize(stillURL))")
}

func readSampleDescriptionFourcc(_ url: URL) -> String? {
  guard let data = try? Data(contentsOf: url) else { return nil }
  let bytes = [UInt8](data)
  let needle: [UInt8] = Array("stsd".utf8)
  guard bytes.count > needle.count + 20 else { return nil }
  for index in 0...(bytes.count - needle.count - 20) {
    if bytes[index] == needle[0], bytes[index + 1] == needle[1], bytes[index + 2] == needle[2], bytes[index + 3] == needle[3] {
      // stsd payload: version/flags (4) + entry count (4) + entry size (4) + format (4).
      let formatOffset = index + 16
      let code = UInt32(bytes[formatOffset]) << 24 | UInt32(bytes[formatOffset + 1]) << 16
        | UInt32(bytes[formatOffset + 2]) << 8 | UInt32(bytes[formatOffset + 3])
      return fourcc(code)
    }
  }
  return nil
}

struct DecodeResult {
  let label: String
  let records: [FrameRecord]
}

func decode(label: String, writeStill: Bool, makeOutput: () -> (AVAssetReader, AVAssetReaderOutput)) -> DecodeResult {
  let (reader, output) = makeOutput()
  guard reader.startReading() else { fail("AVAssetReader refused to start for \(label): \(reader.error.map { "\($0)" } ?? "no error")") }
  var records: [FrameRecord] = []
  while let sample = output.copyNextSampleBuffer() {
    guard let buffer = CMSampleBufferGetImageBuffer(sample) else { continue }
    let bufferIndex = records.count
    records.append(inspect(buffer, index: bufferIndex))
    if writeStill && bufferIndex == 0 { exportStill(from: buffer) }
  }
  if reader.status == .failed {
    fail("AVAssetReader failed on \(hevcURL.path) via \(label): \(reader.error.map { "\($0)" } ?? "no error")")
  }
  return DecodeResult(label: label, records: records)
}

func decodeTrackOutput(asset: AVURLAsset, track: AVAssetTrack, writeStill: Bool) -> DecodeResult {
  decode(label: "AVAssetReaderTrackOutput", writeStill: writeStill) {
    let reader: AVAssetReader
    do { reader = try AVAssetReader(asset: asset) } catch { fail("cannot create AVAssetReader: \(error)") }
    let concrete = AVAssetReaderTrackOutput(track: track, outputSettings: [
      kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)])
    concrete.alwaysCopiesSampleData = false
    guard reader.canAdd(concrete) else { fail("AVAssetReader refuses the track output") }
    reader.add(concrete)
    let output: AVAssetReaderOutput = concrete
    return (reader, output)
  }
}

func decodeVideoCompositionOutput(asset: AVURLAsset, track: AVAssetTrack, writeStill: Bool) -> DecodeResult {
  decode(label: "AVAssetReaderVideoCompositionOutput", writeStill: writeStill) {
    let reader: AVAssetReader
    do { reader = try AVAssetReader(asset: asset) } catch { fail("cannot create AVAssetReader: \(error)") }
    let composition = AVMutableVideoComposition()
    composition.renderSize = CGSize(width: width, height: height)
    composition.frameDuration = CMTime(value: 1, timescale: fps)
    let instruction = AVMutableVideoCompositionInstruction()
    instruction.timeRange = CMTimeRange(start: .zero, duration: asset.duration)
    instruction.layerInstructions = [AVMutableVideoCompositionLayerInstruction(assetTrack: track)]
    composition.instructions = [instruction]
    let output = AVAssetReaderVideoCompositionOutput(videoTracks: [track], videoSettings: [
      kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)])
    output.videoComposition = composition
    output.alwaysCopiesSampleData = false
    guard reader.canAdd(output) else { fail("AVAssetReader refuses the video composition output") }
    reader.add(output)
    let asOutput: AVAssetReaderOutput = output
    return (reader, asOutput)
  }
}

func carriesAlpha(_ result: DecodeResult) -> Bool {
  result.records.contains { $0.minAlpha <= 8 && $0.maxAlpha >= 247 && $0.redCentroidX >= 0 }
}

func decodeWithAlphaFallback(asset: AVURLAsset, track: AVAssetTrack, writeStill: Bool) -> DecodeResult {
  let first = decodeTrackOutput(asset: asset, track: track, writeStill: writeStill)
  emit("EA3B decode path=\(first.label) file=\(asset.url.path) frames=\(first.records.count) carries-alpha=\(carriesAlpha(first))")
  if carriesAlpha(first) { return first }
  let second = decodeVideoCompositionOutput(asset: asset, track: track, writeStill: writeStill)
  emit("EA3B decode path=\(second.label) file=\(asset.url.path) frames=\(second.records.count) carries-alpha=\(carriesAlpha(second))")
  return second
}

// MARK: - Run

writeSource()
transcodeToHEVCWithAlpha()

// The ProRes 4444 intermediate first: alpha has to survive the source write before
// any HEVC claim can be attributed to the HEVC encoder.
let proResAsset = AVURLAsset(url: proResURL)
guard let proResTrack = proResAsset.tracks(withMediaType: .video).first else { fail("the ProRes 4444 source has no video track") }
let proResDecoded = decodeWithAlphaFallback(asset: proResAsset, track: proResTrack, writeStill: false)
guard let proResFirst = proResDecoded.records.first, let proResLast = proResDecoded.records.last else {
  fail("no frame decoded from the ProRes 4444 source \(proResURL.path)")
}
emit(describe(proResFirst))
emit(describe(proResLast))
let proResCodec = proResTrack.formatDescriptions.first.map { fourcc(CMFormatDescriptionGetMediaSubType($0 as! CMFormatDescription)) } ?? "unknown"
emit("EA3B prores codec=\(proResCodec) bytes=\(fileSize(proResURL))")
guard carriesAlpha(proResDecoded) else {
  fail("the ProRes 4444 intermediate lost alpha before the HEVC step: \(describe(proResFirst))")
}

let hevcAsset = AVURLAsset(url: hevcURL)
guard let hevcTrack = hevcAsset.tracks(withMediaType: .video).first else { fail("the HEVC output has no video track") }
if let firstFormat = hevcTrack.formatDescriptions.first {
  let format = firstFormat as! CMFormatDescription
  emit("EA3B hevc track media-sub-type=\(fourcc(CMFormatDescriptionGetMediaSubType(format))) natural-size=\(hevcTrack.naturalSize) nominal-fps=\(hevcTrack.nominalFrameRate)")
} else {
  emit("EA3B hevc track has no format description")
}
emit("EA3B hevc stsd-sample-entry=\(readSampleDescriptionFourcc(hevcURL) ?? "not found") file-bytes=\(fileSize(hevcURL))")

let decoded = decodeWithAlphaFallback(asset: hevcAsset, track: hevcTrack, writeStill: true)
let alphaCarrying = carriesAlpha(decoded)

emit("EA3B decode path=\(decoded.label) frames=\(decoded.records.count)")
for record in decoded.records where record.index == 0 || record.index == frameCount / 2 || record.index == decoded.records.count - 1 {
  emit(describe(record))
}
if let first = decoded.records.first, let last = decoded.records.last {
  emit("EA3B motion red-centroid-x \(String(format: "%.1f", first.redCentroidX)) -> \(String(format: "%.1f", last.redCentroidX)) delta=\(String(format: "%.1f", last.redCentroidX - first.redCentroidX))")
}

if decoded.records.isEmpty { fail("no frame decoded from \(hevcURL.path)") }
if !alphaCarrying {
  let sample = decoded.records.first.map(describe) ?? "no frames"
  fail("alpha is absent from the decoded HEVC clip: \(sample)")
}
for record in decoded.records {
  for point in record.background where point.alpha > 8 {
    fail("transparent region (\(point.x),\(point.y)) decoded with alpha=\(point.alpha) on frame \(record.index) (expected 0): \(describe(record))")
  }
  if record.centre.a < 247 {
    fail("the artwork decoded with alpha=\(record.centre.a) at (\(record.centre.x),\(record.centre.y)) on frame \(record.index) (expected 255): \(describe(record))")
  }
  if record.redCentroidX < 0 {
    fail("frame \(record.index) decoded with no red artwork: \(describe(record))")
  }
}
guard let firstRecord = decoded.records.first, let lastRecord = decoded.records.last else { fail("no frames decoded") }
guard lastRecord.redCentroidX - firstRecord.redCentroidX > 50 else {
  fail("the source motion did not survive the encode: red centroid \(firstRecord.redCentroidX) -> \(lastRecord.redCentroidX)")
}
emit("EA3B VERIFIED codec=hevcWithAlpha file=\(hevcURL.path) bytes=\(fileSize(hevcURL)) frames=\(decoded.records.count) motion-px=\(String(format: "%.1f", lastRecord.redCentroidX - firstRecord.redCentroidX))")
