import CoreGraphics
import Foundation
import PDFKit
import Vision

// Read-only, strictly on-device macOS Vision OCR helper for scanned PDF pages.
// Imports no networking frameworks and never modifies the input PDF.

struct OcrObservationPayload: Encodable {
    let text: String
    let confidence: Double
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct OcrPagePayload: Encodable {
    let type: String = "page"
    let pdf_page: Int
    let width_pt: Double
    let height_pt: Double
    let duration_ms: Int
    let recognition_level: String
    let revision: Int
    let observations: [OcrObservationPayload]
}

struct OcrPageErrorPayload: Encodable {
    let type: String = "page_error"
    let pdf_page: Int
    let error: String
    let error_kind: String
    let duration_ms: Int
}

struct OcrDonePayload: Encodable {
    let type: String = "done"
    let pages_processed: Int
    let total_duration_ms: Int
    let recognition_level: String
    let revision: Int
}

func emitJSON<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if let data = try? encoder.encode(value) {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0A]))
        fflush(stdout)
    }
}

func fail(_ message: String, code: Int32 = 2) -> Never {
    fputs("macos_vision_ocr: \(message)\n", stderr)
    fflush(stderr)
    exit(code)
}

func clamp01(_ value: Double) -> Double {
    if !value.isFinite {
        return 0.0
    }
    return min(1.0, max(0.0, value))
}

struct Config {
    var pdfPath: String = ""
    var pages: [Int] = []
    var recognitionLevel: String = "accurate"
    var dpi: Double = 200.0
    var maxPixels: Int = 4096
    var languages: [String] = []
}

func parseArgs() -> Config {
    var cfg = Config()
    let args = Array(CommandLine.arguments.dropFirst())
    var i = 0
    while i < args.count {
        let flag = args[i]
        guard i + 1 < args.count else {
            fail("Missing value for argument \(flag)")
        }
        let val = args[i + 1]
        i += 2
        switch flag {
        case "--pdf":
            cfg.pdfPath = val
        case "--pages":
            let parts = val.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }
            var seen = Set<Int>()
            for p in parts where !p.isEmpty {
                guard let num = Int(p), num >= 1 else {
                    fail("Invalid page number: \(p)")
                }
                if seen.insert(num).inserted {
                    cfg.pages.append(num)
                }
            }
            cfg.pages.sort()
        case "--recognition-level":
            guard val == "accurate" || val == "fast" else {
                fail("Unsupported recognition level: \(val)")
            }
            cfg.recognitionLevel = val
        case "--dpi":
            guard let parsed = Double(val), parsed.isFinite else {
                fail("Invalid DPI: \(val)")
            }
            cfg.dpi = min(300.0, max(72.0, parsed))
        case "--max-pixels":
            guard let parsed = Int(val) else {
                fail("Invalid max-pixels: \(val)")
            }
            cfg.maxPixels = min(8192, max(512, parsed))
        case "--languages":
            cfg.languages = val.split(separator: ",")
                .map { $0.trimmingCharacters(in: .whitespaces) }
                .filter { !$0.isEmpty }
        default:
            fail("Unknown argument: \(flag)")
        }
    }
    if cfg.pdfPath.isEmpty {
        fail("Missing required --pdf argument")
    }
    return cfg
}

func renderPageToCGImage(_ page: PDFPage, dpi: Double, maxPixels: Int) -> (CGImage, Double, Double)? {
    let crop = page.bounds(for: .cropBox)
    let box: PDFDisplayBox = (crop.width > 0 && crop.height > 0) ? .cropBox : .mediaBox
    let rect = page.bounds(for: box)
    guard rect.width > 0 && rect.height > 0 else {
        return nil
    }
    let rot = ((page.rotation % 360) + 360) % 360
    let wPt = Double((rot == 90 || rot == 270) ? rect.height : rect.width)
    let hPt = Double((rot == 90 || rot == 270) ? rect.width : rect.height)
    let desiredScale = dpi / 72.0
    let maxSide = max(wPt, hPt, 1.0)
    let scale = min(desiredScale, Double(maxPixels) / maxSide)
    let pxW = max(1, Int(ceil(wPt * scale)))
    let pxH = max(1, Int(ceil(hPt * scale)))

    let colorSpace = CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil,
        width: pxW,
        height: pxH,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else {
        return nil
    }
    ctx.interpolationQuality = .high
    ctx.setFillColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
    ctx.fill(CGRect(x: 0, y: 0, width: pxW, height: pxH))
    ctx.scaleBy(x: CGFloat(pxW) / CGFloat(wPt), y: CGFloat(pxH) / CGFloat(hPt))
    // PDFPage.draw(with:to:) already applies page.transform(for: box) for /CropBox and /Rotate.
    page.draw(with: box, to: ctx)
    guard let image = ctx.makeImage() else {
        return nil
    }
    return (image, wPt, hPt)
}

