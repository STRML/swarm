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

    static func refreshFailedReason(_ accounts: [String]) -> String {
        "Live refresh failed for \(accounts.joined(separator: ", ")) — showing cached data"
    }

    public private(set) var snapshot: HeadroomSnapshot = .empty
    public private(set) var speedSnapshot: SpeedSnapshot?
    public private(set) var isOpen = false
    public private(set) var isRefreshing = false
    /// True only while a forced (`⌘R`) refresh is in flight; an ordinary poll leaves it false.
    public private(set) var isForcedRefreshing = false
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
    @ObservationIgnored private var refreshGeneration = 0
    /// Accounts a forced refresh reported as not fresh, by account id. Each entry leaves only when a
    /// later envelope carries a strictly newer reading for that account.
    @ObservationIgnored private var staleReadings: [String: StaleReading] = [:]
    /// Running while the busy checkpoints are still due; `nil` once they are spent or nothing is busy.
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

    /// The one line to show when something is wrong: the error, why the data is stale, or both.
    public var bannerText: String? {
        guard let error = lastError?.message else { return staleReason }
        return staleReason.map { "\(error) · \($0)" } ?? error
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

    /// The active recommended account, suppressed whenever the snapshot is stale so timed-out or
    /// unverified cached readings are never promoted as the live recommendation.
    public var activeBestAccount: AccountReading? {
        isStale ? nil : snapshot.bestAccount
    }

    public var subtitleLine: String {
        if let best = activeBestAccount {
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
        if isStale {
            return "Cached reading is stale — refresh to update"
        }
        if snapshot.needsSetup {
            return "No readings yet · run thebees init"
        }
        if snapshot.accounts.allSatisfy({ $0.state == .failed }) {
            return "All meters failed — check login or config"
        }
        if snapshot.accounts.contains(where: { $0.state == .failed }) {
            return "Meter failed — check login or config"
        }
        if snapshot.accounts.allSatisfy({ $0.windows.isEmpty && $0.state == .unknown }) {
            return "No readings yet — run a session or refresh"
        }
        return "Every account is throttled, reserved, or blocked"
    }

    /// The config file `thebees` said it read, else the client's own resolution before any report.
    public func thebeesConfigURL() async -> URL {
        if let path = snapshot.configPath, path.hasPrefix("/") {
            return URL(fileURLWithPath: path)
        }
        return await client.configFileURL()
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
        if let running = refreshTask, isForcedRefreshing || !forceLive {
            return running
        }
        refreshTask?.cancel()
        if forceLive {
            refreshSpeed(forceSync: true)
        }
        refreshGeneration += 1
        let generation = refreshGeneration
        isForcedRefreshing = forceLive
        isRefreshing = true
        let client = client
        let thebeesPath = preferences.thebeesPath
        let task = Task { [weak self] in
            let fetch = await client.fetch(forceLive: forceLive, thebeesPath: thebeesPath)
            guard let self, self.refreshGeneration == generation else { return }
            self.refreshTask = nil
            self.isRefreshing = false
            self.isForcedRefreshing = false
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
            reconcileStaleReadings(with: envelope, forced: forced)
            if isOpen && (snapshot.accounts.count != oldRows || snapshot.vendorRunCount != oldRuns) {
                onPanelEvent?(.sizeChanged)
            }
        }
        updateStaleReason()
    }

    // MARK: - Freshness

    private enum StaleCause {
        case busyElsewhere
        case refreshFailed
    }

    /// `readingAt` is when the reading the forced response carried was taken; `nil` means it had none.
    /// When per-seat freshness flags are present on a multi-seat account, `seatBaselines` pins every
    /// affected sibling seat so another seat's newer cache cannot mask an unchanged sibling cache.
    private struct SeatBaseline {
        let cause: StaleCause
        let readingAt: TimeInterval?
    }

    private struct StaleReading {
        let cause: StaleCause
        let readingAt: TimeInterval?
        var seatBaselines: [String: SeatBaseline]

        var effectiveCause: StaleCause {
            if seatBaselines.isEmpty { return cause }
            return seatBaselines.values.contains { $0.cause == .busyElsewhere }
                ? .busyElsewhere
                : .refreshFailed
        }
    }

    /// Names of the accounts on screen whose forced live refresh failed and has not been superseded.
    var refreshFailedAccounts: [String] {
        snapshot.accounts.filter { staleReadings[$0.id]?.effectiveCause == .refreshFailed }.map(\.name)
    }

    private var hasBusyAccountOnScreen: Bool {
        snapshot.accounts.contains { staleReadings[$0.id]?.effectiveCause == .busyElsewhere }
    }

    private var hasBusyReading: Bool {
        staleReadings.values.contains { $0.effectiveCause == .busyElsewhere }
    }

    private func updateStaleReason() {
        staleReason = currentStaleReason
    }

    private var currentStaleReason: String? {
        let failed = refreshFailedAccounts
        if !failed.isEmpty {
            return Self.refreshFailedReason(failed)
        }
        if busyRecheckTask != nil, hasBusyReading {
            return Self.busyInProgressReason
        }
        if hasBusyAccountOnScreen {
            return Self.busyGaveUpReason
        }
        if lastError != nil, !snapshot.accounts.isEmpty {
            return Self.lastGoodReason
        }
        return nil
    }

    private static func readingAt(_ account: AccountReading) -> TimeInterval? {
        account.readingAt
    }

    private static func seatReadingAt(_ seat: SeatScoreSummary) -> TimeInterval? {
        seat.readingAt
    }

    /// Fresh only when the reading moved strictly past the one the busy response carried.
    static func hasAdvanced(from busyReadingAt: TimeInterval?, to newReadingAt: TimeInterval?) -> Bool {
        guard let newReadingAt else { return false }
        guard let busyReadingAt else { return true }
        return newReadingAt > busyReadingAt + 0.01
    }

    /// What a forced response says about one account's freshness. A failed refresh with no cached
    /// windows is already drawn as a failed row, so only one that still shows old numbers counts.
    private static func staleCause(of account: AccountReading) -> StaleCause? {
        if account.busy { return .busyElsewhere }
        if account.refreshFailed, !account.windows.isEmpty { return .refreshFailed }
        return nil
    }

    private static func maxReadingAt(_ existing: TimeInterval?, _ incoming: TimeInterval?) -> TimeInterval? {
        if let existing, let incoming { return max(existing, incoming) }
        return existing ?? incoming
    }

    /// Drops each tracked reading the envelope proves newer. An account (or affected sibling seat) the
    /// envelope omits, or returns with the same reading, proves nothing and stays tracked. Only a forced
    /// response adds entries. A tracked account that is off screen marks the panel stale only while the
    /// checkpoints still run, so one removed from the config cannot pin the stale banner for good.
    private func reconcileStaleReadings(with envelope: HeadroomEnvelope, forced: Bool) {
        let byID = Dictionary(
            envelope.accounts.map { ($0.id, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        var next: [String: StaleReading] = [:]
        for (id, var stale) in staleReadings {
            guard let account = byID[id] else {
                next[id] = stale
                continue
            }
            if !stale.seatBaselines.isEmpty {
                let seatByName = Dictionary(
                    account.seatScores.map { ($0.seat, $0) },
                    uniquingKeysWith: { first, _ in first }
                )
                var updated: [String: SeatBaseline] = [:]
                for (seatName, baseline) in stale.seatBaselines {
                    // Drop seats that are no longer configured on this present account.
                    guard let seat = seatByName[seatName] else { continue }
                    let current = Self.seatReadingAt(seat)
                    if Self.hasAdvanced(from: baseline.readingAt, to: current) { continue }
                    if baseline.cause == .busyElsewhere && !seat.busy && seat.refreshFailed {
                        if !account.windows.isEmpty {
                            updated[seatName] = SeatBaseline(cause: .refreshFailed, readingAt: baseline.readingAt)
                        }
                    } else {
                        updated[seatName] = baseline
                    }
                }
                if !updated.isEmpty {
                    stale.seatBaselines = updated
                    next[id] = stale
                }
            } else if !Self.hasAdvanced(from: stale.readingAt, to: Self.readingAt(account)) {
                if stale.cause == .busyElsewhere && !account.busy && account.refreshFailed {
                    if !account.windows.isEmpty {
                        next[id] = StaleReading(cause: .refreshFailed, readingAt: stale.readingAt, seatBaselines: [:])
                    }
                } else {
                    next[id] = stale
                }
            }
        }
        staleReadings = next

        var sawBusy = false
        for account in envelope.accounts where forced || account.refreshFailed {
            let cause: StaleCause? = forced
                ? Self.staleCause(of: account)
                : ((account.refreshFailed && !account.windows.isEmpty) ? .refreshFailed : nil)
            guard let cause else { continue }
            let mergedAccountAt = Self.maxReadingAt(
                staleReadings[account.id]?.readingAt,
                Self.readingAt(account)
            )
            let affectedSeats = account.seatScores.filter {
                (forced && $0.busy) || ($0.refreshFailed && !account.windows.isEmpty)
            }
            var baselines = staleReadings[account.id]?.seatBaselines ?? [:]
            if !affectedSeats.isEmpty {
                for seat in affectedSeats {
                    let seatCause: StaleCause = (forced && seat.busy) ? .busyElsewhere : .refreshFailed
                    let incoming = Self.seatReadingAt(seat)
                    let prior = baselines[seat.seat]?.readingAt
                    baselines[seat.seat] = SeatBaseline(cause: seatCause, readingAt: Self.maxReadingAt(prior, incoming))
                }
            }
            staleReadings[account.id] = StaleReading(
                cause: cause,
                readingAt: mergedAccountAt,
                seatBaselines: baselines
            )
            sawBusy = sawBusy || staleReadings[account.id]?.effectiveCause == .busyElsewhere
        }

        guard hasBusyReading else {
            busyRecheckTask?.cancel()
            busyRecheckTask = nil
            return
        }
        if forced && (sawBusy || (busyRecheckTask == nil && hasBusyAccountOnScreen)) {
            startBusyRechecks()
        }
    }

    /// Starts a plain re-read at each checkpoint, measured from now. Only the last read is awaited, so
    /// a slow early read cannot stack overlapping runs, and if the final checkpoint joined ANY read that
    /// was already in flight before the checkpoint fired (whether an earlier checkpoint or a panel-open
    /// refresh) and the account is still busy once it finishes, one fresh post-checkpoint read runs.
    private func startBusyRechecks() {
        busyRecheckTask?.cancel()
        let checkpoints = busyRecheckDelays
        busyRecheckTask = Task { [weak self] in
            let start = ContinuousClock.now
            for (index, checkpoint) in checkpoints.enumerated() {
                try? await Task.sleep(until: start + checkpoint)
                guard !Task.isCancelled, let self else { return }
                let preExisting = self.refreshTask
                let read = self.refresh(forceLive: false)
                if index == checkpoints.count - 1 {
                    let reusedEarlierRead = (preExisting != nil && read == preExisting)
                    await read.value
                    if !Task.isCancelled, self.hasBusyReading, reusedEarlierRead {
                        await self.refresh(forceLive: false).value
                    }
                }
            }
            guard !Task.isCancelled, let self else { return }
            self.busyRecheckTask = nil
            self.updateStaleReason()
        }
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
        guard let best = activeBestAccount else { return }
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
