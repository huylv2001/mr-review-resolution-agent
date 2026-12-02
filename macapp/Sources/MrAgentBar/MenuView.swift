import SwiftUI
import AppKit
import MrAgentKit

struct MenuView: View {
    @Bindable var state: AppState
    @Environment(\.openWindow) private var openWindow

    private func open(_ id: Int? = nil) {
        NSApp.activate(ignoringOtherApps: true)
        openWindow(id: "main")
        if let id { state.review.selection = [id]; Task { await state.review.select(id) } }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let b = state.review.banner {
                Text(b).font(.caption).foregroundStyle(.orange).padding(10)
                Divider()
            }
            if !state.review.paused.isEmpty {
                Text("Agent paused (\(state.review.paused))").font(.caption).padding(10)
                Divider()
            }
            if state.review.items.isEmpty {
                Text("Nothing waiting for you").foregroundStyle(.secondary).padding(12)
            } else {
                ForEach(state.review.items) { item in
                    Button { open(item.id) } label: {
                        VStack(alignment: .leading, spacing: 2) {
                            HStack {
                                Text("!\(item.mrIid)").bold()
                                Text(item.category ?? "").foregroundStyle(.secondary)
                                if item.uiChange { Text("UI").font(.caption2).padding(.horizontal, 4).background(.blue.opacity(0.2), in: .capsule) }
                                if item.isEscalated { Text("needs you").font(.caption2).padding(.horizontal, 4).background(.red.opacity(0.2), in: .capsule) }
                            }
                            Text(item.reason).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 12).padding(.vertical, 6)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
            Divider()
            HStack {
                Button("Open Review Window") { open() }
                Button("Refresh") { Task { await state.refreshAll() } }
                Spacer()
                Button("Quit") { NSApp.terminate(nil) }
            }
            .padding(10)
        }
        .frame(width: 340)
    }
}
