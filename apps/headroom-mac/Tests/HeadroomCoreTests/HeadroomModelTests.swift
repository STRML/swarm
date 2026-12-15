import Foundation
import Testing
@testable import HeadroomCore

@Suite("HeadroomModel")
struct HeadroomModelTests {
    @Test("Opens, refreshes demo data, navigates rows, and copies commands")
    @MainActor
    func panelLifecycleAndNavigation() async {
        let store = InMemoryPreferencesStore()
        let model = HeadroomModel(environment: DemoQuotaEnvironment(), store: store)
        var events: [PanelLifecycleEvent] = []
        var copied: [String] = []
        model.onPanelEvent = { events.append($0) }
        model.onCopyCommand = { copied.append($0) }

        model.open()
        #expect(model.isOpen == true)
        #expect(events.first == .opened)

        await model.refresh(forceLive: false).value
        #expect(model.snapshot.seats.count == 6)
        #expect(model.snapshot.bestSeat?.id == "agy")
        // Demo agy: 55% free - 14 * (83/24) = +6.58% raw (+15 pref -> +21.58 effective)
        #expect(model.subtitleLine == "Spend agy next · ~7% unused at reset (+15 pref)")

        #expect(model.handleKey(.down) == true)
        #expect(model.focusedSeatID == model.vendorGroups.first?.seats.first?.id)
        #expect(model.handleKey(.confirm) == true)
        #expect(copied.last == "agy")

        model.showingSettings = true
        #expect(model.handleKey(.escape) == true)
        #expect(model.showingSettings == false)
        #expect(model.isOpen == true)

        #expect(model.handleKey(.escape) == true)
        #expect(model.isOpen == false)
        #expect(events.last == .closed)
    }

    @Test("Persists menu bar preferences to store")
    @MainActor
    func persistsPreferences() {
        let store = InMemoryPreferencesStore()
        let model = HeadroomModel(environment: DemoQuotaEnvironment(), store: store)
        #expect(model.preferences.iconMode == .vendorRings)
        #expect(model.preferences.useSemanticColors == true)

        model.preferences.iconMode = .dualRingsPlusPercent
        model.preferences.useSemanticColors = false
        model.preferences.displayMode = .remaining
        model.preferences.setDualSeatID("agy", at: 0)
        model.preferences.setDualSeatID("codex", at: 1)
        let loaded = store.load()
        #expect(loaded.iconMode == .dualRingsPlusPercent)
        #expect(loaded.useSemanticColors == false)
        #expect(loaded.displayMode == .remaining)
        #expect(loaded.dualSeatIDs == ["agy", "codex"])
    }

    @Test("UsageDisplayMode converts between used and remaining percentages")
    func usageDisplayModeConversion() {
        #expect(UsageDisplayMode.used.displayPercent(fromUsed: 39) == 39)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 39) == 61)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 0) == 100)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 100) == 0)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 120) == 0)
        #expect(UsageDisplayMode.used.displayPercent(fromUsed: -5) == 0)
        let sonnet = ModelQuotaLabel(name: "Sonnet", used: 20.5)
        #expect(sonnet.formatted(for: .used) == "Sonnet 21%")
        #expect(sonnet.formatted(for: .remaining) == "Sonnet 80%")
        let mainRemaining = Int(UsageDisplayMode.remaining.displayPercent(fromUsed: 20.5).rounded())
        #expect(sonnet.formatted(for: .remaining) == "Sonnet \(mainRemaining)%")
        #expect(ModelQuotaLabel(name: "Opus 4.5", used: 100).formatted(for: .remaining) == "Opus 4.5 0%")
    }

    @Test("HeadroomPreferences persists displayMode and dualSeatIDs in UserDefaults and swaps duplicate slots")
    func userDefaultsPersistenceAndSlotSwap() {
        let suite = "com.strml.headroom.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)
        defer { defaults?.removePersistentDomain(forName: suite) }

        let store = UserDefaultsPreferencesStore(suiteName: suite)
        var prefs = store.load()
        #expect(prefs.displayMode == .used)
        #expect(prefs.dualSeatIDs == [])

        prefs.iconMode = .dualRingsPlusPercent
        prefs.displayMode = .remaining
        prefs.setDualSeatID("agy", at: 0)
        prefs.setDualSeatID("agy-work", at: 1)
        prefs.setDualSeatTitle("AGY-my-extra", at: 0)
        prefs.setDualSeatTitle("AGY-wk", at: 1)
        #expect(prefs.dualSeatIDs == ["agy", "agy-work"])
        #expect(prefs.dualSeatTitles == ["AGY-my", "AGY-wk"])

        // Picking the right slot's seat for the left slot swaps both seats and custom titles
        prefs.setDualSeatID("agy-work", at: 0)
        #expect(prefs.dualSeatIDs == ["agy-work", "agy"])
        #expect(prefs.dualSeatTitles == ["AGY-wk", "AGY-my"])

        // Whitespace-only title clears the slot
        prefs.setDualSeatTitle("   ", at: 1)
        #expect(prefs.dualSeatTitles == ["AGY-wk"])

        store.save(prefs)
        let reloaded = store.load()
        #expect(reloaded == prefs)
    }

