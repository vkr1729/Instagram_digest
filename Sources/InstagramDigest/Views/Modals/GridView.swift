import SwiftUI

/// 300-reel jump grid providing high-velocity discovery and Jump-to-N bulk watched marking.
public struct GridView: View {
    public let reels: [ReelItem]
    public let currentIndex: Int
    public let watchedReelIDs: Set<String>
    public var onSelectReel: (Int) -> Void
    public var weekID: String = "default_week"
    /// Rec 2 freshness caption, e.g. "Week of Sep 26 · updated 2 h ago".
    public var freshnessCaption: String = ""
    public var hideRanks: Bool = false
    public var title: String = "All Reels"
    @AppStorage("ig_digest_grayscale_mode") private var isGrayscale: Bool = true
    @Environment(\.dismiss) private var dismiss

    private let columns = [
        GridItem(.flexible(), spacing: 2),
        GridItem(.flexible(), spacing: 2),
        GridItem(.flexible(), spacing: 2)
    ]
    /// Chrono (newest-first by takenAt) or rank order. Rank is the default
    /// digest (manifest) order; chrono is the neutrality-mode override.
    public var sortOrder: String = "rank"

    private var displayReels: [(offset: Int, reel: ReelItem)] {
        let indexed = Array(reels.enumerated()).map { (offset: $0.offset, reel: $0.element) }
        if sortOrder == "chrono" {
            return indexed.sorted {
                ($0.reel.takenAt ?? .distantPast) > ($1.reel.takenAt ?? .distantPast)
            }
        }
        return indexed
    }

    public init(
        reels: [ReelItem],
        currentIndex: Int,
        watchedReelIDs: Set<String>,
        weekID: String = "default_week",
        freshnessCaption: String = "",
        hideRanks: Bool = false,
        sortOrder: String = "rank",
        title: String = "All Reels",
        onSelectReel: @escaping (Int) -> Void
    ) {
        self.reels = reels
        self.currentIndex = currentIndex
        self.watchedReelIDs = watchedReelIDs
        self.weekID = weekID
        self.freshnessCaption = freshnessCaption
        self.hideRanks = hideRanks
        self.sortOrder = sortOrder
        self.title = title
        self.onSelectReel = onSelectReel
    }

    public var body: some View {
        NavigationStack {
            ZStack {
                Color.black.ignoresSafeArea()

                ScrollView {
                    LazyVGrid(columns: columns, spacing: 2) {
                        ForEach(displayReels, id: \.reel.id) { index, reel in
                            let isWatched = watchedReelIDs.contains(reel.id)
                            let isCurrent = index == currentIndex

                            Button {
                                onSelectReel(index)
                                dismiss()
                            } label: {
                                Color.clear
                                    .aspectRatio(9/16, contentMode: .fit)
                                    .overlay(
                                        ZStack(alignment: .bottomLeading) {
                                            // Thumbnail (prefers offline cache from Download All)
                                            AsyncThumbnailView(url: reel.thumbnailUrl, reelID: reel.id, weekID: weekID)
                                                .aspectRatio(9/16, contentMode: .fill)
                                                .clipped()
                                                .opacity(isWatched ? 0.6 : 1.0)

                                            // Gradient overlay
                                            LinearGradient(
                                                colors: [Color.clear, Color.black.opacity(0.8)],
                                                startPoint: .top,
                                                endPoint: .bottom
                                            )

                                            // Content overlays
                                            VStack(alignment: .leading, spacing: 2) {
                                                HStack {
                                                    if !hideRanks {
                                                        Text(reel.rankDisplay)
                                                            .font(.system(size: 11, weight: .bold))
                                                            .foregroundColor(.white)
                                                            .padding(.horizontal, 6)
                                                            .padding(.vertical, 2)
                                                            .background(isCurrent ? Color.cyan : Color.black.opacity(0.6))
                                                            .clipShape(Capsule())
                                                    }

                                                    Spacer()

                                                    if isWatched {
                                                        Image(systemName: "checkmark.circle.fill")
                                                            .font(.system(size: 12))
                                                            .foregroundColor(.green)
                                                    }
                                                }

                                                Spacer()

                                                Text("@\(reel.creatorHandle)")
                                                    .font(.system(size: 11, weight: .semibold))
                                                    .foregroundColor(.white)
                                                    .lineLimit(1)
                                            }
                                            .padding(6)
                                        }
                                    )
                                    .clipped()
                                    .overlay(
                                        Rectangle()
                                            .stroke(isCurrent ? Color.cyan : Color.clear, lineWidth: 2)
                                    )
                            }
                            .accessibilityIdentifier("GridReelItem_\(index)")
                        }
                    }
                    .padding(.vertical, 2)
                }
            }
            .grayscaleIf(isGrayscale)
            .navigationTitle("\(title) (\(reels.count))")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .principal) {
                    if !freshnessCaption.isEmpty {
                        Text(freshnessCaption)
                            .font(.system(size: 11))
                            .foregroundColor(.white.opacity(0.6))
                            .accessibilityIdentifier("GridFreshnessCaption")
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") {
                        dismiss()
                    }
                    .foregroundColor(.white)
                    .accessibilityIdentifier("GridDoneButton")
                }
            }
        }
    }
}
