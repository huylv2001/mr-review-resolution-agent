import SwiftUI
import AppKit
import MrAgentKit
import UserNotifications

/// Posts macOS notifications. Only works inside a real .app bundle; `swift run` has none, so it stays silent there.
struct SystemNotifier: Notifier {
    static var available: Bool { Bundle.main.bundleURL.pathExtension == "app" }

    init() {
        guard Self.available else { return }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    func notify(title: String, body: String) {
        guard Self.available, UserDefaults.standard.object(forKey: "notifyNewItems") as? Bool ?? true else { return }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
    }
}

@MainActor @Observable
final class AppState {
    var review: ReviewModel
    var agent: AgentModel
    var setup: SetupModel
    var cliURL: URL?
    private(set) var cliPath: String
    var refreshSeconds: Int { didSet { UserDefaults.standard.set(refreshSeconds, forKey: "refreshSeconds") } }
    private let notifier = SystemNotifier()
    private var loop: Task<Void, Never>?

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
        startLoop()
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
        Task { await refreshAll(); await setup.load(); await setup.test() }
    }

    func refreshAll() async {
        await review.refresh()
        await agent.refresh()
    }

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
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        HStack(spacing: 3) {
            Image(systemName: state.review.paused.isEmpty ? "tray" : "pause.circle")
            if !state.review.items.isEmpty { Text("\(state.review.items.count)") }
        }
        .task {
            if CommandLine.arguments.contains("--show-window") {   // used by `scripts/build-mac-app.sh` checks and screenshots
                NSApp.activate(ignoringOtherApps: true)
                openWindow(id: "main")
            }
        }
    }
}

@main
struct MrAgentBarApp: App {
    @State private var state = AppState()

    var body: some Scene {
        MenuBarExtra {
            MenuView(state: state)
        } label: {
            BarLabel(state: state)
        }
        .menuBarExtraStyle(.window)

        Window("mr-agent", id: "main") {
            MainView(state: state)
                .frame(minWidth: 880, minHeight: 600)
        }
    }
}
