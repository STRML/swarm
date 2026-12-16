import AppKit
import HeadroomCore
import ServiceManagement
import SwiftUI

struct SettingsSheetView: View {
    let model: HeadroomModel
    @State private var launchAtLogin = SMAppService.mainApp.status == .enabled
    @State private var thebeesPathDraft = ""
    @State private var configNotice: String?
    @State private var launchAtLoginError: String?

    var body: some View {
        ZStack {
            Rectangle()
                .fill(.regularMaterial)
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    Text("Settings")
                        .font(.system(size: 13, weight: .semibold))

                    Spacer()

                    Button("Done") {
                        model.showingSettings = false
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .focusEffectDisabled()
                }

                displaySettings
            }
            .padding(14)
        }
        .onAppear { thebeesPathDraft = model.preferences.thebeesPath }
    }

    private var displaySettings: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("ALWAYS-ON MENU BAR ICON")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundStyle(.tertiary)
                    ForEach(MenuBarIconMode.allCases) { mode in
                        iconModeRow(mode)
                        if mode.isDualMode && model.preferences.iconMode == mode {
                            dualSeatPickers
                        }
                    }
                }

                Divider()

                HStack {
                    Text("Usage display")
                        .font(.system(size: 12))
                    Spacer()
                    Picker("", selection: displayModeBinding) {
                        ForEach(UsageDisplayMode.allCases) { mode in
                            Text(mode.title).tag(mode)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .controlSize(.small)
                    .frame(width: 136)
                }

                HStack {
                    Toggle("Semantic colors in menu bar", isOn: semanticBinding)
                        .toggleStyle(.switch)
                        .controlSize(.small)
                        .font(.system(size: 12))
                }

                HStack {
                    Text("Background refresh")
                        .font(.system(size: 12))
                    Spacer()
                    Picker("", selection: cadenceBinding) {
                        ForEach(RefreshCadence.allCases) { cadence in
                            Text(cadence.label).tag(cadence)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.menu)
                    .controlSize(.small)
                    .frame(width: 116)
                }

                VStack(alignment: .leading, spacing: 3) {
                    Toggle("Launch at login", isOn: launchBinding)
                        .toggleStyle(.switch)
                        .controlSize(.small)
                        .font(.system(size: 12))
                    if let launchAtLoginError {
                        notice(launchAtLoginError)
                    }
                }

                Divider()

                thebeesSection
            }
        }
    }

    /// Accounts, reserves, and scoring all live in thebees' own config; this app only finds the binary.
    private var thebeesSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("THEBEES")
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundStyle(.tertiary)
            HStack(spacing: 6) {
                TextField("thebees binary (empty: find on PATH)", text: $thebeesPathDraft)
                    .textFieldStyle(.roundedBorder)
                    .controlSize(.small)
                    .onSubmit(commitThebeesPath)
                    .help("Path to the thebees binary, e.g. ~/.local/bin/thebees. Leave empty to use your login shell's PATH.")
                Button("Apply", action: commitThebeesPath)
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(thebeesPathDraft == model.preferences.thebeesPath)
            }
            HStack(spacing: 8) {
                Button("Open thebees config…", action: openThebeesConfig)
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                if let configNotice {
                    notice(configNotice)
                }
            }
        }
    }

    private func notice(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 10))
            .foregroundStyle(.secondary)
            .lineLimit(2)
            .help(text)
    }

    private var dualSeatPickers: some View {
        VStack(alignment: .leading, spacing: 6) {
            dualSeatSlotRow(title: "Left", slot: 0)
            dualSeatSlotRow(title: "Right", slot: 1)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.04)))
    }

    private func dualSeatSlotRow(title: String, slot: Int) -> some View {
        let selectedID = model.preferences.dualSeatID(at: slot) ?? ""
        let availableAccounts = model.snapshot.accounts
        let hasSelected = selectedID.isEmpty || availableAccounts.contains(where: { $0.id == selectedID })

        return HStack(spacing: 6) {
            Text(title)
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.secondary)
                .frame(width: 32, alignment: .leading)
            Picker("", selection: dualSeatBinding(slot: slot)) {
                Text(slot == 0 ? "Auto (1st)" : "Auto (2nd)").tag("")
                if !hasSelected {
                    Text("Unavailable account").tag(selectedID)
                }
                ForEach(availableAccounts) { account in
                    Text(account.name).tag(account.id)
                }
            }
            .labelsHidden()
            .pickerStyle(.menu)
            .controlSize(.small)
            .frame(maxWidth: .infinity)

            TextField("Title (6)", text: dualSeatTitleBinding(slot: slot))
                .textFieldStyle(.roundedBorder)
                .controlSize(.small)
                .frame(width: 82)
                .help("Optional short caption (up to \(HeadroomPreferences.maxDualTitleLength) chars) shown above this slot")
        }
    }

    // MARK: - Helpers & Bindings

    private func commitThebeesPath() {
        model.preferences.thebeesPath = thebeesPathDraft.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func openThebeesConfig() {
        Task {
            let url = await model.thebeesConfigURL()
            let shownPath = (url.path as NSString).abbreviatingWithTildeInPath
            if !FileManager.default.fileExists(atPath: url.path) {
                configNotice = "No config at \(shownPath). Run thebees init in a terminal."
            } else if NSWorkspace.shared.open(url) {
                configNotice = nil
            } else {
                configNotice = "macOS could not open \(shownPath)."
            }
        }
    }

    private func iconModeRow(_ mode: MenuBarIconMode) -> some View {
        let selected = model.preferences.iconMode == mode
        var previewPrefs = model.preferences
        previewPrefs.iconMode = mode
        let preview = MenuBarIconRenderer.render(snapshot: model.snapshot, preferences: previewPrefs)

        return Button {
            model.preferences.iconMode = mode
        } label: {
            HStack(spacing: 8) {
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                    .font(.system(size: 12))
                    .foregroundStyle(selected ? Color.accentColor : Color.secondary)
                VStack(alignment: .leading, spacing: 1) {
                    Text(mode.title)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(.primary)
                    Text(mode.subtitle)
                        .font(.system(size: 9.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 4)
                Image(nsImage: preview)
                    .frame(minWidth: 48, alignment: .trailing)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 3)
                    .background(RoundedRectangle(cornerRadius: 5).fill(Color.primary.opacity(0.08)))
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .background(
                RoundedRectangle(cornerRadius: 6)
                    .fill(selected ? Color.accentColor.opacity(0.14) : Color.primary.opacity(0.03))
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .focusEffectDisabled()
    }

    private var displayModeBinding: Binding<UsageDisplayMode> {
        Binding(
            get: { model.preferences.displayMode },
            set: { model.preferences.displayMode = $0 }
        )
    }

    private func dualSeatBinding(slot: Int) -> Binding<String> {
        Binding(
            get: { model.preferences.dualSeatID(at: slot) ?? "" },
            set: { model.preferences.setDualSeatID($0.isEmpty ? nil : $0, at: slot) }
        )
    }

    private func dualSeatTitleBinding(slot: Int) -> Binding<String> {
        Binding(
            get: { model.preferences.dualSeatTitle(at: slot) },
            set: { model.preferences.setDualSeatTitle($0, at: slot) }
        )
    }

    private var semanticBinding: Binding<Bool> {
        Binding(
            get: { model.preferences.useSemanticColors },
            set: { model.preferences.useSemanticColors = $0 }
        )
    }

    private var cadenceBinding: Binding<RefreshCadence> {
        Binding(
            get: { model.preferences.refreshCadence },
            set: { model.preferences.refreshCadence = $0 }
        )
    }

    private var launchBinding: Binding<Bool> {
        Binding(
            get: { launchAtLogin },
            set: { enabled in
                do {
                    if enabled {
                        try SMAppService.mainApp.register()
                    } else {
                        try SMAppService.mainApp.unregister()
                    }
                    launchAtLoginError = nil
                } catch {
                    launchAtLoginError = "Launch at login was not changed: \(error.localizedDescription)"
                }
                launchAtLogin = SMAppService.mainApp.status == .enabled
            }
        )
    }
}
