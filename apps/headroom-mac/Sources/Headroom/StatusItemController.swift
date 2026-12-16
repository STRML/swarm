import AppKit
import HeadroomCore
import Observation

@MainActor
final class StatusItemController: NSObject {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let panel: HeadroomPanel
    private let model: HeadroomModel
    private var outsideClickMonitor: Any?
    private var activationObserver: NSObjectProtocol?

    init(model: HeadroomModel) {
        self.model = model
        self.panel = HeadroomPanel(content: HeadroomRootView(model: model))
        super.init()
        statusItem.button?.target = self
        statusItem.button?.action = #selector(statusItemClicked)
        statusItem.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        panel.keyHandler = { [weak self] key in self?.model.handleKey(key) ?? false }
        model.onPanelEvent = { [weak self] event in self?.handlePanelEvent(event) }
        model.onCopyCommand = { cmd in
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(cmd, forType: .string)
        }
        updateIcon()
        trackObservation()
    }

    func open() {
        guard anchorRect() != nil else { return }
        model.open()
    }

    func close() {
        model.close()
    }

    func snapshotPanelImage(darkMode: Bool = true) -> NSImage? {
        if darkMode {
            panel.appearance = NSAppearance(named: .darkAqua)
        }
        panel.recordingScale = 2.0
        let h = desiredHeight(on: NSScreen.main)
        panel.setFrame(NSRect(x: 100, y: 100, width: Metrics.panelWidth, height: h), display: true)
        guard let contentView = panel.contentView else { return nil }
        contentView.layoutSubtreeIfNeeded()
        let bounds = contentView.bounds
        let scale = 2
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: Int(bounds.width) * scale,
            pixelsHigh: Int(bounds.height) * scale,
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ) else { return nil }
        rep.size = bounds.size
        contentView.cacheDisplay(in: bounds, to: rep)
        let img = NSImage(size: bounds.size)
        img.addRepresentation(rep)
        return img
    }

    private func handlePanelEvent(_ event: PanelLifecycleEvent) {
        switch event {
        case .opened:
            guard let anchor = anchorRect() else {
                model.close()
                return
            }
            panel.place(under: anchor, height: desiredHeight(on: HeadroomPanel.screen(containing: anchor)))
            panel.makeKeyAndOrderFront(nil)
            installOutsideClickMonitor()
        case .sizeChanged:
            panel.resize(to: desiredHeight(on: panel.screen))
        case .closed:
            panel.orderOut(nil)
            removeOutsideClickMonitor()
        }
    }

    @objc private func statusItemClicked() {
        if NSApp.currentEvent?.type == .rightMouseUp || NSApp.currentEvent?.modifierFlags.contains(.control) == true {
            showContextMenu()
            return
        }
        if model.isOpen {
            panel.isVisible ? close() : panel.makeKeyAndOrderFront(nil)
        } else {
            open()
        }
    }

    private func showContextMenu() {
        close()
        let menu = NSMenu()
        let refreshItem = NSMenuItem(title: "Refresh Now", action: #selector(refreshNow), keyEquivalent: "r")
        refreshItem.target = self
        menu.addItem(refreshItem)
        menu.addItem(.separator())

        let iconHeader = NSMenuItem(title: "Menu Bar Icon", action: nil, keyEquivalent: "")
        iconHeader.isEnabled = false
        menu.addItem(iconHeader)

        for mode in MenuBarIconMode.allCases {
            let item = NSMenuItem(title: mode.title, action: #selector(selectIconMode(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = mode.rawValue
            item.state = model.preferences.iconMode == mode ? .on : .off
            menu.addItem(item)
        }
        if model.preferences.iconMode.isDualMode, !model.snapshot.accounts.isEmpty {
            menu.addItem(dualSeatSubmenuItem(title: "Left Slot", slot: 0))
            menu.addItem(dualSeatSubmenuItem(title: "Right Slot", slot: 1))
        }
        menu.addItem(.separator())

        let displayItem = NSMenuItem(title: "Show Remaining %", action: #selector(toggleDisplayMode), keyEquivalent: "")
        displayItem.target = self
        displayItem.state = model.preferences.displayMode == .remaining ? .on : .off
        menu.addItem(displayItem)

        let colorItem = NSMenuItem(title: "Semantic Colors", action: #selector(toggleSemanticColors), keyEquivalent: "")
        colorItem.target = self
        colorItem.state = model.preferences.useSemanticColors ? .on : .off
        menu.addItem(colorItem)

        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Headroom", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        statusItem.menu = menu
        statusItem.button?.performClick(nil)
        statusItem.menu = nil
    }

    @objc private func refreshNow() {
        model.refresh(forceLive: true)
    }

    @objc private func selectIconMode(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String, let mode = MenuBarIconMode(rawValue: raw) else { return }
        model.preferences.iconMode = mode
    }

    @objc private func toggleSemanticColors() {
        model.preferences.useSemanticColors.toggle()
    }

    @objc private func toggleDisplayMode() {
        model.preferences.displayMode = model.preferences.displayMode == .used ? .remaining : .used
    }

    @objc private func selectDualSeat(_ sender: NSMenuItem) {
        guard let pair = sender.representedObject as? (Int, String?) else { return }
        model.preferences.setDualSeatID(pair.1, at: pair.0)
    }

    private func dualSeatSubmenuItem(title: String, slot: Int) -> NSMenuItem {
        let parent = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        let submenu = NSMenu()
        let selected = model.preferences.dualSeatID(at: slot)

        let autoItem = NSMenuItem(
            title: slot == 0 ? "Auto (1st)" : "Auto (2nd)",
            action: #selector(selectDualSeat(_:)),
            keyEquivalent: ""
        )
        autoItem.target = self
        autoItem.representedObject = (slot, nil as String?)
        autoItem.state = selected == nil ? .on : .off
        submenu.addItem(autoItem)
        submenu.addItem(.separator())

        for account in model.snapshot.accounts {
            let item = NSMenuItem(title: account.name, action: #selector(selectDualSeat(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = (slot, account.id as String?)
            item.state = selected == account.id ? .on : .off
            submenu.addItem(item)
        }
        parent.submenu = submenu
        return parent
    }

    private func desiredHeight(on screen: NSScreen?) -> CGFloat {
        let visible = (screen ?? NSScreen.main)?.visibleFrame.height ?? 900
        let speedRows = model.visibleSpeedModels
        let expandedHasContext = model.expandedSpeedModelID.flatMap { id in
            speedRows.first(where: { $0.id == id })
        }?.contextTtft.isEmpty == false
        return Metrics.panelHeight(
            seatCount: model.snapshot.accounts.count,
            groupCount: model.snapshot.vendorRunCount,
            showingSettings: model.showingSettings,
            speedRowCount: speedRows.count,
            expandedSpeedDailyRows: model.expandedSpeedDailyRowCount,
            expandedSpeedHasContext: expandedHasContext,
            maxHeight: visible * Metrics.maxHeightFraction
        )
    }

    private func anchorRect() -> NSRect? {
        guard let button = statusItem.button, let window = button.window else { return nil }
        return window.convertToScreen(button.convert(button.bounds, to: nil))
    }

    private func isInsidePanelOrStatusItem(_ point: NSPoint) -> Bool {
        if let statusFrame = statusItem.button?.window?.frame, statusFrame.contains(point) { return true }
        if let anchor = anchorRect(), anchor.contains(point) { return true }
        return panel.isVisible && panel.frame.contains(point)
    }

    private func installOutsideClickMonitor() {
        guard outsideClickMonitor == nil else { return }
        outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(
            matching: [.leftMouseDown, .rightMouseDown, .otherMouseDown]
        ) { [weak self] _ in
            let point = NSEvent.mouseLocation
            Task { @MainActor in
                guard let self, !self.isInsidePanelOrStatusItem(point) else { return }
                self.close()
            }
        }
        activationObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
        ) { [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            guard app?.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return }
            Task { @MainActor in self?.close() }
        }
    }

    private func removeOutsideClickMonitor() {
        if let monitor = outsideClickMonitor {
            NSEvent.removeMonitor(monitor)
            outsideClickMonitor = nil
        }
        if let observer = activationObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(observer)
            activationObserver = nil
        }
    }

    private func updateIcon() {
        let img = MenuBarIconRenderer.render(snapshot: model.snapshot, preferences: model.preferences)
        img.accessibilityDescription = "Headroom subscription usage"
        statusItem.button?.image = img
        let prefix = model.isStale ? "Headroom (stale)" : "Headroom"
        if model.preferences.iconMode.isDualMode {
            let accounts = model.snapshot.resolvedDualSlots(preferredIDs: model.preferences.dualSeatIDs).map(\.account)
            if !accounts.isEmpty {
                let mode = model.preferences.displayMode
                let parts = accounts.map { account -> String in
                    guard let used = account.primaryUsedPercent else {
                        return "\(account.name) no data"
                    }
                    let shown = Int(mode.displayPercent(fromUsed: used).rounded())
                    return "\(account.name) \(shown)% \(mode.shortLabel)"
                }
                statusItem.button?.toolTip = "\(prefix) · " + parts.joined(separator: " · ")
            } else {
                statusItem.button?.toolTip = prefix
            }
        } else if let best = model.snapshot.bestAccount, !model.isStale {
            statusItem.button?.toolTip = "Headroom · Best: \(best.name) (\(best.badgeText))"
        } else if let best = model.snapshot.bestAccount {
            statusItem.button?.toolTip = "Headroom (stale) · Last best: \(best.name) (\(best.badgeText))"
        } else {
            statusItem.button?.toolTip = prefix
        }
    }

    private func trackObservation() {
        withObservationTracking {
            _ = model.snapshot
            _ = model.isStale
            _ = model.lastError
            _ = model.speedSnapshot
            _ = model.speedExpanded
            _ = model.speedSortOrder
            _ = model.expandedSpeedModelID
            _ = model.preferences
            _ = model.showingSettings
        } onChange: { [weak self] in
            Task { @MainActor in
                guard let self else { return }
                self.updateIcon()
                if self.model.isOpen {
                    self.panel.resize(to: self.desiredHeight(on: self.panel.screen))
                }
                self.trackObservation()
            }
        }
    }
}
