import Foundation
import HeadroomCore

struct LaunchOptions {
    let demo: Bool
    let openPanel: Bool
    let screenshotPath: String?
    let iconModeOverride: MenuBarIconMode?

    init(arguments: [String]) {
        demo = arguments.contains("--demo")
        openPanel = arguments.contains("--open-panel")
        screenshotPath = Self.value(after: "--screenshot", in: arguments)
        iconModeOverride = Self.value(after: "--icon-mode", in: arguments).flatMap(MenuBarIconMode.init(rawValue:))
    }

    private static func value(after flag: String, in arguments: [String]) -> String? {
        guard let index = arguments.firstIndex(of: flag), arguments.indices.contains(index + 1) else { return nil }
        return arguments[index + 1]
    }
}
