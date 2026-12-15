import AppKit
import HeadroomCore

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
                if let img = controller.snapshotPanelImage(darkMode: true),
                   let tiff = img.tiffRepresentation,
                   let rep = NSBitmapImageRep(data: tiff),
                   let png = rep.representation(using: .png, properties: [:]) {
                    try? png.write(to: URL(fileURLWithPath: screenshotPath))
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
}
