import Foundation
import Observation

public protocol Notifier: Sendable {
    /// `itemId` is what clicking the notification should open in the app.
    func notify(title: String, body: String, itemId: Int?)
}

public extension Notifier {
    func notify(title: String, body: String) { notify(title: title, body: body, itemId: nil) }
}

/// The items to announce: those whose id was not in the previous list. The first load (previous == nil) announces nothing.
public func newIds(previous: Set<Int>?, current: [QueueItem]) -> [QueueItem] {
    guard let previous else { return [] }
    return current.filter { !previous.contains($0.id) }
}

@MainActor @Observable
public final class ReviewModel {
    public private(set) var items: [QueueItem] = []
    public private(set) var paused = ""
    public var selection: Set<Int> = []
    public private(set) var focus: Int?
    public private(set) var detail: ItemDetail?
    public private(set) var banner: String?
    public private(set) var busy = false
    public private(set) var verifying: Set<Int> = []
    public private(set) var log: [String] = []

    private let client: CLIClient?
    private let notifier: Notifier
    private var seen: Set<Int>?
    private var bannerFromRefresh = false

    public init(client: CLIClient?, notifier: Notifier) { self.client = client; self.notifier = notifier }

    public func dismissBanner() { banner = nil }

    private func append(_ line: String) { log.append(line); if log.count > 200 { log.removeFirst(log.count - 200) } }

    // MARK: Reading

    public func refresh() async {
        guard let client else { banner = CLIError.notFound.localizedDescription; bannerFromRefresh = true; return }
        do {
            let q = try await client.queue()
            let fresh = newIds(previous: seen, current: q.items)
            seen = Set(q.items.map(\.id))
            items = q.items
            paused = q.paused
            selection = selection.intersection(seen!)
            if let f = focus, !seen!.contains(f) { focus = nil; detail = nil }
            if bannerFromRefresh { banner = nil }
            if let f = focus { await select(f) }   // the open detail always matches what Approve would act on
            for i in fresh {
                notifier.notify(title: i.isEscalated ? "!\(i.mrIid) needs you" : "!\(i.mrIid) is ready for approval",
                                body: i.reason.isEmpty ? "Item \(i.id)" : "Item \(i.id): \(i.reason)", itemId: i.id)
            }
        } catch {
            banner = error.localizedDescription; bannerFromRefresh = true   // keep the last good list
        }
    }

    public func select(_ id: Int) async {
        guard let client else { return }
        focus = id
        do {
            let d = try await client.show(id)
            if focus == id { detail = d }
        } catch {
            banner = error.localizedDescription; bannerFromRefresh = false   // the previous detail stays
        }
    }

    // MARK: Deciding (one at a time; each acts on exactly the item it names)

    private func perform(_ label: String, _ op: (CLIClient) async throws -> String) async {
        guard let client else { return }
        guard !busy else { append("✗ ignored: another command is still running"); return }
        busy = true
        defer { busy = false }
        append("$ mr-agent \(label)")
        do {
            let out = try await op(client)
            append(out.isEmpty ? "ok" : out)
            banner = nil
        } catch {
            append("✗ \(error.localizedDescription)")
            banner = error.localizedDescription; bannerFromRefresh = false
        }
        await refresh()
    }

    public func approveSelected() async {
        let ids = selection.sorted()
        guard !ids.isEmpty else { return }
        await perform("approve " + ids.map(String.init).joined(separator: " ")) { try await $0.approve(ids) }
    }

    public func approve(_ id: Int, editedReply: String? = nil) async {
        var file: URL?
        if let text = editedReply {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent("mr-agent-reply-\(UUID().uuidString).txt")
            do { try text.write(to: url, atomically: true, encoding: .utf8) } catch {
                banner = "Cannot write the edited reply: \(error.localizedDescription)"; return
            }
            file = url
        }
        defer { if let file { try? FileManager.default.removeItem(at: file) } }
        await perform("approve \(id)" + (file == nil ? "" : " --reply-file …")) { try await $0.approve([id], replyFile: file) }
    }

    public func reject(_ id: Int, note: String = "") async {
        await perform("reject \(id)" + (note.isEmpty ? "" : " --note …")) { try await $0.reject(id, note: note) }
    }
    public func skip(_ id: Int, note: String = "") async {
        await perform("skip \(id)" + (note.isEmpty ? "" : " --note …")) { try await $0.skip(id, note: note) }
    }
    public func implement(_ id: Int) async { await perform("implement \(id)") { try await $0.implement(id) } }
    public func retry(_ id: Int, guidance: String) async {
        guard !guidance.trimmingCharacters(in: .whitespaces).isEmpty else { banner = "Retry needs guidance for the next attempt."; bannerFromRefresh = false; return }
        await perform("retry \(id) --guidance …") { try await $0.retry(id, guidance: guidance) }
    }
    /// ui-verify is a long build: it runs beside other decisions instead of blocking them (the CLI guards its own claim).
    public func uiVerify(_ id: Int, platform: String? = nil) async {
        guard let client, let item = items.first(where: { $0.id == id }), !verifying.contains(id) else { return }
        verifying.insert(id)
        defer { verifying.remove(id) }
        append("$ mr-agent ui-verify \(item.mrIid) --item \(id)" + (platform.map { " --platform \($0)" } ?? ""))
        do {
            let out = try await client.uiVerify(mr: item.mrIid, project: item.projectId, item: id, platform: platform)
            append(out.isEmpty ? "ok" : out)
        } catch {
            append("✗ \(error.localizedDescription)")
            banner = error.localizedDescription; bannerFromRefresh = false
        }
        await refresh()
    }

    /// The command box: the same commands as the buttons, as text.
    public func runCommand(_ line: String) async {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        if trimmed.lowercased() == "help" { append("Commands: approve ID | reject ID [reason] | skip ID [reason] | implement ID | retry ID guidance | ui-verify ID"); return }
        guard let c = parseCommand(trimmed) else { append("✗ not a command: \(trimmed). Type help."); return }
        guard items.contains(where: { $0.id == c.id }) else { append("✗ item \(c.id) is not in the queue"); return }
        switch c.kind {
        case .approve: await approve(c.id)
        case .reject: await reject(c.id, note: c.text)
        case .skip: await skip(c.id, note: c.text)
        case .implement: await implement(c.id)
        case .retry: await retry(c.id, guidance: c.text)
        case .uiVerify: await uiVerify(c.id)
        }
    }
}
