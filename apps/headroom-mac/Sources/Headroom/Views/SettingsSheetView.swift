import AppKit
import HeadroomCore
import ServiceManagement
import SwiftUI

private enum SettingsTab: String, CaseIterable, Identifiable {
    case display = "Display"
    case subscriptions = "Subscriptions"
    var id: String { rawValue }
}

struct SettingsSheetView: View {
    let model: HeadroomModel
    @State private var tab: SettingsTab = .display
    @State private var launchAtLogin = SMAppService.mainApp.status == .enabled

    // Add Subscription form state
    @State private var newVendor: VendorKind = .claude
    @State private var newID = ""
    @State private var newPath = ""

    var body: some View {
        ZStack {
            Rectangle()
                .fill(.regularMaterial)
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    Picker("", selection: $tab) {
                        ForEach(SettingsTab.allCases) { t in
                            Text(t.rawValue).tag(t)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .controlSize(.small)
                    .frame(width: 210)

                    Spacer()

                    Button("Done") {
                        model.showingSettings = false
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .focusEffectDisabled()
                }

                if tab == .display {
                    displayTab
                } else {
                    subscriptionsTab
                }
            }
            .padding(14)
        }
    }

    // MARK: - Display Tab

    private var displayTab: some View {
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

                HStack {
                    Toggle("Launch at login", isOn: launchBinding)
                        .toggleStyle(.switch)
                        .controlSize(.small)
                        .font(.system(size: 12))
                    Spacer()
                    Button("Edit JSON…") {
                        openConfigFile()
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                }
            }
        }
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
        let availableSeats = model.snapshot.seats
        let hasSelected = selectedID.isEmpty || availableSeats.contains(where: { $0.id == selectedID })

        return HStack(spacing: 6) {
            Text(title)
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.secondary)
                .frame(width: 32, alignment: .leading)
            Picker("", selection: dualSeatBinding(slot: slot)) {
                Text(slot == 0 ? "Auto (1st)" : "Auto (2nd)").tag("")
                if !hasSelected {
                    Text(selectedID).tag(selectedID)
                }
                ForEach(availableSeats) { seat in
                    Text(seat.reading.name).tag(seat.id)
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

    // MARK: - Subscriptions Tab

    private var subscriptionsTab: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Toggle("Auto-discover local CLIs", isOn: autoDiscoverBinding)
                    .toggleStyle(.switch)
                    .controlSize(.small)
                    .font(.system(size: 11.5))
                Spacer()
                Button("Edit JSON…") {
                    openConfigFile()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            ScrollView {
                VStack(spacing: 4) {
                    if model.managedSubscriptions.isEmpty {
                        Text("No subscriptions configured yet.")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.vertical, 8)
                    } else {
                        ForEach(model.managedSubscriptions) { sub in
                            subscriptionRow(sub)
                        }
                    }
                }
            }
            .frame(maxHeight: .infinity)

            Divider()

            addSubscriptionForm
        }
    }

    private func subscriptionRow(_ sub: ManagedSubscription) -> some View {
        HStack(spacing: 8) {
            Toggle("", isOn: Binding(
                get: { sub.isEnabled },
                set: { model.setSubscriptionEnabled(sub.id, enabled: $0) }
            ))
            .labelsHidden()
            .toggleStyle(.checkbox)
            .controlSize(.small)

            VStack(alignment: .leading, spacing: 1) {
                HStack(spacing: 5) {
                    Text(sub.name)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(sub.isEnabled ? .primary : .secondary)
                        .lineLimit(1)
                    if sub.isCustom {
                        Text("custom")
                            .font(.system(size: 8.5, weight: .semibold))
                            .foregroundStyle(Color.accentColor)
                            .padding(.horizontal, 4)
                            .padding(.vertical, 1)
                            .background(Capsule().fill(Color.accentColor.opacity(0.14)))
                    }
                }
                Text("\(sub.vendor.displayName) · \(sub.subtitle)")
                    .font(.system(size: 9.5))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }

            Spacer(minLength: 4)

            if sub.isCustom {
                Button {
                    model.removeSubscription(id: sub.id)
                } label: {
                    Image(systemName: "trash")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .frame(width: 22, height: 22)
                }
                .buttonStyle(.plain)
                .help("Remove \(sub.name)")
                .accessibilityLabel("Remove \(sub.name)")
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.04)))
    }

    private var addSubscriptionForm: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("ADD SUBSCRIPTION")
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundStyle(.tertiary)

            HStack(spacing: 6) {
                Picker("", selection: $newVendor) {
                    ForEach(VendorKind.allCases, id: \.self) { vendor in
                        Text(vendor.displayName).tag(vendor)
                    }
                }
                .labelsHidden()
                .pickerStyle(.menu)
                .controlSize(.small)
                .frame(width: 108)

                TextField(idPlaceholder, text: $newID)
                    .textFieldStyle(.roundedBorder)
                    .controlSize(.small)
                    .onSubmit(submitNewSubscription)
            }

            HStack(spacing: 6) {
                TextField(pathPlaceholder, text: $newPath)
                    .textFieldStyle(.roundedBorder)
                    .controlSize(.small)
                    .onSubmit(submitNewSubscription)

                Button("Add", action: submitNewSubscription)
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .disabled(newID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
    }

    private var idPlaceholder: String {
        switch newVendor {
        case .claude: "ID (e.g. claude-work)"
        case .codex: "ID (e.g. codex-work)"
        case .antigravity: "ID (e.g. agy-work)"
        }
    }

    private var pathPlaceholder: String {
        switch newVendor {
        case .claude: "Config dir (optional, e.g. ~/.claude-work)"
        case .codex: "CODEX_HOME dir (optional, e.g. ~/.codex-work)"
        case .antigravity: "Binary path (optional, e.g. ~/.local/bin/agy-work)"
        }
    }

    private func submitNewSubscription() {
        let trimmedID = newID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedID.isEmpty else { return }
        let trimmedPath = newPath.trimmingCharacters(in: .whitespacesAndNewlines)
        let entry: SubscriptionEntry
        switch newVendor {
        case .claude, .codex:
            entry = SubscriptionEntry(
                id: trimmedID,
                vendor: newVendor,
                configDir: trimmedPath.isEmpty ? nil : trimmedPath
            )
        case .antigravity:
            entry = SubscriptionEntry(
                id: trimmedID,
                vendor: .antigravity,
                binary: trimmedPath.isEmpty ? nil : trimmedPath
            )
        }
        model.addSubscription(entry)
        newID = ""
        newPath = ""
    }

    // MARK: - Helpers & Bindings

    private func iconModeRow(_ mode: MenuBarIconMode) -> some View {
        let selected = model.preferences.iconMode == mode
        let previewPrefs = HeadroomPreferences(
            iconMode: mode,
            useSemanticColors: model.preferences.useSemanticColors,
            refreshCadence: model.preferences.refreshCadence,
            displayMode: model.preferences.displayMode,
            dualSeatIDs: model.preferences.dualSeatIDs,
            dualSeatTitles: model.preferences.dualSeatTitles
        )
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

    private var autoDiscoverBinding: Binding<Bool> {
        Binding(
            get: { model.config.autoDiscover },
            set: { model.setAutoDiscover($0) }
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
                    launchAtLogin = SMAppService.mainApp.status == .enabled
                } catch {
                    launchAtLogin = SMAppService.mainApp.status == .enabled
                }
            }
        )
    }

    private func openConfigFile() {
        let url = model.configFileURL
        if !FileManager.default.fileExists(atPath: url.path) {
            try? model.config.save(to: url)
        }
        NSWorkspace.shared.open(url)
    }
}
