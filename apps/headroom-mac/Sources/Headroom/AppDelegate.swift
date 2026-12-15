import AppKit
import Darwin
import HeadroomCore

private enum ScreenshotError: LocalizedError {
    case noImage
    case noPNG

    var errorDescription: String? {
        switch self {
        case .noImage: "the panel could not be rendered"
        case .noPNG: "the rendered panel could not be encoded as PNG"
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var controller: StatusItemController?
    private var model: HeadroomModel?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let options = LaunchOptions(arguments: CommandLine.arguments)
        let model = options.demo
            ? HeadroomModel(
                client: DemoQuotaClient(),
                speed: DemoSpeedEnvironment(),
                store: InMemoryPreferencesStore(),
                clock: { DemoData.referenceNow }
            )
            : HeadroomModel(client: ThebeesClient(), speed: NativeSpeedEnvironment())
        if let override = options.iconModeOverride {
            model.preferences.iconMode = override
        }
        let controller = StatusItemController(model: model)
        self.model = model
        self.controller = controller
        model.start()

        if let screenshotPath = options.screenshotPath {
            Task {
                await model.refresh(forceLive: false).value
                await model.refreshSpeed(forceSync: false).value
                try? await Task.sleep(for: .milliseconds(250))
                do {
                    try Self.writeScreenshot(of: controller, to: screenshotPath)
                } catch {
                    let message = "Headroom: --screenshot \(screenshotPath) failed: \(error.localizedDescription)\n"
                    FileHandle.standardError.write(Data(message.utf8))
                    Darwin.exit(1)
                }
                NSApp.terminate(nil)
            }
            return
        }

        if options.openPanel {
            Task {
                try? await Task.sleep(for: .milliseconds(350))
                controller.open()
            }
        }
    }

    private static func writeScreenshot(of controller: StatusItemController, to path: String) throws {
        guard let image = controller.snapshotPanelImage(darkMode: true) else { throw ScreenshotError.noImage }
        guard let tiff = image.tiffRepresentation,
              let rep = NSBitmapImageRep(data: tiff),
              let png = rep.representation(using: .png, properties: [:]) else {
            throw ScreenshotError.noPNG
        }
        try png.write(to: URL(fileURLWithPath: path))
    }
}
