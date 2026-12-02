# Deep Review — 2026-12-02 (all-reels mode, iOS 27, B&W icon, grayscale default)

Scope: the new `DIGEST_MODE=all` pipeline path plus the whole codebase, reviewed
along these dimensions: correctness, concurrency, security, resilience,
performance, config consistency, platform (iOS 27 / Xcode 27) and tests.
The iOS sources were compiled against the **iOS 27.2 SDK with Swift 6.4.2**
(xtool, Linux). Every diagnostic not caused by SwiftData macros was triaged.
Per AGENTS.md §5, the R2 pre-upload purge is intended behaviour and was not
reviewed as a defect.

## High — fixed

| ID | Finding | Location | Fix | Test |
|----|---------|----------|-----|------|
| H1 | All mode has no 150-reel floor. A mid-run login wall or soft block makes every enrichment unreadable (`ts==0`), and the run would publish a near-empty digest over the full week. | `main.py` all-mode enrichment loop | Added a global breaker: after `ENRICH_GLOBAL_FAIL_ABORT` (12) unreadable reels in a row across creators, the run banks an `enriched` checkpoint, alerts and exits 2. The live digest is untouched and a resume continues. | `test_all_mode_login_wall_aborts_instead_of_publishing_tiny_digest` |

## Medium — fixed

| ID | Finding | Location | Fix |
|----|---------|----------|-----|
| M1 | Xcode 27 build breaker: "unable to type-check this expression in reasonable time". | `DownloadAllSheet.swift:119` | Moved the interpolation into a typed `readySummary` property. |
| M2 | Data race. `AVPlayer.seek` completion handlers are `@Sendable` and run on an unspecified queue, yet they mutate `@MainActor` pool state (`rate`, milestones). | `AVPlayerPool.swift` (4 sites) | Added a `seekOnMain(_:to:before:after:_:)` helper that hops to the main actor. |
| M3 | Main-queue NotificationCenter and periodic-time-observer closures touch `@MainActor` state from nonisolated closures. These are warnings now and become errors in Swift 6 mode. | `AVPlayerPool.swift`, `AudioSessionCoordinator.swift`, `BookmarksSheet.swift` | Wrapped them in `MainActor.assumeIsolated`; all are registered with `queue: .main`. |
| M4 | APIs deprecated in iOS 27: the AVAudioSession interruption type/options and the `.AVPlayerItem*` notification constants. | `AudioSessionCoordinator.swift`, `AVPlayerPool.swift`, `BookmarksSheet.swift` | Moved to `AVAudioSession.didBecomeInactiveNotification` (ignoring `source == .app`) plus `resumptionRecommendationNotification` (`.shouldResume`, foreground only), and to `AVPlayerItem.didPlayToEndTimeNotification` / `failedToPlayToEndTimeNotification`. `.autocapitalization`/`.disableAutocorrection` became `.textInputAutocapitalization`/`.autocorrectionDisabled`. |
| M5 | The GitHub PAT (write access to the private bookmark repo) was stored in the plaintext UserDefaults plist, which is included in device backups. | `SettingsSheetView`, `BookmarksSheet`, `GitHubBookmarkSyncService` | New `GitHubCredentialStore`: Keychain storage with `AfterFirstUnlockThisDeviceOnly`, legacy value migrated on read, UserDefaults fallback when the Keychain is unavailable. Covered by Swift tests `GitHubCredentialStoreTests`. |
| M6 | Toggling grayscale rebuilt the whole feed and pager subtree, because the if/else `@ViewBuilder` changed view identity. | `InstagramDigestApp.swift` `grayscaleIf` | Replaced with `.grayscale(active ? 1 : 0)`, which keeps a stable identity. |
| M7 | The suggested-creator flag (`is_recommended`) was dropped during enrichment (rebuilt dicts), so clients could not tell suggested reels apart. | `extractor.py` per-reel enrichment | In all mode, `order_all_reels` re-tags by discovery handle (`source_handle`), excluding creators you also follow. Ranked output is unchanged. |
| M9 | The Release device IPA was built with code-coverage instrumentation (`-profile-generate`), inherited from the scheme. That made the shipped binary slower and 15% larger (2.37 → 2.02 MB). | `.github/workflows/build-ipa.yml`, `project.yml` | `CLANG_ENABLE_CODE_COVERAGE=NO` and `CLANG_COVERAGE_MAPPING=NO` for Release. CI now fails if `__llvm_prf` sections are present or `minos` is not 27.0. |
| M8 | Swift 6.4 member-import visibility: `Combine` and `SwiftData` types were used without importing them. Warnings today, errors later. | `InstagramDigestApp.swift`, `SettingsSheetView.swift` | Added the explicit imports. |

## Low — listed, not fixed

- **L1** `_filter_seen_reel_ids` returns the pool unfiltered when every candidate is already seen (a torn-ledger guard). An immediate re-run can therefore republish the same reels.
- **L2** `local_server.py` sends `Access-Control-Allow-Origin: *` on site and video responses. A web page could read the local digest over loopback. Mitigations: 127.0.0.1-only bind, Host check, and browser private-network-access rules.
- **L3** `GH_PAGES_PAT` reaches `git -c http.extraheader=…` on the command line, so it is visible in the local process list during a push.
- **L4** `.env.example` does not document `PAGES_BASE_URL`, `MAX_CATEGORY_SHARE` or `MAX_FEED_BATCH_BYTES`.
- **L5** The iOS "Download Week (~3 GB)" label is static. All-mode weeks are about 5–6 GB.
- **L6** An all-mode ad-hoc run refused by the no-shrink floor leaves a `shortfall_paused` checkpoint. `resume_pending.sh` may retry it, and repeat the alert, within the 3 h TTL.
- **L7** Remaining Swift 5-mode warnings: unused `try?` results, and `BookmarkItem` (non-Sendable `@Model`) captured in KVO closures that already hop via `DispatchQueue.main`.
- **L8** Discovery reads only the first grid page, about 12 reels per creator. Creators who post more in a week are truncated; the run logs a warning listing them.
- **L9** `dist/ipa/*.ipa` is force-tracked despite `.gitignore`: 13.5 MB in HEAD and a 242 MiB pack.

## Verification

- Python: 592 passed, 1 skipped (CI subset). The local-only Playwright suites (`test_grid_view`, `test_bookmarks_ui`, `test_mobile_pwa_uat`) passed 30/30. 23 new all-mode tests are in `tests/test_digest_mode_all.py`.
- iOS: compiled against the iOS 27.2 SDK with Swift 6.4.2. Only SwiftData-macro cascades and the L7 warnings remain; SwiftData macros are unavailable on Linux. Full unit and UI tests run on the GitHub `xcode-27` runner.
