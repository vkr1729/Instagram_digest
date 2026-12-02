import SwiftUI
import SwiftData
import AVFoundation
import Network
import Combine

@main
struct InstagramDigestApp: App {
    let modelContainer: ModelContainer

    init() {
        // Grayscale is the default experience; an explicitly stored choice still wins.
        UserDefaults.standard.register(defaults: ["ig_digest_grayscale_mode": true])
        LibraryPathResolver.shared.ensureApplicationSupportExists()

        let isUITesting = ProcessInfo.processInfo.arguments.contains("-ui-testing")

        if isUITesting {
            if let bid = Bundle.main.bundleIdentifier {
                UserDefaults.standard.removePersistentDomain(forName: bid)
            }
            UserDefaults.standard.set(true, forKey: "owner_key_prompted")
            _ = try? FileManager.default.removeItem(at: LibraryPathResolver.shared.mediaCacheBaseURL)
            _ = try? LibraryPathResolver.shared.ensureDirectoryExists(at: LibraryPathResolver.shared.mediaCacheBaseURL)
        }

        do {
            let schema = Schema([
                WatchedEvent.self,
                BookmarkItem.self,
                DailyProgress.self,
                AppState.self
            ])
            let config = ModelConfiguration(schema: schema, isStoredInMemoryOnly: isUITesting)
            let container = try ModelContainer(for: schema, configurations: [config])
            self.modelContainer = container

            // Wire container to MediaCacheManager actor
            Task {
                if !UserDefaults.standard.bool(forKey: "hasPurgedCobaltKeys_v1") {
                    UserDefaults.standard.removeObject(forKey: "cobalt_api_url")
                    UserDefaults.standard.removeObject(forKey: "cobalt_api_key")
                    UserDefaults.standard.removeObject(forKey: "cobalt_api_token")
                    UserDefaults.standard.set(true, forKey: "hasPurgedCobaltKeys_v1")
                }

                await MediaCacheManager.shared.setModelContainer(container)
                await MediaCacheManager.shared.migrateLegacyDirectBookmarksIfNeeded()
                await MediaCacheManager.shared.reconcileBookmarkStorageLedger()

                // Wire download suspension handler for Free Local Storage
                await MediaCacheManager.shared.setDownloadSuspensionHandler { suspend in
                    await MainActor.run {
                        if suspend {
                            DownloadAllCoordinator.shared.suspendQueueForPurge()
                        } else {
                            DownloadAllCoordinator.shared.resumeQueueAfterPurge()
                        }
                    }
                }
            }

            // Pre-configure audio session
            Task { @MainActor in
                AudioSessionCoordinator.shared.configureAudioSession()
            }

            // Reset download state in UI testing
            if isUITesting {
                Task { @MainActor in
                    DownloadAllCoordinator.shared.cancelAll()
                }
            }

            // Seed mindful progress milestone in UI testing if requested
            if isUITesting && ProcessInfo.processInfo.arguments.contains("-ui-testing-seed-mindful") {
                let context = ModelContext(container)
                let formatter = DateFormatter()
                formatter.dateFormat = "yyyy-MM-dd"
                formatter.calendar = Calendar(identifier: .gregorian)
                formatter.locale = Locale(identifier: "en_US_POSIX")
                let todayStr = formatter.string(from: Date())
                let daily = DailyProgress(dateString: todayStr, viewedCount: MindfulDailyModalView.dailyLimit, snoozeUntil: nil)
                context.insert(daily)
                try? context.save()
            }
        } catch {
            fatalError("Failed to initialize SwiftData ModelContainer: \(error)")
        }
    }

    var body: some Scene {
        WindowGroup {
            if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil,
               !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
                // Hosting unit tests: no feed, no network, no writes to the singletons under test.
                Color.black
            } else {
                FeedMainView()
                    .modelContainer(modelContainer)
                    .preferredColorScheme(.dark)
            }
        }
    }
}

/// Main Feed screen strictly conforming to locked Mock 2 (Mobile PWA Standard).
/// Hosts cursive Instagram brand logo, Grid, Download, Bookmarks chip,
/// 7-story category circles bar, uncropped video pager, bottom HUD with creator handle,
/// WhatsApp share, Gold bookmark button, 2-line caption, and auto-immersive playback.
/// Grid selection and last-reel resume replace the retired Jump-to-N pill.
struct FeedMainView: View {
    @Environment(\.modelContext) private var modelContext
    @StateObject private var pool = AVPlayerPool.shared

    @State private var manifest: DigestManifest?
    @State private var allReels: [ReelItem] = []
    @State private var rawManifestItems: [ReelItem] = []
    @State private var isLoading: Bool = true
    @State private var errorMessage: String?
    @State private var manifestTask: Task<Void, Never>? = nil
    @State private var shareDownloadTask: Task<Void, Never>? = nil

    @State private var activeIndex: Int = 0
    @State private var watchSeconds: Double = 0
    @State private var selectedCategoryId: String = "all"
    @State private var lastScrollEndTime: TimeInterval = 0
    @State private var seekPreviewFraction: Double? = nil
    @State private var showBookmarkPop: Bool = false
    @State private var isCaptionExpanded: Bool = false
    @State private var isChromeVisible: Bool = true

