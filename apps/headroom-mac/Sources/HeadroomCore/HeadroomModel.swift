import Foundation
import Observation

public enum PanelKey: Equatable, Sendable {
    case escape
    case confirm
    case up
    case down
}

public enum PanelLifecycleEvent: Equatable, Sendable {
    case opened
    case sizeChanged
    case closed
}

public struct ManagedSubscription: Identifiable, Equatable, Sendable {
    public let id: String
    public let name: String
    public let vendor: VendorKind
    public let subtitle: String
    public let isCustom: Bool
    public let isEnabled: Bool
}

@MainActor
@Observable
public final class HeadroomModel {
    public static let collapsedSpeedLimit = 6

    public private(set) var snapshot: HeadroomSnapshot = .empty
    public private(set) var speedSnapshot: SpeedSnapshot?
    public private(set) var config: HeadroomConfig = .default
    public private(set) var allReadings: [SeatReading] = []
    public private(set) var isOpen = false
    public private(set) var isRefreshing = false
    public private(set) var isRefreshingSpeed = false
    public private(set) var focusedSeatID: String?
    public private(set) var copiedBanner: String?
    public var showingSettings = false
    public var speedExpanded = false {
        didSet {
            guard speedExpanded != oldValue else { return }
            if !speedExpanded {
                if let expandedID = expandedSpeedModelID,
                   !visibleSpeedModels.contains(where: { $0.id == expandedID }) {
                    expandedSpeedModelID = nil
                }
            }
            if isOpen { onPanelEvent?(.sizeChanged) }
        }
    }
    public var speedSortOrder: SpeedSortOrder = .decode
    public var expandedSpeedModelID: String? {
        didSet {
            guard expandedSpeedModelID != oldValue else { return }
            if isOpen { onPanelEvent?(.sizeChanged) }
        }
    }
    public var preferences: HeadroomPreferences {
        didSet {
            guard preferences != oldValue else { return }
            store.save(preferences)
            if preferences.refreshCadence != oldValue.refreshCadence {
                rescheduleBackgroundTimer()
            }
        }
    }

    @ObservationIgnored public var onPanelEvent: (@MainActor (PanelLifecycleEvent) -> Void)?
    @ObservationIgnored public var onCopyCommand: (@MainActor (String) -> Void)?

    @ObservationIgnored private let environment: any QuotaEnvironment
    @ObservationIgnored private let store: any PreferencesStore
    @ObservationIgnored private var refreshTask: Task<Void, Never>?
    @ObservationIgnored private var speedTask: Task<Void, Never>?
    @ObservationIgnored private var backgroundTask: Task<Void, Never>?
    @ObservationIgnored private var bannerTask: Task<Void, Never>?
    @ObservationIgnored private var lastSpeedSyncAt: TimeInterval = 0
    @ObservationIgnored private let speedSyncTTL: TimeInterval = 300

    public init(
        environment: any QuotaEnvironment,
        store: any PreferencesStore = UserDefaultsPreferencesStore()
    ) {
        self.environment = environment
        self.store = store
        self.preferences = store.load()
        self.config = environment.loadConfig()
    }

    public var configFileURL: URL {
        environment.configFileURL()
    }

    public var now: TimeInterval {
        environment.now()
    }

    public var hasSpeedData: Bool {
        speedSnapshot?.isAvailable == true
    }

    public var canExpandSpeed: Bool {
        (speedSnapshot?.models.count ?? 0) > Self.collapsedSpeedLimit
    }

    public var visibleSpeedModels: [ModelSpeedSummary] {
        guard let speedSnapshot else { return [] }
        return speedExpanded
            ? speedSnapshot.sortedModels(by: speedSortOrder)
            : speedSnapshot.topModels(limit: Self.collapsedSpeedLimit)
    }

    public var expandedSpeedDailyRowCount: Int {
        guard let id = expandedSpeedModelID,
              let model = visibleSpeedModels.first(where: { $0.id == id }) else {
            return 0
        }
        return min(model.daily.count, 7)
    }

    public func toggleSpeedModelDetail(_ id: String) {
        expandedSpeedModelID = (expandedSpeedModelID == id) ? nil : id
    }

    /// Seat groups ordered by vendor for the Compact Matrix view.
    public var vendorGroups: [(vendor: VendorKind, seats: [ScoredSeat])] {
        VendorKind.allCases.compactMap { vendor in
            let list = snapshot.seats.filter { $0.reading.vendor == vendor }
            return list.isEmpty ? nil : (vendor, list)
        }
    }