func main() {
    let cfg = parseArgs()
    let fm = FileManager.default
    // attributesOfItem uses lstat(), rejecting symlinks, directories, FIFOs, and special files.
    guard let attrs = try? fm.attributesOfItem(atPath: cfg.pdfPath),
          let fileType = attrs[.type] as? FileAttributeType,
          fileType == .typeRegular else {
        fail("PDF path does not exist or is not an ordinary regular file.")
    }
    let url = URL(fileURLWithPath: cfg.pdfPath)
    guard let doc = PDFDocument(url: url) else {
        fail("Unable to open PDF document.")
    }
    if doc.isEncrypted || doc.isLocked {
        fail("Encrypted or password-protected PDF files are not decrypted.")
    }

    let pageCount = doc.pageCount
    let targetPages = cfg.pages.isEmpty ? (pageCount > 0 ? Array(1...pageCount) : []) : cfg.pages
    let totalStart = Date()
    let probeReq = VNRecognizeTextRequest()
    let activeRevision = probeReq.revision
    var processed = 0

    for pdfPage in targetPages {
        let pageStart = Date()
        guard pdfPage >= 1 && pdfPage <= pageCount, let page = doc.page(at: pdfPage - 1) else {
            let elapsed = Int(round(Date().timeIntervalSince(pageStart) * 1000.0))
            emitJSON(OcrPageErrorPayload(
                pdf_page: pdfPage,
                error: "Page index out of bounds.",
                error_kind: "bounds",
                duration_ms: elapsed
            ))
            continue
        }
        autoreleasepool {
            guard let (cgImage, wPt, hPt) = renderPageToCGImage(page, dpi: cfg.dpi, maxPixels: cfg.maxPixels) else {
                let elapsed = Int(round(Date().timeIntervalSince(pageStart) * 1000.0))
                emitJSON(OcrPageErrorPayload(
                    pdf_page: pdfPage,
                    error: "Failed to rasterize PDF page.",
                    error_kind: "render",
                    duration_ms: elapsed
                ))
                return
            }

            let request = VNRecognizeTextRequest()
            request.recognitionLevel = (cfg.recognitionLevel == "fast") ? .fast : .accurate
            request.usesLanguageCorrection = true
            if !cfg.languages.isEmpty {
                request.recognitionLanguages = cfg.languages
            } else if #available(macOS 13.0, *), cfg.recognitionLevel == "accurate" {
                request.automaticallyDetectsLanguage = true
            }

            let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
            do {
                try handler.perform([request])
                var items: [OcrObservationPayload] = []
                for obs in (request.results ?? []) {
                    guard let candidate = obs.topCandidates(1).first else { continue }
                    let cleaned = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
                    if cleaned.isEmpty { continue }
                    let box = obs.boundingBox
                    items.append(OcrObservationPayload(
                        text: cleaned,
                        confidence: clamp01(Double(candidate.confidence)),
                        x: clamp01(Double(box.minX)),
                        y: clamp01(Double(box.minY)),
                        width: clamp01(Double(box.width)),
                        height: clamp01(Double(box.height))
                    ))
                }
                let elapsed = Int(round(Date().timeIntervalSince(pageStart) * 1000.0))
                processed += 1
                emitJSON(OcrPagePayload(
                    pdf_page: pdfPage,
                    width_pt: wPt,
                    height_pt: hPt,
                    duration_ms: elapsed,
                    recognition_level: cfg.recognitionLevel,
                    revision: request.revision,
                    observations: items
                ))
            } catch {
                let elapsed = Int(round(Date().timeIntervalSince(pageStart) * 1000.0))
                emitJSON(OcrPageErrorPayload(
                    pdf_page: pdfPage,
                    error: "Vision recognition failed: \(error.localizedDescription)",
                    error_kind: "recognition",
                    duration_ms: elapsed
                ))
            }
        }
    }

    let totalMs = Int(round(Date().timeIntervalSince(totalStart) * 1000.0))
    emitJSON(OcrDonePayload(
        pages_processed: processed,
        total_duration_ms: totalMs,
        recognition_level: cfg.recognitionLevel,
        revision: activeRevision
    ))
}

main()