    // Modals state
    @State private var showGridSheet: Bool = false
    @State private var showDownloadSheet: Bool = false
    @State private var showBookmarksSheet: Bool = false
    @State private var showManifestoSheet: Bool = false
    @State private var showSettingsSheet: Bool = false
    @State private var showMindfulModal: Bool = ProcessInfo.processInfo.arguments.contains("-ui-testing-seed-mindful")
    @State private var showNewWeekPrompt: Bool = false
    @AppStorage("ig_digest_grayscale_mode") private var isGrayscale: Bool = true
    @State private var hideRanks: Bool = UserDefaults.standard.bool(forKey: "ig_digest_hide_ranks_mode")
    @State private var timeQuotaMinutes: Int = UserDefaults.standard.integer(forKey: "ig_digest_quota_minutes") == 0 ? 20 : UserDefaults.standard.integer(forKey: "ig_digest_quota_minutes")
    @State private var enforcementMode: String = UserDefaults.standard.string(forKey: "ig_digest_enforcement_mode") ?? "gentle"
    @State private var advanceMode: String = UserDefaults.standard.string(forKey: "ig_digest_advance_mode") ?? "auto"
    @State private var breatherEnabled: Bool = UserDefaults.standard.bool(forKey: "ig_digest_breather_enabled")
    @State private var feedSortOrder: String = UserDefaults.standard.string(forKey: "ig_digest_sort_order") ?? "rank"
    // Set while a category switch resets activeIndex to 0 so the transient
    // reset is not persisted as the user's resume position.
    @State private var suppressNextResumeSave: Bool = false
    // Captured when a sheet pauses playback so dismiss without selection can
    // resume instead of stranding the feed paused.
    @State private var wasPlayingBeforeSheet: Bool = false

    private enum PendingSheet {
        case download
        case manifesto
    }
    @State private var pendingSheet: PendingSheet? = nil

    // Watched reels and dynamic bookmarks query for instant HUD reflection
    @State private var watchedReelIDs: Set<String> = []
    @Query private var savedBookmarks: [BookmarkItem]
    @Environment(\.scenePhase) private var scenePhase
    @State private var lastManifestFetch: Date? = nil
    // Rec 4: offline playlist — while offline, the pool narrows to
    // downloaded reels (same setReels mechanism as the category filter).
    // Forced via -ui-testing-offline for the hermetic XCUITest.
    @State private var offlineActive: Bool = false

    /// Wall-clock watch timer. Stored (not built in `body`): the pool
    /// publishes progress ticks every 0.5s, so a Timer.publish built in
    /// `body` would be recreated and resubscribed on every tick, restarting
    /// its 1s countdown forever and never firing (field bug: stuck 0.0 hrs).
    private let watchTimer = Timer.publish(every: 1.0, on: .main, in: .common).autoconnect()

