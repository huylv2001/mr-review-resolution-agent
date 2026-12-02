import Foundation
import Observation

@MainActor @Observable
public final class CleanupModel {
    public private(set) var items: [CleanCandidate] = []
    public private(set) var banner: String?
    public private(set) var message: String?
    public private(set) var busy = false
    private let client: CLIClient?

    public init(client: CLIClient?) { self.client = client }

    public var safeItems: [CleanCandidate] { items.filter(\.safe) }
    public var safeBytes: Int { safeItems.reduce(0) { $0 + $1.bytes } }

    /// `fetch` refreshes the remote refs first (slower, accurate): the refresh button uses it, the background poll does not.
    /// The agent itself announces new deletable worktrees, so the app does not notify.
    public func refresh(fetch: Bool = false) async {
        guard let client else { return }
        do {
            items = try await client.cleanCandidates(fetch: fetch)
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

    /// Deletes exactly the ids the user was shown and approved (a snapshot, so a list that changed since is not swept in).
    public func deleteAllSafe(ids: [String]) async {
        let allowed = Set(safeItems.map(\.id))
        let ids = ids.filter { allowed.contains($0) }
        guard !ids.isEmpty else { return }
        await run(ids)
    }

    private func run(_ ids: [String]) async {
        guard let client, !busy else { return }
        busy = true
        defer { busy = false }
        message = nil; banner = nil
        var refusal: String?
        do {
            message = try await client.deleteWorktrees(ids)
        } catch {
            refusal = error.localizedDescription
        }
        await refresh()
        if let refusal { banner = refusal }   // a successful refresh must not hide why the delete was refused
    }
}
