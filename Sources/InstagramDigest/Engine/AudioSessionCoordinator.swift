import Foundation
import AVFoundation
import UIKit

/// Coordinates system audio session, interruptions, route changes, and hardware resets.
@MainActor
public final class AudioSessionCoordinator: Sendable {
    public static let shared = AudioSessionCoordinator()

    private var interruptionDepth: Int = 0
    private var wasPlayingBeforeInterruption: Bool = false
    private var isSessionActive: Bool = false

    private init() {
        setupObservers()
    }

    /// Pre-configures the session category and mode lazily
    public func configureAudioSession() {
        let session = AVAudioSession.sharedInstance()
        do {
            // .allowBluetooth / .allowAirPlay are playAndRecord-only: with
            // .playback they make setCategory throw and leave .soloAmbient
            // (muted by the silent switch). A2DP + AirPlay are automatic here.
            try session.setCategory(.playback, mode: .moviePlayback, options: [.mixWithOthers])
        } catch {
            // Non-fatal at runtime; a regression here is caught by
            // EngineTests.testAudioSessionUsesPlaybackCategory in CI.
        }
    }

    /// Activates audio session when playback begins
    public func activateSession() {
        guard !isSessionActive else { return }
        configureAudioSession()
        do {
            try AVAudioSession.sharedInstance().setActive(true)
            isSessionActive = true
        } catch {
            // Audio activation failure
        }
    }

    /// Deactivates audio session with notification to other apps
    public func deactivateSession() {
        guard isSessionActive else { return }
        do {
            try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        } catch {
            // B8: deactivation often throws mid-interruption while the
            // session is effectively inactive either way. The flag must
            // clear regardless, or the next activateSession() early-returns
            // and video plays without audio.
        }
        isSessionActive = false
    }

    // MARK: - Notifications & Observers

    private func setupObservers() {
        // iOS 27 replaces the began/ended interruption pair with an
        // inactive notification (carrying who deactivated the session) and a
        // separate resumption recommendation.
        NotificationCenter.default.addObserver(
            forName: AVAudioSession.didBecomeInactiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            MainActor.assumeIsolated { self?.handleDidBecomeInactive(notification: notification) }
        }

        NotificationCenter.default.addObserver(
            forName: AVAudioSession.resumptionRecommendationNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            MainActor.assumeIsolated { self?.handleResumptionRecommendation(notification: notification) }
        }

        NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            MainActor.assumeIsolated { self?.handleRouteChange(notification: notification) }
        }

        NotificationCenter.default.addObserver(
            forName: AVAudioSession.mediaServicesWereResetNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            MainActor.assumeIsolated { self?.handleMediaServicesReset(notification: notification) }
        }

        NotificationCenter.default.addObserver(
            forName: AVAudioSession.silenceSecondaryAudioHintNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            MainActor.assumeIsolated { self?.handleSecondaryAudioHint(notification: notification) }
        }
    }

    private func handleDidBecomeInactive(notification: Notification) {
        // Our own deactivateSession() also posts this; only a system
        // deactivation (another app / phone call) is an interruption.
        if let context = notification.userInfo?[AVAudioSession.deactivationContextKey]
            as? AVAudioSession.DeactivationContext, context.source == .app {
            return
        }
        isSessionActive = false
        if interruptionDepth == 0 {
            wasPlayingBeforeInterruption = AVPlayerPool.shared.isPlaying
            if wasPlayingBeforeInterruption {
                AVPlayerPool.shared.pause()
            }
        }
        interruptionDepth += 1
    }

    private func handleResumptionRecommendation(notification: Notification) {
        interruptionDepth = 0
        guard wasPlayingBeforeInterruption else { return }
        wasPlayingBeforeInterruption = false
        guard let context = notification.userInfo?[AVAudioSession.resumptionContextKey]
                as? AVAudioSession.ResumptionContext else { return }
        // Never restart audio from the background (ghost audio); the
        // pool's foreground handler restores playback on return.
        if context.recommendation == .shouldResume,
           UIApplication.shared.applicationState == .active {
            activateSession()
            AVPlayerPool.shared.play()
        }
    }

    private func handleRouteChange(notification: Notification) {
        guard let userInfo = notification.userInfo,
              let reasonValue = userInfo[AVAudioSessionRouteChangeReasonKey] as? UInt,
              let reason = AVAudioSession.RouteChangeReason(rawValue: reasonValue) else {
            return
        }

        // On headphone unplug / Bluetooth disconnect, pause immediately and prevent accidental speaker resume
        if reason == .oldDeviceUnavailable {
            wasPlayingBeforeInterruption = false
            if AVPlayerPool.shared.isPlaying {
                AVPlayerPool.shared.pause()
            }
        }
    }

    private func handleMediaServicesReset(notification: Notification) {
        // Media server crashed: capture saved position and force current slot rebuild
        let savedPosition = AVPlayerPool.shared.currentTime
        configureAudioSession()
        isSessionActive = false
        activateSession()
        AVPlayerPool.shared.rebuildCurrentSlot(restoringTo: savedPosition)
    }

    private func handleSecondaryAudioHint(notification: Notification) {
        // Secondary audio hint
    }
}