    private var bookmarkedReelIDs: Set<String> {
        Set(savedBookmarks.map { $0.reelID })
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if isLoading {
                VStack(spacing: 16) {
                    ProgressView()
                        .tint(.white)
                    Text("Loading Weekly Digest...")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundColor(.white.opacity(0.8))
                }
                .accessibilityIdentifier("LoadingDigestView")
            } else if let error = errorMessage {
                VStack(spacing: 16) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 40))
                        .foregroundColor(.orange)
                    Text(error)
                        .font(.system(size: 15))
                        .foregroundColor(.white)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 32)
                    Button("Retry") {
                        loadManifest()
                    }
                    .padding(.horizontal, 24)
                    .padding(.vertical, 12)
                    .background(Color.white)
                    .foregroundColor(.black)
                    .clipShape(Capsule())
                }
            } else if !pool.currentItems.isEmpty {
                let safeIndex = min(max(0, activeIndex), pool.currentItems.count - 1)
                let currentReel = pool.currentItems[safeIndex]
                let isCurrentBookmarked = bookmarkedReelIDs.contains(currentReel.id)

                // 1. Vertical Pager Container (UICollectionView with native uncropped aspect containment)
                FeedPagerView(
                    reels: pool.currentItems,
                    currentIndex: $activeIndex,
                    onPageChanged: { newIndex in
                        isCaptionExpanded = false
                        saveLastActiveReel(index: newIndex)
                        pool.setCurrentIndex(newIndex)
                        if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
                            withAnimation(.easeInOut(duration: 0.25)) {
                                isChromeVisible = !pool.isPlaying
                            }
                        }
                    },
                    onScrollEnded: { uptime in
                        lastScrollEndTime = uptime
                    },
                    onForwardScrollPast: { departedReel in
                        recordWatched(reel: departedReel)
                    },
                    onTogglePlayPause: {
                        if pool.isLatched2x {
                            pool.setLatched2x(false)
                            return
                        }
                        pool.togglePlayPause()
                        if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
                            withAnimation(.easeInOut(duration: 0.25)) {
                                isChromeVisible = !pool.isPlaying
                            }
                        }
                    },
                    onSeekPreview: { fraction in
                        seekPreviewFraction = fraction
                    },
                    onSeekCommit: { fraction in
                        pool.commitSeek(to: fraction)
                        seekPreviewFraction = nil
                    },
                    onToggleLatched2x: {
                        pool.setLatched2x(!pool.isLatched2x)
                    },
                    onTriggerBookmark: {
                        toggleBookmarkCurrentReel()
                    },
                    onTriggerShare: {
                        triggerShareCurrentReel()
                    },
                    lastScrollEndTime: lastScrollEndTime,
                    currentProgress: pool.currentProgress
                )
                .ignoresSafeArea()

                // 2. Full-Bleed Mock 2 Overlay (Natural Scrim, Progress, Creator, Buttons, Caption)
                ReelCardOverlayView(
                    reel: currentReel,
                    isLatched2x: pool.isLatched2x,
                    isBookmarked: isCurrentBookmarked,
                    isChromeVisible: isChromeVisible,
                    seekFractionPreview: seekPreviewFraction,
                    progress: pool.currentProgress,
                    duration: pool.currentDuration,
                    currentTime: pool.currentTime,
                    isPlaying: pool.isPlaying,
                    showBookmarkPop: showBookmarkPop,
                    isCaptionExpanded: isCaptionExpanded,
                    hideRanks: hideRanks,
                    onTogglePlayPause: {
                        pool.togglePlayPause()
                        if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
                            withAnimation(.easeInOut(duration: 0.25)) {
                                isChromeVisible = !pool.isPlaying
                            }
                        }
                    },
                    onTriggerBookmark: {
                        toggleBookmarkCurrentReel()
                    },
                    onTriggerShare: {
                        triggerShareCurrentReel()
                    },
                    onToggleCaption: {
                        withAnimation(.easeInOut(duration: 0.2)) {
                            isCaptionExpanded.toggle()
                        }
                    }
                )
                .ignoresSafeArea()

                // 3. Top Navigation Header & Story Category Circles Bar (Mock 2 Locked)
                VStack(spacing: 0) {
                    VStack(spacing: 0) {
                        HeaderBarView(
                            bookmarkCount: savedBookmarks.count,
                            watchHoursText: String(format: "%.1f hrs", watchSeconds / 3600.0),
                            onTapGrid: {
                                wasPlayingBeforeSheet = pool.isPlaying
                                pool.pause()
                                showGridSheet = true
                            },
                            onTapBookmarks: {
                                wasPlayingBeforeSheet = pool.isPlaying
                                pool.pause()
                                showBookmarksSheet = true
                            },
                            onTapSettings: {
                                wasPlayingBeforeSheet = pool.isPlaying
                                pool.pause()
                                showSettingsSheet = true
                            }
                        )

                        StoryCategoryBarView(
                            totalCount: allReels.count,
                            selectedCategoryId: selectedCategoryId,
                            offlineCaption: offlineActive
                                ? "Offline · \(pool.currentItems.count) downloaded" : "",
                            onSelectCategory: { newCat in
                                guard let m = manifest else { return }
                                // B14: only adopt the selection when it matched
                                // something — otherwise the chip would claim a
                                // category while the pool plays something else.
                                if pool.filterByCategory(newCat, allReels: allReels, weekID: m.weekId) {
                                    selectedCategoryId = newCat
                                    if newCat == "all" {
                                        // Back to the full list: resume where you left off, not at #1.
                                        let saved = UserDefaults.standard.string(forKey: "lastActiveReelID_\(m.weekId)")
                                        let idx = allReels.firstIndex { $0.id == saved } ?? 0
                                        activeIndex = idx
                                        pool.setCurrentIndex(idx)
                                    } else {
                                        // The reset to 0 is a view-filter artifact, not a
                                        // watched position: suppress its resume persist so
                                        // it cannot overwrite the saved full-list position.
                                        suppressNextResumeSave = true
                                        activeIndex = 0
                                    }
                                }
                            }
                        )
                    }
                    .background(
                        LinearGradient(
                            colors: [
                                Color.black.opacity(0.80),
                                Color.black.opacity(0.40),
                                Color.black.opacity(0.0)
                            ],
                            startPoint: .top,
                            endPoint: .bottom
                        )
                        .ignoresSafeArea(edges: .top)
                    )
                    .allowsHitTesting(isChromeVisible)

                    Spacer()
                        .allowsHitTesting(false)
                }
                .opacity(isChromeVisible ? 1.0 : 0.0)
                .animation(.easeInOut(duration: 0.25), value: isChromeVisible)
            } else {
                // Empty digest must never be a dead black screen.
                VStack(spacing: 16) {
                    Image(systemName: "tray")
                        .font(.system(size: 40))
                        .foregroundColor(.white.opacity(0.5))
                    Text("No reels in this week's digest yet.")
                        .font(.system(size: 15))
                        .foregroundColor(.white.opacity(0.8))
                    Button("Retry") { loadManifest() }
                        .padding(.horizontal, 24)
                        .padding(.vertical, 12)
                        .background(Color.white)
                        .foregroundColor(.black)
                        .clipShape(Capsule())
                }
                .accessibilityIdentifier("EmptyDigestView")
            }

            // Mindful 50-reels Modal Overlay (Presented at top ZStack level)
            if showMindfulModal {
                MindfulDailyModalView(
                    viewedCount: getTodayViewedCount(),
                    onTakeABreak: {
                        pool.pause()
                        showMindfulModal = false
                    },
                    onSnoozeForToday: {
                        snoozeMindfulModalForToday()
                        showMindfulModal = false
                    },
                    onDismiss: {
                        showMindfulModal = false
                    }
                )
                .transition(.opacity)
                .zIndex(30)
            }
        }
        .grayscaleIf(isGrayscale)
        .sheet(isPresented: $showGridSheet) {
            let gridTitle: String = {
                if offlineActive {
                    return "Offline Downloaded"
                } else if selectedCategoryId != "all" {
                    return selectedCategoryId.capitalized
                } else {
                    return "All Reels"
                }
            }()
            GridView(
                reels: pool.currentItems,
                currentIndex: activeIndex,
                watchedReelIDs: watchedReelIDs,
                weekID: manifest?.weekId ?? "default_week",
                freshnessCaption: WatchedRules.freshnessCaption(
                    weekID: manifest?.weekId ?? "",
                    generatedAt: manifest?.generatedAt),
                hideRanks: hideRanks,
                sortOrder: feedSortOrder,
                title: gridTitle,
                onSelectReel: { targetIndex in
                    jumpToReel(at: targetIndex)
                }
            )
        }
        .sheet(isPresented: $showDownloadSheet) {
            if let m = manifest {
                DownloadAllSheet(reels: m.items, weekID: m.weekId)
            }
        }
        .sheet(isPresented: $showBookmarksSheet) {
            BookmarksSheet(onTriggerDownload: {
                pendingSheet = .download
                showBookmarksSheet = false
            })
        }
        .onReceive(NotificationCenter.default.publisher(for: Notification.Name("TriggerDownloadAllNotification"))) { _ in
            pendingSheet = .download
            showBookmarksSheet = false
        }
        .sheet(isPresented: $showManifestoSheet) {
            ManifestoSheetView()
        }
        .sheet(isPresented: $showSettingsSheet) {
            SettingsSheetView(
                timeQuotaMinutes: $timeQuotaMinutes,
                enforcementMode: $enforcementMode,
                advanceMode: $advanceMode,
                breatherEnabled: $breatherEnabled,
                isGrayscale: $isGrayscale,
                hideRanks: $hideRanks,
                feedSortOrder: $feedSortOrder,
                reels: allReels,
                weekID: manifest?.weekId ?? "",
                onTapOffline: {
                    pendingSheet = .download
                    showSettingsSheet = false
                },
                onTapManifesto: {
                    pendingSheet = .manifesto
                    showSettingsSheet = false
                }
            )
        }
        .onChange(of: activeIndex) { _, newIndex in
            if suppressNextResumeSave {
                suppressNextResumeSave = false
                return
            }
            saveLastActiveReel(index: newIndex)
        }
        .onChange(of: showGridSheet) { _, isPresented in
            resumeFeedAfterSheet(isPresented: isPresented)
        }
        .onChange(of: showDownloadSheet) { _, isPresented in
            resumeFeedAfterSheet(isPresented: isPresented)
        }
        .onChange(of: showBookmarksSheet) { _, isPresented in
            resumeFeedAfterSheet(isPresented: isPresented)
            if !isPresented, let pending = pendingSheet {
                pendingSheet = nil
                switch pending {
                case .download: showDownloadSheet = true
                case .manifesto: showManifestoSheet = true
                }
            }
        }
        .onChange(of: showManifestoSheet) { _, isPresented in
            resumeFeedAfterSheet(isPresented: isPresented)
        }
        .onChange(of: showSettingsSheet) { _, isPresented in
            resumeFeedAfterSheet(isPresented: isPresented)
            if !isPresented, let pending = pendingSheet {
                pendingSheet = nil
                switch pending {
                case .download: showDownloadSheet = true
                case .manifesto: showManifestoSheet = true
                }
            }
            pool.advanceMode = (advanceMode == "manual") ? .manual : .auto
            pool.breatherEnabled = breatherEnabled
            pool.hideRanks = hideRanks
        }
        .onChange(of: feedSortOrder) { _, newOrder in
            applyFeedSortOrder(newOrder)
        }
        .onChange(of: scenePhase) { _, phase in
            // Rec 2: quiet foreground refresh — the new week appears without
            // a force-quit; an unchanged week never disturbs playback.
            guard phase == .active else { return }
            if DigestDataService.directMode {
                Task {
                    await GitHubBookmarkSyncService.shared.syncIfNeeded(context: modelContext)
                }
            }
            guard WatchedRules.shouldRefresh(lastFetch: lastManifestFetch, now: Date()) else { return }
            Task {
                do {
                    let fetched = try await DigestDataService.shared.fetchManifest()
                    lastManifestFetch = Date()
                    guard let m = manifest else { return }
                    if WatchedRules.isNewWeek(current: m.weekId, fetched: fetched.weekId) {
                        loadManifest()
                    }
                } catch { }
            }
        }
        .onChange(of: pool.isPlaying) { _, isPlaying in
            guard !ProcessInfo.processInfo.arguments.contains("-ui-testing") else { return }
            withAnimation(.easeInOut(duration: 0.25)) {
                isChromeVisible = !isPlaying
            }
        }
        .onReceive(watchTimer) { _ in
            // Wall-clock accumulation: counts real seconds while the feed is
            // actually playing. 2x counts as 1s/s (not reel duration), pause /
            // sheets / background count nothing, rewatches count again.
            guard pool.isPlaying, let weekID = manifest?.weekId else { return }
            watchSeconds += 1.0
            if Int(watchSeconds) % 5 == 0 {
                UserDefaults.standard.set(watchSeconds, forKey: "watchSeconds_\(weekID)")
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.didEnterBackgroundNotification)) { _ in
            saveLastActiveReel(index: activeIndex)
            if let weekID = manifest?.weekId {
                UserDefaults.standard.set(watchSeconds, forKey: "watchSeconds_\(weekID)")
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: Reachability.connectivityChangedNotification)) { _ in
            applyOfflinePlaylistIfNeeded()
        }
        .task {
            loadManifest()
            applyOfflinePlaylistIfNeeded()
        }
        .onAppear {
            setupPoolCallbacks()
        }
        .onDisappear {
            manifestTask?.cancel()
            shareDownloadTask?.cancel()
        }
        .alert("New Week Available", isPresented: $showNewWeekPrompt) {
            Button("Download Week (~3 GB)") {
                wasPlayingBeforeSheet = pool.isPlaying
                pool.pause()
                showDownloadSheet = true
            }
            Button("Later", role: .cancel) {}
        } message: {
            Text("A new weekly digest is available. Download now for uninterrupted offline playback.")
        }
    }

    // MARK: - Data Loading & Playback Setup

    private func loadManifest() {
        manifestTask?.cancel()
        if manifest == nil {
            isLoading = true
        }
        errorMessage = nil
        manifestTask = Task {
            do {
                let fetched = try await DigestDataService.shared.fetchManifest()
                guard !Task.isCancelled else { return }
                self.manifest = fetched
                self.rawManifestItems = fetched.items
                let ordered = sortedReels(from: fetched.items, order: feedSortOrder)
                self.allReels = ordered
                self.isLoading = false

                // Check AppState for weekly rollover and purge stale week cache
                let stateDescriptor = FetchDescriptor<AppState>()
                let appState = (try? self.modelContext.fetch(stateDescriptor))?.first
                var resumeIndex = 0
                var isNewWeek = false

                if let state = appState {
                    if !state.currentWeekID.isEmpty && state.currentWeekID != fetched.weekId {
                        isNewWeek = true
                        let oldWeek = state.currentWeekID
                        state.currentWeekID = fetched.weekId
                        state.lastActiveReelID = nil
                        do {
                            try self.modelContext.save()
                        } catch {
                            self.modelContext.rollback()
                        }
                        UserDefaults.standard.removeObject(forKey: "lastActiveReelID_\(oldWeek)")
                        UserDefaults.standard.removeObject(forKey: "lastActiveIndex_\(oldWeek)")
                        UserDefaults.standard.removeObject(forKey: "lastActiveReelID_global")
                        UserDefaults.standard.removeObject(forKey: "lastActiveIndex_global")
                        UserDefaults.standard.removeObject(forKey: "watchSeconds_\(oldWeek)")
                        UserDefaults.standard.removeObject(forKey: "watchContentFingerprint_\(oldWeek)")
                    } else {
                        if state.currentWeekID.isEmpty {
                            state.currentWeekID = fetched.weekId
                            do {
                                try self.modelContext.save()
                            } catch {
                                self.modelContext.rollback()
                            }
                        }
                    }
                } else {
                    let newState = AppState(currentWeekID: fetched.weekId)
                    self.modelContext.insert(newState)
                    do {
                        try self.modelContext.save()
                    } catch {
                        self.modelContext.rollback()
                    }
                }

                if isNewWeek {
                    // Reset watch history on weekly refresh: delete previous week's watched events
                    let allWatchedDescriptor = FetchDescriptor<WatchedEvent>()
                    if let oldEvents = try? self.modelContext.fetch(allWatchedDescriptor) {
                        for ev in oldEvents where ev.weekID != fetched.weekId {
                            self.modelContext.delete(ev)
                        }
                        try? self.modelContext.save()
                    }
                    self.watchedReelIDs.removeAll()
                    resumeIndex = 0
                    self.showNewWeekPrompt = true
                } else {
                    let savedID = appState?.lastActiveReelID
                        ?? UserDefaults.standard.string(forKey: "lastActiveReelID_\(fetched.weekId)")
                        ?? UserDefaults.standard.string(forKey: "lastActiveReelID_global")
                    let savedIdx = (UserDefaults.standard.object(forKey: "lastActiveIndex_\(fetched.weekId)") as? Int)
                        ?? (UserDefaults.standard.object(forKey: "lastActiveIndex_global") as? Int)

                    resumeIndex = WatchedRules.resolveResumeIndex(
                        currentWeekID: fetched.weekId,
                        previousWeekID: appState?.currentWeekID,
                        savedReelID: savedID,
                        savedIndex: savedIdx,
                        items: fetched.items
                    )
                }

                self.activeIndex = resumeIndex
                // Per-week watch timer: restore accumulated wall-clock time for
                // identical content, restart from zero on any content refresh.
                let freshFingerprint = WatchedRules.watchContentFingerprint(items: fetched.items)
                let fingerprintKey = "watchContentFingerprint_\(fetched.weekId)"
                let storedFingerprint = UserDefaults.standard.string(forKey: fingerprintKey)
                if WatchedRules.shouldResetWatchTime(storedFingerprint: storedFingerprint, freshFingerprint: freshFingerprint) {
                    self.watchSeconds = 0
                    UserDefaults.standard.set(0.0, forKey: "watchSeconds_\(fetched.weekId)")
                    UserDefaults.standard.set(freshFingerprint, forKey: fingerprintKey)
                } else {
                    self.watchSeconds = UserDefaults.standard.double(forKey: "watchSeconds_\(fetched.weekId)")
                }
                if !ordered.isEmpty {
                    let resumeID = fetched.items.indices.contains(resumeIndex) ? fetched.items[resumeIndex].id : nil
                    let initialIndex = resumeID.flatMap { id in ordered.firstIndex { $0.id == id } } ?? resumeIndex
                    self.activeIndex = initialIndex
                    self.pool.setReels(ordered, weekID: fetched.weekId, startIndex: initialIndex)
                    // Keep chrome visible on initial load so the user sees the header and creator
                    self.isChromeVisible = true
                }
                // Rec 4: the manifest arrived after the .task ordering — if
                // the offline flag is set, narrow now that items exist.
                applyOfflinePlaylistIfNeeded()
                // Load historical watched state immediately after manifest arrives
                refreshWatchedReels()

                // Seed Mindful 50-reels modal in UI testing if requested
                if ProcessInfo.processInfo.arguments.contains("-ui-testing-seed-mindful") {
                    let todayStr = getTodayDateString()
                    let dailyDescriptor = FetchDescriptor<DailyProgress>(
                        predicate: #Predicate { $0.dateString == todayStr }
                    )
                    if let existing = (try? modelContext.fetch(dailyDescriptor))?.first {
                        existing.viewedCount = MindfulDailyModalView.dailyLimit
                        existing.snoozeUntil = nil

                    } else {
                        let daily = DailyProgress(dateString: todayStr, viewedCount: MindfulDailyModalView.dailyLimit, snoozeUntil: nil)
                        modelContext.insert(daily)
                    }
                    try? modelContext.save()
                    self.showMindfulModal = true
                }
            } catch {
                self.errorMessage = "Unable to connect to digest: \(error.localizedDescription)"
                self.isLoading = false
            }
        }
    }

    // MARK: - Feed Sorting Helpers

    private func sortedReels(from items: [ReelItem], order: String) -> [ReelItem] {
        if order == "chrono" {
            return items.sorted { ($0.takenAt ?? .distantPast) > ($1.takenAt ?? .distantPast) }
        }
        return items
    }

    private func applyFeedSortOrder(_ newOrder: String) {
        UserDefaults.standard.set(newOrder, forKey: "ig_digest_sort_order")
        guard let weekID = manifest?.weekId, !rawManifestItems.isEmpty else { return }
        let currentID = pool.currentItems.isEmpty ? nil
            : pool.currentItems[min(max(0, activeIndex), pool.currentItems.count - 1)].id
        let ordered = sortedReels(from: rawManifestItems, order: newOrder)
        self.allReels = ordered
        let newIdx = currentID.flatMap { id in ordered.firstIndex { $0.id == id } } ?? 0
        self.activeIndex = newIdx
        self.pool.setReels(ordered, weekID: weekID, startIndex: newIdx)
    }

    // MARK: - Rec 4 offline playlist

    /// Narrows the pool to downloaded reels while offline (or under the
    /// -ui-testing-offline XCUITest flag). Keeps the current reel's position;
    /// restores the full list when the connection returns. One derived
    /// filter, no new state machine.
    private func applyOfflinePlaylistIfNeeded() {
        let forced = ProcessInfo.processInfo.arguments.contains("-ui-testing-offline")
        let offline = forced || !Reachability.isConnectedToNetwork()
        guard !allReels.isEmpty, let weekID = manifest?.weekId else {
            // Manifest not loaded yet: remember the forced flag so the
            // post-load call can narrow once items exist.
            if forced { offlineActive = true }
            return
        }
        if offline {
            let local = WatchedRules.offlinePlaylist(items: allReels) {
                LibraryPathResolver.shared.isLocalFileAvailable(for: weekID, reelID: $0.id)
            }
            guard !local.isEmpty else { return }
            let currentID = pool.currentItems.isEmpty ? nil
                : pool.currentItems[min(max(0, activeIndex), pool.currentItems.count - 1)].id
            let idx = currentID.flatMap { id in local.firstIndex { $0.id == id } } ?? 0
            offlineActive = true
            activeIndex = idx
            pool.setReels(local, weekID: weekID, startIndex: idx)
        } else if offlineActive {
            offlineActive = false
            let currentID = pool.currentItems.isEmpty ? nil
                : pool.currentItems[min(max(0, activeIndex), pool.currentItems.count - 1)].id
            let idx = currentID.flatMap { id in allReels.firstIndex { $0.id == id } } ?? 0
            activeIndex = idx
            pool.setReels(allReels, weekID: weekID, startIndex: idx)
        }
    }

    private func setupPoolCallbacks() {
        pool.onWatchedMilestone = { reel in
            recordWatched(reel: reel)
        }
        // Time-based daily quota: the pool ticks 0.5s while the current item
        // is actually rendering. Accumulate into DailyProgress (local calendar
        // date) and surface the gentle check-in at the configured target.
        pool.onPlaybackTick = { delta in
            accrueWatchSeconds(delta)
        }
        pool.onAutoAdvanceToNext = {
            // Read the index from the pool (source of truth), not captured view
            // state, so rapid scrolls between setup and fire can't target stale N+1.
            let nextIndex = AVPlayerPool.shared.currentIndex + 1
            if nextIndex < pool.currentItems.count {
                jumpToReel(at: nextIndex)
            }
        }
        pool.onSkipDeadReel = { nextIndex in
            // Move the pager with the pool. A skipped (unplayable) reel is not
            // "watched", so no predecessor marking here (unlike jumpToReel).
            guard nextIndex < pool.currentItems.count else { return }
            activeIndex = nextIndex
            pool.setCurrentIndex(nextIndex)
        }
    }

    private func saveLastActiveReel(index: Int) {
        guard !pool.currentItems.isEmpty, index >= 0, index < pool.currentItems.count else { return }
        let reel = pool.currentItems[index]
        guard let weekID = manifest?.weekId else { return }

        let stateDescriptor = FetchDescriptor<AppState>()
        if let appState = (try? modelContext.fetch(stateDescriptor))?.first {
            appState.lastActiveReelID = reel.id
            try? modelContext.save()
        }
        UserDefaults.standard.set(reel.id, forKey: "lastActiveReelID_\(weekID)")
        UserDefaults.standard.set(index, forKey: "lastActiveIndex_\(weekID)")
        UserDefaults.standard.set(reel.id, forKey: "lastActiveReelID_global")
        UserDefaults.standard.set(index, forKey: "lastActiveIndex_global")
    }

    /// Resumes feed playback after a sheet is dismissed without selection.
    /// Grid selection already resumes via jumpToReel; this covers Done/Close.
    private func resumeFeedAfterSheet(isPresented: Bool) {
        guard !isPresented else { return }
        guard wasPlayingBeforeSheet else { return }
        wasPlayingBeforeSheet = false
        // All five sheets are mutually exclusive, so any dismiss resumes.
        if !showGridSheet && !showDownloadSheet && !showBookmarksSheet && !showManifestoSheet && !showSettingsSheet {
            pool.play()
            if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
                withAnimation(.easeInOut(duration: 0.25)) {
                    isChromeVisible = false
                }
            }
        }
    }

    // MARK: - Watched Rules Engine

    private func recordWatched(reel: ReelItem) {
        guard let weekID = manifest?.weekId else { return }

        let reelID = reel.id
        let compoundKey = "\(weekID)\u{1F}\(reelID)"
        let descriptor = FetchDescriptor<WatchedEvent>(
            predicate: #Predicate { $0.compoundKey == compoundKey }
        )

        if let existing = try? modelContext.fetch(descriptor), !existing.isEmpty {
            return
        }

        let event = WatchedEvent(reelID: reelID, weekID: weekID)
        modelContext.insert(event)
        watchedReelIDs.insert(reelID)

        let todayStr = getTodayDateString()
        let dailyDescriptor = FetchDescriptor<DailyProgress>(
            predicate: #Predicate { $0.dateString == todayStr }
        )

        let daily: DailyProgress
        if let existingDaily = try? modelContext.fetch(dailyDescriptor), let d = existingDaily.first {
            daily = d
            daily.viewedCount += 1
        } else {
            daily = DailyProgress(dateString: todayStr, viewedCount: 1)
            modelContext.insert(daily)
        }

        do {
            try modelContext.save()
        } catch {
            modelContext.rollback()
        }

        // Check Mindful daily-reels threshold (single product constant)
        if daily.viewedCount >= MindfulDailyModalView.dailyLimit {
            let isSnoozed: Bool
            if let snooze = daily.snoozeUntil {
                isSnoozed = Date() < snooze
            } else {
                isSnoozed = false
            }
            if !isSnoozed && !showMindfulModal {
                withAnimation {
                    showMindfulModal = true
                }
            }
        }
    }

    /// Accumulates active playback seconds into today's DailyProgress row and
    /// surfaces the time-quota check-in. The pool only ticks while the current
    /// item is rendering, so paused/background time never accrues — matching
    /// the web `daily_watch_seconds` contract. Hard-lockout enforcement is
    /// additive: it pauses playback, leaving the existing gentle modal path
    /// to explain the state.
    private func accrueWatchSeconds(_ delta: Double) {
        guard delta.isFinite, delta > 0, delta < 5 else { return }
        let todayStr = getTodayDateString()
        let dailyDescriptor = FetchDescriptor<DailyProgress>(
            predicate: #Predicate { $0.dateString == todayStr }
        )
        let daily: DailyProgress
        if let existing = (try? modelContext.fetch(dailyDescriptor))?.first {
            daily = existing
        } else {
            daily = DailyProgress(dateString: todayStr)
            modelContext.insert(daily)
        }
        daily.watchDurationSeconds += delta
        daily.targetMinutes = timeQuotaMinutes
        daily.enforcementMode = enforcementMode
        if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
            try? modelContext.save()
        }

        let quotaSecs = Double(timeQuotaMinutes) * 60.0
        guard daily.watchDurationSeconds >= quotaSecs else { return }
        let isSnoozed: Bool
        if let snooze = daily.snoozeUntil {
            isSnoozed = Date() < snooze
        } else {
            isSnoozed = false
        }
        guard !isSnoozed, !showMindfulModal else { return }
        pool.pause()
        withAnimation {
            showMindfulModal = true
        }
    }

    /// Jump-to-N: Marks all predecessors as watched in a single batch
    private func jumpToReel(at targetIndex: Int) {
        guard !pool.currentItems.isEmpty, targetIndex >= 0, targetIndex < pool.currentItems.count else { return }
        isCaptionExpanded = false
        let weekID = manifest?.weekId ?? "default_week"

        // 1. Single query for existing watched items in this week
        let descriptor = FetchDescriptor<WatchedEvent>(
            predicate: #Predicate { $0.weekID == weekID }
        )
        let alreadyWatched = Set((try? modelContext.fetch(descriptor))?.map { $0.reelID } ?? [])

        let unrecordedIDs = WatchedRules.unrecordedPredecessorIDs(
            items: pool.currentItems,
            targetIndex: targetIndex,
            alreadyWatched: alreadyWatched
        )

        for predID in unrecordedIDs {
            let event = WatchedEvent(reelID: predID, weekID: weekID)
            modelContext.insert(event)
            watchedReelIDs.insert(predID)
        }

        let unrecordedCount = unrecordedIDs.count

        if unrecordedCount > 0 {
            let todayStr = getTodayDateString()
            let dailyDescriptor = FetchDescriptor<DailyProgress>(
                predicate: #Predicate { $0.dateString == todayStr }
            )
            if let existingDaily = (try? modelContext.fetch(dailyDescriptor))?.first {
                existingDaily.viewedCount += unrecordedCount
            } else {
                let daily = DailyProgress(dateString: todayStr, viewedCount: unrecordedCount)
                modelContext.insert(daily)
            }
            do {
                try modelContext.save()
            } catch {
                modelContext.rollback()
            }
        }

        activeIndex = targetIndex
        saveLastActiveReel(index: targetIndex)
        pool.setCurrentIndex(targetIndex)
        wasPlayingBeforeSheet = true
        if !ProcessInfo.processInfo.arguments.contains("-ui-testing") {
            withAnimation(.easeInOut(duration: 0.25)) {
                isChromeVisible = false
            }
        }
    }

    private func refreshWatchedReels() {
        guard let weekID = manifest?.weekId else { return }
        let descriptor = FetchDescriptor<WatchedEvent>(
            predicate: #Predicate { $0.weekID == weekID }
        )
        if let list = try? modelContext.fetch(descriptor) {
            self.watchedReelIDs = Set(list.map { $0.reelID })
        }
    }

    // MARK: - Bookmarks & Sharing

    private func toggleBookmarkCurrentReel() {
        guard !pool.currentItems.isEmpty, activeIndex >= 0, activeIndex < pool.currentItems.count else { return }
        let reel = pool.currentItems[activeIndex]
        let weekID = manifest?.weekId ?? "default_week"

        let descriptor = FetchDescriptor<BookmarkItem>(
            predicate: #Predicate { $0.reelID == reel.id }
        )
        let isBookmarked = (try? modelContext.fetch(descriptor))?.first != nil
        if isBookmarked {
            BookmarkController.remove(reelID: reel.id, context: modelContext)
            triggerBookmarkPopAnimation()
        } else {
            BookmarkController.add(reel: reel, weekID: weekID, context: modelContext)
            triggerBookmarkPopAnimation()
        }
    }

    @State private var bookmarkPopGeneration: UInt64 = 0

    private func triggerBookmarkPopAnimation() {
        bookmarkPopGeneration &+= 1
        let generation = bookmarkPopGeneration
        let popVisibleDuration: Double = 3.5
        withAnimation(.spring(response: 0.3, dampingFraction: 0.6)) {
            showBookmarkPop = true
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + popVisibleDuration) {
            // A rapid second toggle must not be hidden early by the first timer.
            guard generation == bookmarkPopGeneration else { return }
            withAnimation(.easeOut(duration: 0.2)) {
                showBookmarkPop = false
            }
        }
    }

    private func triggerShareCurrentReel() {
        guard !pool.currentItems.isEmpty, activeIndex >= 0, activeIndex < pool.currentItems.count else { return }
        let reel = pool.currentItems[activeIndex]
        let weekID = manifest?.weekId ?? "default_week"

        let caption = reel.caption.trimmingCharacters(in: .whitespacesAndNewlines)
        let shareCaption = caption.isEmpty ? "Reel by @\(reel.creatorHandle)" : caption

        // Prefer any on-disk copy (feed week directory OR isolated bookmark
        // directory) so the share sheet attaches the real .mp4, not just a link.
        if let resolved = LibraryPathResolver.shared.resolvedLocalFileURL(for: weekID, reelID: reel.id),
           FileManager.default.fileExists(atPath: resolved.path) {
            ShareSheetPresenter.present(items: [resolved, shareCaption])
            return
        }

        let tempFile = FileManager.default.temporaryDirectory.appendingPathComponent("\(reel.id).mp4")
        if FileManager.default.fileExists(atPath: tempFile.path) {
            ShareSheetPresenter.present(items: [tempFile, shareCaption])
            return
        }

        // Asynchronously download video to temp file, then present share sheet with video attached
        shareDownloadTask?.cancel()
        shareDownloadTask = Task {
            do {
                let (downloadedURL, resp) = try await URLSession.shared.download(from: reel.videoUrl)
                guard resp.isHTTPSuccess else { throw URLError(.badServerResponse) }
                if FileManager.default.fileExists(atPath: tempFile.path) {
                    try? FileManager.default.removeItem(at: tempFile)
                }
                try FileManager.default.moveItem(at: downloadedURL, to: tempFile)
                await MainActor.run {
                    ShareSheetPresenter.present(items: [tempFile, shareCaption])
                }
            } catch {
                // Fallback to video URL + caption if download fails
                await MainActor.run {
                    ShareSheetPresenter.present(items: [reel.videoUrl, shareCaption])
                }
            }
        }
    }

    // MARK: - Mindful Snooze & Date Helpers

    private func getTodayDateString() -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd"
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.locale = Locale(identifier: "en_US_POSIX")
        return formatter.string(from: Date())
    }

    private func getTodayViewedCount() -> Int {
        let todayStr = getTodayDateString()
        let descriptor = FetchDescriptor<DailyProgress>(
            predicate: #Predicate { $0.dateString == todayStr }
        )
        // No row yet today means zero reels watched — never a pre-seeded limit.
        return (try? modelContext.fetch(descriptor))?.first?.viewedCount ?? 0
    }

    private func snoozeMindfulModalForToday() {
        let todayStr = getTodayDateString()
        let descriptor = FetchDescriptor<DailyProgress>(
            predicate: #Predicate { $0.dateString == todayStr }
        )
        if let daily = (try? modelContext.fetch(descriptor))?.first {
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = .current
            if let endOfDay = calendar.date(bySettingHour: 23, minute: 59, second: 59, of: Date()) {
                daily.snoozeUntil = endOfDay
                do {
                    try modelContext.save()
                } catch {
                    modelContext.rollback()
                }
            }
        }
    }
}

