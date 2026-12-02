import SwiftUI
import MrAgentKit

struct AgentView: View {
    @Bindable var state: AppState

    var body: some View {
        let agent = state.agent
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Banner(text: agent.banner)
                if let s = agent.status {
                    HStack(spacing: 8) {
                        Circle().fill(s.running ? Color.green : Color.gray).frame(width: 10, height: 10)
                        Text(s.running ? "Running (pid \(s.pid ?? 0))" : "Not running").font(.title3).bold()
                        if !s.paused.isEmpty { Text("Paused: \(s.paused)").foregroundStyle(.orange) }
                    }
                    HStack {
                        Button("▶ Start") { Task { await agent.start() } }.disabled(s.running)
                        Button("■ Stop") { Task { await agent.stop() } }.disabled(!s.running)
                        Button("⏸ Pause") { Task { await agent.pause() } }.disabled(!s.paused.isEmpty)
                        Button("⏵ Resume") { Task { await agent.resume() } }.disabled(s.paused.isEmpty)
                        if agent.busy { ProgressView().controlSize(.small) }
                    }
                    .disabled(agent.busy)
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Tokens today").font(.caption).foregroundStyle(.secondary)
                        ProgressView(value: agent.tokenFraction)
                        Text(s.tokensPerDay > 0 ? "\(s.tokensToday.formatted()) of \(s.tokensPerDay.formatted())" : "\(s.tokensToday.formatted())")
                            .font(.callout)
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Recent activity").font(.caption).foregroundStyle(.secondary)
                        if s.recent.isEmpty { Text("Nothing yet").foregroundStyle(.secondary) }
                        ForEach(Array(s.recent.enumerated()), id: \.offset) { _, a in
                            Text(verbatim: "\(Date(timeIntervalSince1970: a.ts).formatted(date: .omitted, time: .shortened))  item \(a.item): \(a.reason)")
                                .font(.system(.callout, design: .monospaced))
                        }
                    }
                    Text("The agent runs in the background with `mr-agent run`; its log is ~/.config/mr-agent/agent.log. If it needs a Claude login or API key from your shell, start it from Terminal instead.")
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    Text("Loading…").foregroundStyle(.secondary)
                }
            }
            .padding(20)
        }
    }
}