    /// Unified list of discovered + custom + disabled subscriptions for the Settings manager.
    public var managedSubscriptions: [ManagedSubscription] {
        let customIDs = Set(config.subscriptions.map(\.id))
        var byID: [String: ManagedSubscription] = [:]

        for reading in allReadings {
            byID[reading.id] = ManagedSubscription(
                id: reading.id,
                name: config.seats[reading.id]?.label ?? reading.name,
                vendor: reading.vendor,
                subtitle: config.seats[reading.id]?.subtitle ?? reading.subtitle,
                isCustom: customIDs.contains(reading.id),
                isEnabled: !config.isDisabled(reading.id)
            )
        }

        for sub in config.subscriptions where byID[sub.id] == nil {
            byID[sub.id] = ManagedSubscription(
                id: sub.id,
                name: sub.label ?? sub.id,
                vendor: sub.vendor,
                subtitle: sub.subtitle ?? sub.vendor.displayName,
                isCustom: true,
                isEnabled: !config.isDisabled(sub.id)
            )
        }

        return byID.values.sorted { a, b in
            if a.vendor.sortOrder != b.vendor.sortOrder {
                return a.vendor.sortOrder < b.vendor.sortOrder
            }
            return a.id.localizedStandardCompare(b.id) == .orderedAscending
        }
    }

    public var subtitleLine: String {
        if let best = snapshot.bestSeat {
            switch best.score {
            case let .available(effective, raw):
                let rawRounded = Int(raw.rounded())
                let hasPolicyShift = abs(effective - raw) >= 0.5 && !best.inlineNote.isEmpty
                if hasPolicyShift {
                    let paceText: String
                    if rawRounded > 0 {
                        paceText = "~\(rawRounded)% unused at reset"
                    } else if rawRounded < 0 {
                        paceText = "\(abs(rawRounded))% ahead of pace"
                    } else {
                        paceText = "right on pace"
                    }
                    return "Spend \(best.reading.name) next · \(paceText) (\(best.inlineNote))"
                }
                if rawRounded > 0 {
                    return "Spend \(best.reading.name) next · ~\(rawRounded)% would go unused at reset"
                }
                if rawRounded < 0 {
                    return "Spend \(best.reading.name) next · \(abs(rawRounded))% ahead of pace"
                }
                return "Spend \(best.reading.name) next · right on pace"
            default:
                return "Spend \(best.reading.name) next"
            }
        }
        if snapshot.seats.isEmpty {
            return isRefreshing ? "Reading local subscription caches…" : "No active subscriptions"
        }
        return "All seats throttled or reserved"
    }

    public func start() {
        refresh(forceLive: false)
        refreshSpeed(forceSync: false)
        rescheduleBackgroundTimer()
    }

    public func open() {
        guard !isOpen else { return }
        isOpen = true
        showingSettings = false
        focusedSeatID = nil
        onPanelEvent?(.opened)
        refresh(forceLive: false)
        refreshSpeed(forceSync: false)
    }

    public func close() {
        guard isOpen else { return }
        isOpen = false
        showingSettings = false
        speedExpanded = false
        expandedSpeedModelID = nil
        focusedSeatID = nil
        onPanelEvent?(.closed)
    }

    @discardableResult
    public func refresh(forceLive: Bool) -> Task<Void, Never> {
        if forceLive {
            refreshSpeed(forceSync: true)
        }
        refreshTask?.cancel()
        isRefreshing = true
        let env = environment
        let task = Task { [weak self] in
            let readings = await env.collect(forceLive: forceLive)
            guard !Task.isCancelled else { return }
            let cfg = env.loadConfig()
            let next = HeadroomScorer.score(readings: readings, config: cfg, now: env.now())
            await MainActor.run {
                guard let self else { return }
                let oldCount = self.snapshot.seats.count
                let oldGroups = self.vendorGroups.count
                self.config = cfg
                self.allReadings = readings
                self.snapshot = next
                self.isRefreshing = false
                if self.isOpen && (next.seats.count != oldCount || self.vendorGroups.count != oldGroups) {
                    self.onPanelEvent?(.sizeChanged)
                }
            }
        }
        refreshTask = task
        return task
    }