/// Network reachability helper backed by NWPathMonitor
public final class Reachability: @unchecked Sendable {
    public static let shared = Reachability()
    public static let connectivityChangedNotification = Notification.Name("ReachabilityConnectivityChangedNotification")
    private let monitor = NWPathMonitor()
    private let queue = DispatchQueue(label: "ReachabilityQueue")
    private let lock = NSLock()
    private var _isConnected: Bool
    private var _isExpensive: Bool
    private var _isExpensiveOverride: Bool?
    public var isConnected: Bool {
        lock.lock()
        defer { lock.unlock() }
        return _isConnected
    }
    public var isExpensive: Bool {
        lock.lock()
        defer { lock.unlock() }
        if let override = _isExpensiveOverride { return override }
        return _isExpensive
    }
    public var isExpensiveOverride: Bool? {
        get {
            lock.lock()
            defer { lock.unlock() }
            return _isExpensiveOverride
        }
        set {
            lock.lock()
            defer { lock.unlock() }
            _isExpensiveOverride = newValue
        }
    }

    private init() {
        self._isConnected = (monitor.currentPath.status == .satisfied)
        self._isExpensive = monitor.currentPath.isExpensive
        monitor.pathUpdateHandler = { [weak self] path in
            guard let self = self else { return }
            self.lock.lock()
            let changed = (self._isConnected != (path.status == .satisfied))
            self._isConnected = (path.status == .satisfied)
            self._isExpensive = path.isExpensive
            self.lock.unlock()
            if changed {
                DispatchQueue.main.async {
                    NotificationCenter.default.post(name: Reachability.connectivityChangedNotification, object: nil)
                }
            }
        }
        monitor.start(queue: queue)
        self._isConnected = (monitor.currentPath.status == .satisfied)
    }