    @Test("HeadroomSnapshot resolves dual-ring seats with explicit pins and fallback deduplication")
    func resolvedDualSeatsBehavior() async {
        let env = DemoQuotaEnvironment()
        let readings = await env.collect(forceLive: false)
        let snap = HeadroomScorer.score(readings: readings, config: env.loadConfig(), now: env.now())

        // Default empty pins -> top 2 primary seats (skips auxiliary agy-claude)
        let autoPair = snap.resolvedDualSeats(preferredIDs: [])
        #expect(autoPair.count == 2)
        #expect(autoPair[0].id == "agy")
        #expect(autoPair[1].reading.isAuxiliaryPool == false)
        #expect(autoPair[0].id != autoPair[1].id)

        // Explicit pins preserve exact left-to-right order (including auxiliary pools if chosen)
        let explicit = snap.resolvedDualSeats(preferredIDs: ["codex", "agy-claude"])
        #expect(explicit.map(\.id) == ["codex", "agy-claude"])

        // Partial pin: slot 1 pinned, slot 0 auto-filled without duplicating slot 1
        let partial = snap.resolvedDualSeats(preferredIDs: ["", "agy"])
        #expect(partial.count == 2)
        #expect(partial[1].id == "agy")
        #expect(partial[0].id != "agy")

        // Missing ID falls back gracefully and flags isFallbackForMissingPin so stale titles aren't misapplied
        let missingSlots = snap.resolvedDualSlots(preferredIDs: ["nonexistent", "codex"])
        #expect(missingSlots.count == 2)
        #expect(missingSlots[0].isFallbackForMissingPin == true)
        #expect(missingSlots[0].seat.id != "codex")
        #expect(missingSlots[1].isFallbackForMissingPin == false)
        #expect(missingSlots[1].seat.id == "codex")

        // Auto fallback always prefers the lone primary seat even when auxiliary seats precede it
        let aux1 = ScoredSeat(
            reading: SeatReading(id: "aux-1", vendor: .antigravity, name: "Aux 1", subtitle: "", windows: [], command: "agy", isAuxiliaryPool: true),
            score: .unknown(reason: "no data"),
            rankTier: 0,
            isBest: false
        )
        let aux2 = ScoredSeat(
            reading: SeatReading(id: "aux-2", vendor: .antigravity, name: "Aux 2", subtitle: "", windows: [], command: "agy", isAuxiliaryPool: true),
            score: .unknown(reason: "no data"),
            rankTier: 0,
            isBest: false
        )
        let primaryOnly = ScoredSeat(
            reading: SeatReading(id: "claude", vendor: .claude, name: "Claude", subtitle: "", windows: [], command: "claude", isAuxiliaryPool: false),
            score: .unknown(reason: "no data"),
            rankTier: 2,
            isBest: false
        )
        let mixedSnap = HeadroomSnapshot(seats: [aux1, aux2, primaryOnly], collectedAt: env.now())
        #expect(mixedSnap.resolvedDualSeats(preferredIDs: []).map(\.id) == ["claude", "aux-1"])

        // Single-seat snapshot returns 1 seat without duplicating and preserves pinned slot index
        let singleSeat = snap.seats[0]
        let singleSnap = HeadroomSnapshot(seats: [singleSeat], collectedAt: env.now())
        #expect(singleSnap.resolvedDualSeats(preferredIDs: []).count == 1)
        let pinnedRight = singleSnap.resolvedDualSlots(preferredIDs: ["", singleSeat.id])
        #expect(pinnedRight.count == 1)
        #expect(pinnedRight[0].slot == 1)
        #expect(pinnedRight[0].seat.id == singleSeat.id)

        // Duplicate seat IDs in snapshot do not crash
        let dupSnap = HeadroomSnapshot(seats: [singleSeat, singleSeat], collectedAt: env.now())
        #expect(dupSnap.resolvedDualSeats(preferredIDs: [singleSeat.id]).map(\.id) == [singleSeat.id])

        // Seat with no quota windows reports nil primaryUsedPercent instead of 0% used (100% left)
        let emptyReading = SeatReading(
            id: "empty",
            vendor: .claude,
            name: "Claude",
            subtitle: "",
            windows: [],
            command: "claude"
        )
        #expect(emptyReading.primaryUsedPercent == nil)
    }
}