    @discardableResult
    public func refreshSpeed(forceSync: Bool) -> Task<Void, Never> {
        speedTask?.cancel()
        guard environment.isSpeedToolAvailable() else {
            let hadSpeed = hasSpeedData
            speedSnapshot = nil
            isRefreshingSpeed = false
            if hadSpeed && isOpen {
                onPanelEvent?(.sizeChanged)
            }
            return Task {}
        }

        isRefreshingSpeed = true
        let env = environment
        let hadSnapshot = speedSnapshot != nil
        let lastSync = lastSpeedSyncAt
        let ttl = speedSyncTTL

        let task = Task { [weak self] in
            if !forceSync && !hadSnapshot {
                if let fast = await env.collectSpeed(allowSync: false), !Task.isCancelled {
                    await MainActor.run {
                        guard let self else { return }
                        let oldVisible = self.visibleSpeedModels.count
                        self.speedSnapshot = fast
                        if self.isOpen && self.visibleSpeedModels.count != oldVisible {
                            self.onPanelEvent?(.sizeChanged)
                        }
                    }
                }
            }

            guard !Task.isCancelled else { return }
            let needsSync = forceSync || (env.now() - lastSync >= ttl) || !hadSnapshot
            if needsSync {
                let synced = await env.collectSpeed(allowSync: true)
                guard !Task.isCancelled else { return }
                await MainActor.run {
                    guard let self else { return }
                    let oldVisible = self.visibleSpeedModels.count
                    if let synced {
                        self.speedSnapshot = synced
                        self.lastSpeedSyncAt = env.now()
                    }
                    self.isRefreshingSpeed = false
                    if self.isOpen && self.visibleSpeedModels.count != oldVisible {
                        self.onPanelEvent?(.sizeChanged)
                    }
                }
            } else {
                await MainActor.run {
                    self?.isRefreshingSpeed = false
                }
            }
        }
        speedTask = task
        return task
    }

    // MARK: - Subscription Config Mutations

    public func setAutoDiscover(_ enabled: Bool) {
        config.autoDiscover = enabled
        persistConfigAndRescore(shouldRefresh: true)
    }

    public func setSubscriptionEnabled(_ id: String, enabled: Bool) {
        config.setSeatEnabled(id, enabled: enabled)
        persistConfigAndRescore(shouldRefresh: enabled)
    }

    public func addSubscription(_ entry: SubscriptionEntry) {
        config.addSubscription(entry)
        persistConfigAndRescore(shouldRefresh: true)
    }

    public func removeSubscription(id: String) {
        config.removeSubscription(id: id)
        persistConfigAndRescore(shouldRefresh: true)
    }

    private func persistConfigAndRescore(shouldRefresh: Bool) {
        try? environment.saveConfig(config)
        let oldCount = snapshot.seats.count
        let oldGroups = vendorGroups.count
        snapshot = HeadroomScorer.score(readings: allReadings, config: config, now: environment.now())
        if isOpen && (snapshot.seats.count != oldCount || vendorGroups.count != oldGroups) {
            onPanelEvent?(.sizeChanged)
        }
        if shouldRefresh {
            refresh(forceLive: false)
        }
    }

    // MARK: - Copy & Keyboard

    public func copySeatCommand(_ seat: ScoredSeat) {
        onCopyCommand?(seat.reading.command)
        showCopiedBanner("Copied: \(seat.reading.command)")
    }

    public func copyBestSeatCommand() {
        guard let seat = snapshot.bestSeat ?? snapshot.seats.first else { return }
        copySeatCommand(seat)
    }

    public func handleKey(_ key: PanelKey) -> Bool {
        switch key {
        case .escape:
            if showingSettings {
                showingSettings = false
                return true
            }
            close()
            return true
        case .up:
            guard !showingSettings else { return false }
            moveFocus(delta: -1)
            return true
        case .down:
            guard !showingSettings else { return false }
            moveFocus(delta: 1)
            return true
        case .confirm:
            guard !showingSettings else { return false }
            if let focusedSeatID, let seat = snapshot.seats.first(where: { $0.id == focusedSeatID }) {
                copySeatCommand(seat)
                return true
            }
            copyBestSeatCommand()
            return true
        }
    }

    private func moveFocus(delta: Int) {
        let ordered = vendorGroups.flatMap(\.seats)
        guard !ordered.isEmpty else { return }
        guard let current = focusedSeatID,
              let idx = ordered.firstIndex(where: { $0.id == current }) else {
            focusedSeatID = delta > 0 ? ordered.first?.id : ordered.last?.id
            return
        }
        let nextIdx = (idx + delta + ordered.count) % ordered.count
        focusedSeatID = ordered[nextIdx].id
    }

    private func showCopiedBanner(_ message: String) {
        bannerTask?.cancel()
        copiedBanner = message
        bannerTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(1.8))
            guard !Task.isCancelled else { return }
            self?.copiedBanner = nil
        }
    }

    private func rescheduleBackgroundTimer() {
        backgroundTask?.cancel()
        backgroundTask = nil
        let seconds = preferences.refreshCadence.rawValue
        guard seconds > 0 else { return }
        backgroundTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(seconds))
                guard !Task.isCancelled else { return }
                self?.refresh(forceLive: false)
                self?.refreshSpeed(forceSync: false)
            }
        }
    }
}