    public static func isConnectedToNetwork() -> Bool {
        shared.isConnected
    }
}

/// Native system share sheet presenter that invokes UIActivityViewController directly from the topmost UIViewController,
/// avoiding SwiftUI .sheet nested presentation bugs that result in blank action sheets.
@MainActor
public enum ShareSheetPresenter {
    public static func present(items: [Any]) {
        guard let scene = UIApplication.shared.connectedScenes.first(where: { $0.activationState == .foregroundActive }) as? UIWindowScene,
              let window = scene.windows.first(where: { $0.isKeyWindow }) ?? scene.windows.first,
              let rootVC = window.rootViewController else { return }

        var topVC = rootVC
        while let presented = topVC.presentedViewController {
            topVC = presented
        }

        // Re-entrancy guard: a rapid double-tap on Share must not attempt a
        // second present over the already-presented activity sheet (UIKit
        // logs "Attempt to present ... while already presenting" and drops
        // the second sheet).
        if topVC is UIActivityViewController || topVC.presentedViewController is UIActivityViewController {
            return
        }

        let activityVC = UIActivityViewController(activityItems: items, applicationActivities: nil)
        if let popover = activityVC.popoverPresentationController {
            popover.sourceView = topVC.view
            popover.sourceRect = CGRect(x: topVC.view.bounds.midX, y: topVC.view.bounds.midY, width: 0, height: 0)
            popover.permittedArrowDirections = []
        }
        activityVC.completionWithItemsHandler = { _, _, _, _ in
            for item in items {
                if let url = item as? URL, url.path.contains("/tmp/") || url.path.contains(NSTemporaryDirectory()) {
                    try? FileManager.default.removeItem(at: url)
                }
            }
        }
        topVC.present(activityVC, animated: true)
    }
}

extension View {
    /// Keeps a stable view identity across toggles (no subtree/pager rebuild).
    func grayscaleIf(_ active: Bool) -> some View {
        grayscale(active ? 1.0 : 0.0)
    }
}


