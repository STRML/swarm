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

@MainActor
@Observable
public final class HeadroomModel {
    public static let collapsedSpeedLimit = 6
    /// Plain re-reads after a busy `--refresh`: past thebees' 12 s meter deadline, then give up.
    public static let defaultBusyRecheckDelays: [Duration] = [.seconds(3), .seconds(13)]

    static let busyInProgressReason = "Refresh in progress elsewhere"
    static let busyGaveUpReason = "Refresh in progress elsewhere — showing cached data"
    static let lastGoodReason = "Showing the last good reading"

    public private(set) var snapshot: HeadroomSnapshot = .empty
    public private(set) var speedSnapshot: SpeedSnapshot?
    public private(set) var isOpen = false
    public private(set) var isRefreshing = false
    public private(set) var isRefreshingSpeed = false
    public private(set) var focusedSeatID: String?
    public private(set) var copiedBanner: String?
    public private(set) var lastError: ThebeesClientError?
    public private(set) var staleReason: String?
    public private(set) var usedFallbackEnvironment = false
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
            if preferences.thebeesPath != oldValue.thebeesPath {
                refreshTask?.cancel()
                refreshTask = nil
                refresh(forceLive: false)
            }
        }
    }

    @ObservationIgnored public var onPanelEvent: (@MainActor (PanelLifecycleEvent) -> Void)?
    @ObservationIgnored public var onCopyCommand: (@MainActor (String) -> Void)?

    @ObservationIgnored private let client: any QuotaClient
    @ObservationIgnored private let speed: any SpeedEnvironment
    @ObservationIgnored private let store: any PreferencesStore
    @ObservationIgnored private let clock: @Sendable () -> TimeInterval
    @ObservationIgnored private let busyRecheckDelays: [Duration]
    @ObservationIgnored private var refreshTask: Task<Void, Never>?
    @ObservationIgnored private var refreshTaskIsForced = false
    @ObservationIgnored private var refreshGeneration = 0
    /// When each busy account's cached reading was taken, per the busy `--refresh` response itself.
    /// A `nil` value means that account had no reading at all yet.
    @ObservationIgnored private var busyReadingAt: [String: TimeInterval?] = [:]
    @ObservationIgnored private var busyRechecksExhausted = false
    @ObservationIgnored private(set) var busyRecheckTask: Task<Void, Never>?
    @ObservationIgnored private var speedTask: Task<Void, Never>?
    @ObservationIgnored private var backgroundTask: Task<Void, Never>?
    @ObservationIgnored private var bannerTask: Task<Void, Never>?
    @ObservationIgnored private var lastSpeedSyncAt: TimeInterval = 0
    @ObservationIgnored private let speedSyncTTL: TimeInterval = 300

    public init(
        client: any QuotaClient,
        speed: any SpeedEnvironment,
        store: any PreferencesStore = UserDefaultsPreferencesStore(),
        busyRecheckDelays: [Duration] = HeadroomModel.defaultBusyRecheckDelays,
        clock: @escaping @Sendable () -> TimeInterval = { Date().timeIntervalSince1970 }
    ) {
        self.client = client
        self.speed = speed
        self.store = store
        self.busyRecheckDelays = busyRecheckDelays
        self.clock = clock
        self.preferences = store.load()
    }

    public var now: TimeInterval {
        clock()
    }

    public var isStale: Bool {
        staleReason != nil
    }

    /// The one line to show when something is wrong: the error if any, else why the data is stale.
    public var bannerText: String? {
        lastError?.message ?? staleReason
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

    public var subtitleLine: String {
        if let best = snapshot.bestAccount {
            guard let score = best.score.map(UsageFormatting.roundedInt) else {
                return "Spend \(best.name) next"
            }
            if score > 0 { return "Spend \(best.name) next · ~\(score)% would go unused at reset" }
            if score < 0 { return "Spend \(best.name) next · \(abs(score))% ahead of pace" }
            return "Spend \(best.name) next · right on pace"
        }
        if snapshot.accounts.isEmpty {
            return isRefreshing ? "Asking thebees for usage…" : "No metered accounts · run thebees init"
        }
        if snapshot.needsSetup {
            return "No readings yet · run thebees init"
        }
        return "Every account is throttled, reserved, or blocked"
    }

    public func thebeesConfigURL() async -> URL {
        await client.configFileURL()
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

    // MARK: - Quota refresh

    /// A plain refresh joins whatever is running. A forced one replaces a plain refresh and joins a forced one.
    @discardableResult
    public func refresh(forceLive: Bool) -> Task<Void, Never> {
        if let running = refreshTask, refreshTaskIsForced || !forceLive {
            return running
        }
        refreshTask?.cancel()
        if forceLive {
            refreshSpeed(forceSync: true)
            busyRecheckTask?.cancel()
            busyRecheckTask = nil
        }
        refreshGeneration += 1
        let generation = refreshGeneration
        refreshTaskIsForced = forceLive
        isRefreshing = true
        let client = client
        let thebeesPath = preferences.thebeesPath
        let task = Task { [weak self] in
            let fetch = await client.fetch(forceLive: forceLive, thebeesPath: thebeesPath)
            guard let self, self.refreshGeneration == generation else { return }
            self.refreshTask = nil
            self.isRefreshing = false
            self.apply(fetch, forced: forceLive)
        }
        refreshTask = task
        return task
    }

    private func apply(_ fetch: QuotaFetch, forced: Bool) {
        usedFallbackEnvironment = fetch.usedFallbackEnvironment
        switch fetch.result {
        case let .failure(error):
            lastError = error
        case let .success(envelope):
            lastError = nil
            let oldRows = snapshot.accounts.count
            let oldRuns = snapshot.vendorRunCount
            snapshot = HeadroomSnapshot(envelope: envelope)
            if forced {
                trackBusyAccounts(in: envelope)
            } else {
                clearBusyAccountsThatAdvanced(in: envelope)
            }
            if isOpen && (snapshot.accounts.count != oldRows || snapshot.vendorRunCount != oldRuns) {
                onPanelEvent?(.sizeChanged)
            }
        }
        updateStaleReason()
    }

    private func updateStaleReason() {
        if !busyReadingAt.isEmpty {
            staleReason = busyRechecksExhausted ? Self.busyGaveUpReason : Self.busyInProgressReason
        } else if lastError != nil, !snapshot.accounts.isEmpty {
            staleReason = Self.lastGoodReason
        } else {
            staleReason = nil
        }
    }

    private static func readingAt(_ account: AccountReading, now: TimeInterval) -> TimeInterval? {
        account.ageSeconds.map { now - $0 }
    }

    /// Fresh only when the reading moved strictly past the one the busy response carried.
    static func hasAdvanced(from busyReadingAt: TimeInterval?, to newReadingAt: TimeInterval?) -> Bool {
        guard let newReadingAt else { return false }
        guard let busyReadingAt else { return true }
        return newReadingAt > busyReadingAt + 0.01
    }

    private func trackBusyAccounts(in envelope: HeadroomEnvelope) {
        busyRechecksExhausted = false
        busyReadingAt = Dictionary(
            envelope.accounts.filter(\.busy).map { ($0.id, Self.readingAt($0, now: envelope.now)) },
            uniquingKeysWith: { first, _ in first }
        )
        guard !busyReadingAt.isEmpty else { return }
        let checkpoints = busyRecheckDelays
        busyRecheckTask = Task { [weak self] in
            let start = ContinuousClock.now
            for checkpoint in checkpoints {
                try? await Task.sleep(until: start + checkpoint)
                guard !Task.isCancelled, let self, !self.busyReadingAt.isEmpty else { return }
                await self.refresh(forceLive: false).value
            }
            guard !Task.isCancelled, let self, !self.busyReadingAt.isEmpty else { return }
            self.busyRechecksExhausted = true
            self.updateStaleReason()
        }
    }

    private func clearBusyAccountsThatAdvanced(in envelope: HeadroomEnvelope) {
        guard !busyReadingAt.isEmpty else { return }
        let byID = Dictionary(envelope.accounts.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let everyAccountAdvanced = busyReadingAt.allSatisfy { id, baseline in
            guard let account = byID[id] else { return true }
            return Self.hasAdvanced(from: baseline, to: Self.readingAt(account, now: envelope.now))
        }
        guard everyAccountAdvanced else { return }
        busyReadingAt = [:]
        busyRecheckTask?.cancel()
        busyRecheckTask = nil
    }

    // MARK: - Speed refresh

    @discardableResult
    public func refreshSpeed(forceSync: Bool) -> Task<Void, Never> {
        speedTask?.cancel()
        guard speed.isSpeedToolAvailable() else {
            let hadSpeed = hasSpeedData
            speedSnapshot = nil
            isRefreshingSpeed = false
            if hadSpeed && isOpen {
                onPanelEvent?(.sizeChanged)
            }
            return Task {}
        }

        isRefreshingSpeed = true
        let speed = speed
        let clock = clock
        let hadSnapshot = speedSnapshot != nil
        let lastSync = lastSpeedSyncAt
        let ttl = speedSyncTTL

        let task = Task { [weak self] in
            if !forceSync && !hadSnapshot {
                if let fast = await speed.collectSpeed(allowSync: false), !Task.isCancelled {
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
            let needsSync = forceSync || (clock() - lastSync >= ttl) || !hadSnapshot
            if needsSync {
                let synced = await speed.collectSpeed(allowSync: true)
                guard !Task.isCancelled else { return }
                await MainActor.run {
                    guard let self else { return }
                    let oldVisible = self.visibleSpeedModels.count
                    if let synced {
                        self.speedSnapshot = synced
                        self.lastSpeedSyncAt = clock()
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

    // MARK: - Copy & Keyboard

    /// Copies the account's launch command. Accounts metered by a custom command have none.
    public func copySeatCommand(_ account: AccountReading) {
        guard let command = account.command else { return }
        onCopyCommand?(command)
        showCopiedBanner("Copied: \(command)")
    }

    public func copyBestSeatCommand() {
        guard let best = snapshot.bestAccount else { return }
        copySeatCommand(best)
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
            if let focusedSeatID, let account = snapshot.accounts.first(where: { $0.id == focusedSeatID }) {
                copySeatCommand(account)
                return true
            }
            copyBestSeatCommand()
            return true
        }
    }

    private func moveFocus(delta: Int) {
        let ordered = snapshot.accounts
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
