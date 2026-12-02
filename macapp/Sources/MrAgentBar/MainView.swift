import SwiftUI
import MrAgentKit

struct MainView: View {
    @Bindable var state: AppState

    var body: some View {
        TabView {
            ReviewView(state: state).tabItem { Label("Review", systemImage: "checkmark.bubble") }
            AgentView(state: state).tabItem { Label("Agent", systemImage: "bolt.horizontal") }
            SetupView(state: state).tabItem { Label("Setup", systemImage: "gearshape") }
            CommandsView().tabItem { Label("Commands", systemImage: "terminal") }
        }
        .padding(.top, 6)
    }
}

struct Banner: View {
    let text: String?
    var body: some View {
        if let text {
            Text(text).font(.callout).padding(8).frame(maxWidth: .infinity, alignment: .leading)
                .background(.orange.opacity(0.15), in: .rect(cornerRadius: 8)).textSelection(.enabled)
        }
    }
}

struct CommandsView: View {
    private let rows: [(String, String, String)] = [
        ("See the queue", "mr-agent queue", "list on the left of Review"),
        ("See details", "mr-agent show 29", "select an item"),
        ("Approve", "mr-agent approve 29", "Approve"),
        ("Approve with an edited reply", "mr-agent approve 29 --reply-file reply.txt", "Edit reply & approve…"),
        ("Reject with a reason", "mr-agent reject 31 --note \"reason\"", "Reject…"),
        ("Skip", "mr-agent skip 33", "Skip…"),
        ("Implement an escalated suggestion", "mr-agent implement 33", "Implement"),
        ("Retry with guidance", "mr-agent retry 29 --guidance \"hint\"", "Retry…"),
        ("Capture UI evidence", "mr-agent ui-verify 552 --item 29", "ui-verify"),
        ("Start, stop the agent", "mr-agent start · mr-agent stop", "Agent tab"),
        ("Pause, resume", "mr-agent pause · mr-agent resume", "Agent tab"),
        ("Token usage", "mr-agent status · mr-agent cost", "Agent tab"),
        ("Check the setup", "mr-agent doctor", "Setup › Test connection"),
        ("Change settings", "mr-agent config show|apply", "Setup tab"),
    ]
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                Text("Every button runs one of these commands; nothing else touches your data.").foregroundStyle(.secondary)
                Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 8) {
                    GridRow { Text("Task").bold(); Text("CLI command").bold(); Text("In the app").bold() }
                    Divider()
                    ForEach(rows, id: \.1) { r in
                        GridRow {
                            Text(r.0)
                            Text(r.1).font(.system(.body, design: .monospaced)).textSelection(.enabled)
                            Text(r.2).foregroundStyle(.secondary)
                        }
                    }
                }
                Text("In the Review tab's command box you can type: approve ID · reject ID [reason] · skip ID [reason] · implement ID · retry ID guidance · ui-verify ID")
                    .font(.callout).foregroundStyle(.secondary)
            }
            .padding(20)
        }
    }
}
