import SwiftUI
import MrAgentKit

struct CleanupView: View {
    @Bindable var state: AppState
    @State private var asking: CleanCandidate?
    @State private var askingAll: [CleanCandidate] = []

    private func size(_ bytes: Int) -> String { ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file) }

    var body: some View {
        let model = state.cleanup
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Banner(text: model.banner)
                if let m = model.message { Text(verbatim: m).foregroundStyle(.green) }
                Text("Worktrees of merge requests whose items are all finished, build copies a crashed UI check left behind, and the rebuildable part of the build cache (downloaded packages are kept). Nothing is deleted until you approve it here; a worktree with unsaved work is kept.")
                    .foregroundStyle(.secondary)
                if model.items.isEmpty {
                    Text("Nothing to clean 🎉").foregroundStyle(.secondary).padding(.vertical, 20)
                } else {
                    HStack {
                        Text("\(model.safeItems.count) can be deleted · \(size(model.safeBytes))").font(.headline)
                        Spacer()
                        Button("Delete all safe…") { askingAll = model.safeItems }.disabled(model.safeItems.isEmpty || model.busy)
                        Button { Task { await model.refresh(fetch: true) } } label: { Image(systemName: "arrow.clockwise") }
                    }
                    ForEach(model.items) { c in
                        HStack(alignment: .top) {
                            VStack(alignment: .leading, spacing: 2) {
                                HStack {
                                    Text(verbatim: c.title).bold()
                                    Text(size(c.bytes))
                                    Text(c.kind).font(.caption2).padding(.horizontal, 5).background(.quaternary, in: .capsule)
                                    Text(verbatim: c.states.sorted(by: { $0.key < $1.key }).map { "\($0.value) \($0.key)" }.joined(separator: ", "))
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                Text(verbatim: c.path).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary).textSelection(.enabled)
                                if !c.safe { Text(verbatim: "Kept: \(c.reason)").font(.caption).foregroundStyle(.orange) }
                            }
                            Spacer()
                            Button("Delete…") { asking = c }.disabled(!c.safe || model.busy)
                        }
                        .padding(10).background(.quaternary.opacity(0.3), in: .rect(cornerRadius: 8))
                    }
                }
                if model.busy { ProgressView().controlSize(.small) }
            }
            .padding(20)
        }
        .confirmationDialog("Delete this worktree?", isPresented: Binding(get: { asking != nil }, set: { if !$0 { asking = nil } }), presenting: asking) { c in
            Button("Delete \(c.id)", role: .destructive) { Task { await model.delete(c.id) } }
        } message: { c in
            Text(verbatim: "\(c.path)\n\(size(c.bytes)) will be removed, with the local branch mr-agent/\(c.id). Your GitLab branch is not touched.")
        }
        .confirmationDialog("Delete all safe worktrees?", isPresented: Binding(get: { !askingAll.isEmpty }, set: { if !$0 { askingAll = [] } }), presenting: askingAll) { list in
            Button("Delete \(list.count) worktrees (\(size(list.reduce(0) { $0 + $1.bytes })))", role: .destructive) {
                Task { await model.deleteAllSafe(ids: list.map(\.id)) }
            }
        } message: { list in
            Text(verbatim: list.map { "!\($0.mrIid)" }.joined(separator: ", ") + "\nThe local branches are removed too; GitLab is not touched.")
        }
    }
}
