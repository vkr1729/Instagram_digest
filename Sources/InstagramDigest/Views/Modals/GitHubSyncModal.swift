import SwiftUI
import SwiftData

public struct GitHubSyncModal: View {
    @Binding public var repo: String
    @Binding public var pat: String
    public let localBookmarks: [BookmarkItem]
    public let context: ModelContext
    public var onSuccess: (String) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var isSyncing: Bool = false
    @State private var errorMessage: String? = nil
    @State private var successMessage: String? = nil
    @State private var syncProgress: (current: Int, total: Int)? = nil
    @State private var dismissTask: Task<Void, Never>? = nil

    public init(
        repo: Binding<String>,
        pat: Binding<String>,
        localBookmarks: [BookmarkItem],
        context: ModelContext,
        onSuccess: @escaping (String) -> Void
    ) {
        self._repo = repo
        self._pat = pat
        self.localBookmarks = localBookmarks
        self.context = context
        self.onSuccess = onSuccess
    }

    private var isRepoFormatValid: Bool {
        let cleaned = GitHubBookmarkSyncService.sanitizeRepo(repo)
        let parts = cleaned.split(separator: "/")
        return parts.count == 2 && !parts[0].isEmpty && !parts[1].isEmpty && !cleaned.contains(" ")
    }

    private var canSync: Bool {
        !isSyncing && isRepoFormatValid && !pat.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    public var body: some View {
        NavigationStack {
            Form {
                Section(
                    header: Text("GitHub Bookmark Repository").foregroundColor(.white.opacity(0.6)),
                    footer: Group {
                        if !repo.isEmpty && !isRepoFormatValid {
                            Text("Repository must be in owner/repo format (e.g. username/my-repo)")
                                .foregroundColor(.orange)
                                .font(.system(size: 11))
                        }
                    }
                ) {
                    TextField("owner/repo (e.g. vkreddy1729-ops/ig-bookmarks)", text: $repo)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                        .accessibilityIdentifier("GitHubRepoField")
                }
                .listRowBackground(Color.white.opacity(0.08))

                Section(
                    header: Text("Personal Access Token (PAT)").foregroundColor(.white.opacity(0.6)),
                    footer: Text("Requires repo / contents read & write permissions.").foregroundColor(.white.opacity(0.4))
                ) {
                    SecureField("ghp_... or gho_...", text: $pat)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                        .accessibilityIdentifier("GitHubPATField")
                }
                .listRowBackground(Color.white.opacity(0.08))

                if let err = errorMessage {
                    Section {
                        Text(err)
                            .font(.system(size: 13))
                            .foregroundColor(.red)
                    }
                    .listRowBackground(Color.red.opacity(0.12))
                }

                if let success = successMessage {
                    Section {
                        Text(success)
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundColor(.green)
                    }
                    .listRowBackground(Color.green.opacity(0.12))
                }

                Section {
                    Button {
                        performSync()
                    } label: {
                        HStack {
                            Spacer()
                            if isSyncing {
                                if let p = syncProgress, p.total > 0 {
                                    ProgressView(value: Double(p.current), total: Double(p.total))
                                        .tint(.white)
                                        .frame(width: 80)
                                        .padding(.trailing, 8)
                                    Text("Syncing (\(p.current)/\(p.total))...")
                                        .fontWeight(.bold)
                                } else {
                                    ProgressView()
                                        .tint(.white)
                                        .padding(.trailing, 8)
                                    Text("Syncing...")
                                        .fontWeight(.bold)
                                }
                            } else {
                                Image(systemName: "arrow.triangle.2.circlepath")
                                Text("Sync Bookmarks Now")
                                    .fontWeight(.bold)
                            }
                            Spacer()
                        }
                    }
                    .foregroundColor(.white)
                    .disabled(!canSync)
                    .accessibilityIdentifier("GitHubSyncButton")
                }
                .listRowBackground(canSync ? Color.cyan.opacity(0.8) : Color.white.opacity(0.12))
            }
            .scrollContentBackground(.hidden)
            .background(Color.black.ignoresSafeArea())
            .navigationTitle("GitHub Bookmark Sync")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("Close") {
                        dismissTask?.cancel()
                        dismiss()
                    }
                    .foregroundColor(.white.opacity(0.8))
                    .accessibilityIdentifier("GitHubCloseButton")
                }
            }
            .onDisappear {
                dismissTask?.cancel()
            }
        }
    }

    private func performSync() {
        repo = GitHubBookmarkSyncService.sanitizeRepo(repo)
        pat = pat.trimmingCharacters(in: .whitespacesAndNewlines)
        guard canSync else { return }
        isSyncing = true
        errorMessage = nil
        successMessage = nil
        syncProgress = nil

        Task { @MainActor in
            do {
                let result = try await GitHubBookmarkSyncService.shared.syncWithGitHub(
                    repo: repo,
                    pat: pat,
                    localBookmarks: localBookmarks,
                    context: context,
                    onProgress: { current, total in
                        Task { @MainActor in
                            self.syncProgress = (current, total)
                        }
                    }
                )
                isSyncing = false
                successMessage = result.message
                onSuccess(result.message)
                dismissTask = Task { @MainActor in
                    try? await Task.sleep(nanoseconds: 1_200_000_000)
                    if !Task.isCancelled {
                        dismiss()
                    }
                }
            } catch {
                isSyncing = false
                errorMessage = error.localizedDescription
            }
        }
    }
}
