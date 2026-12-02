import Foundation
import Observation

@MainActor @Observable
public final class CleanupModel {
    public private(set) var items: [CleanCandidate] = []
    public private(set) var banner: String?
    public private(set) var message: String?
    public private(set) var busy = false
    private let client: CLIClient?
    private let notifier: Notifier
    private var seen: Set<String>?

    public init(client: CLIClient?, notifier: Notifier) { self.client = client; self.notifier = notifier }

    public var safeItems: [CleanCandidate] { items.filter(\.safe) }
    public var safeBytes: Int { safeItems.reduce(0) { $0 + $1.bytes } }

    public func refresh() async {
        guard let client else { return }
        do {
            let found = try await client.cleanCandidates()
            let safeIds = Set(found.filter(\.safe).map(\.id))
            let fresh = found.filter { $0.safe && !(seen?.contains($0.id) ?? true) }   // the first load announces nothing
            items = found
            seen = safeIds
            if !fresh.isEmpty {
                let mb = Double(fresh.reduce(0) { $0 + $1.bytes }) / 1_000_000
                notifier.notify(title: "Finished worktrees can be deleted",
                                body: "\(fresh.count) worktree(s), \(String(format: "%.0f", mb)) MB. Open mr-agent › Cleanup to approve.")
            }
            banner = nil
        } catch {
            banner = error.localizedDescription   // keep the last list
        }
    }

    /// Deletes one worktree the user approved. Unsafe rows are refused here too (the CLI would refuse them anyway).
    public func delete(_ id: String) async {
        guard let item = items.first(where: { $0.id == id }) else { return }
        guard item.safe else { banner = "\(id) was not deleted: \(item.reason)"; return }
        await run([id])
    }

    public func deleteAllSafe() async {
        let ids = safeItems.map(\.id)
        guard !ids.isEmpty else { return }
        await run(ids)
    }

    private func run(_ ids: [String]) async {
        guard let client, !busy else { return }
        busy = true
        defer { busy = false }
        var refusal: String?
        do {
            message = try await client.deleteWorktrees(ids)
        } catch {
            message = nil
            refusal = error.localizedDescription
        }
        await refresh()
        if let refusal { banner = refusal }   // a successful refresh must not hide why the delete was refused
    }
}
