import SwiftUI
import AppKit
import MrAgentKit
import UserNotifications

/// Posts macOS notifications. Only works inside a real .app bundle; `swift run` has none, so it stays silent there.
/// Clicking one brings the app forward and opens the item it announced (see `NotificationRouter`).
struct SystemNotifier: Notifier {
    static var available: Bool { Bundle.main.bundleURL.pathExtension == "app" }

    init() {
        guard Self.available else { return }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    func notify(title: String, body: String, itemId: Int?) {
        guard Self.available, UserDefaults.standard.object(forKey: "notifyNewItems") as? Bool ?? true else { return }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        if let itemId { content.userInfo = ["itemId": itemId] }
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
    }
}

/// Receives notification clicks. Without a delegate a click only activates the app and shows nothing in particular.
final class NotificationRouter: NSObject, UNUserNotificationCenterDelegate, @unchecked Sendable {
    var onOpen: (@MainActor (Int?) -> Void)?

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let id = response.notification.request.content.userInfo["itemId"] as? Int
        await MainActor.run { onOpen?(id) }
    }

    /// Show the banner even while the app is in front.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }
}

@MainActor @Observable
final class AppState {
    var review: ReviewModel
    var agent: AgentModel
    var setup: SetupModel
    var cleanup: CleanupModel
    var cliURL: URL?
    private(set) var cliPath: String
    var refreshSeconds: Int { didSet { UserDefaults.standard.set(refreshSeconds, forKey: "refreshSeconds") } }
    private let notifier = SystemNotifier()
    private var loop: Task<Void, Never>?
    /// Held for the life of the app: without it macOS App Nap stretches the poll timer of a background app to minutes.
    private let noNap = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep], reason: "Polling mr-agent for items that wait for you")
    private var activationObserver: NSObjectProtocol?
    private let router = NotificationRouter()
    /// The selected tab; set by `--tab=` at launch and by a notification click.
    var tab = CommandLine.arguments.first(where: { $0.hasPrefix("--tab=") }).map { String($0.dropFirst(6)) } ?? "review"
    /// Opens the main window when it was closed; set by the window itself the first time it appears.
    var openMainWindow: (() -> Void)?

    init() {
        let saved = UserDefaults.standard.string(forKey: "cliPath") ?? ""
        let url = locateCLI(saved: saved)
        let client = url.map { CLIClient(executable: $0) }
        cliPath = saved
        refreshSeconds = UserDefaults.standard.object(forKey: "refreshSeconds") as? Int ?? 30
        cliURL = url
        review = ReviewModel(client: client, notifier: notifier)
        agent = AgentModel(client: client)
        setup = SetupModel(client: client)
        cleanup = CleanupModel(client: client)
        if SystemNotifier.available {
            UNUserNotificationCenter.current().delegate = router
            router.onOpen = { [weak self] id in self?.open(item: id) }
        }
        startLoop()
        // Coming back to the app shows the latest list at once instead of waiting for the next poll.
        activationObserver = NotificationCenter.default.addObserver(forName: NSApplication.didBecomeActiveNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in await self?.review.refresh(); await self?.agent.refresh() }
        }
    }

    /// Applied on purpose (Apply / Return), never per keystroke: it replaces the models, so unsaved Setup edits are dropped.
    func setCLIPath(_ path: String) {
        guard path != cliPath else { return }
        cliPath = path
        UserDefaults.standard.set(path, forKey: "cliPath")
        rebuild()
    }

    private func rebuild() {
        let url = locateCLI(saved: cliPath)
        let client = url.map { CLIClient(executable: $0) }
        cliURL = url
        review = ReviewModel(client: client, notifier: notifier)
        agent = AgentModel(client: client)
        setup = SetupModel(client: client)
        cleanup = CleanupModel(client: client)
        Task { await refreshAll(); await setup.load(); await setup.test() }
    }

    /// A notification was clicked: show the window on the Review tab with that item open.
    func open(item id: Int?) {
        tab = "review"
        showMainWindow { openMainWindow?() }
        if let id { Task { await review.select(id) } }
    }

    func refreshAll() async {
        await review.refresh()
        await agent.refresh()
        if Date().timeIntervalSince(lastCleanupScan) > 300 {   // a scan walks every worktree: not on every poll
            lastCleanupScan = Date()
            await cleanup.refresh()
        }
    }

    private var lastCleanupScan = Date.distantPast

    private func startLoop() {
        loop = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.refreshAll()
                try? await Task.sleep(for: .seconds(max(5, self.refreshSeconds)))
            }
        }
    }

    var evidenceRoot: URL { defaultHome().appendingPathComponent("evidence") }
}

struct BarLabel: View {
    var state: AppState

    var body: some View {
        HStack(spacing: 3) {
            Image(systemName: state.review.paused.isEmpty ? "tray" : "pause.circle")
            if !state.review.items.isEmpty { Text("\(state.review.items.count)") }
        }
    }
}

/// Brings the main window to the front, or opens it. (A WindowGroup, so the window also appears at launch and when the
/// Dock icon is clicked: the menu bar icon can be hidden on a crowded menu bar.)
@MainActor func showMainWindow(open: () -> Void) {
    NSApp.activate(ignoringOtherApps: true)
    if let w = NSApp.windows.first(where: { $0.title == "mr-agent" && !($0 is NSPanel) }) {
        w.makeKeyAndOrderFront(nil)
    } else {
        open()
    }
}

@main
struct MrAgentBarApp: App {
    @State private var state = AppState()
    @Environment(\.openWindow) private var openWindow

    var body: some Scene {
        WindowGroup("mr-agent", id: "main") {
            MainView(state: state)
                .frame(minWidth: 880, minHeight: 600)
                .onAppear { state.openMainWindow = { openWindow(id: "main") } }
        }

        MenuBarExtra {
            MenuView(state: state)
        } label: {
            BarLabel(state: state)
        }
        .menuBarExtraStyle(.window)
    }
}
