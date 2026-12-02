import Foundation
import Testing
@testable import MrAgentKit

@MainActor @Suite struct CleanupModelTests {
    func make(_ handler: @escaping @Sendable ([String]) throws -> CommandResult) -> (CleanupModel, FakeRunner, RecordingNotifier) {
        let r = FakeRunner(handler)
        let n = RecordingNotifier()
        return (CleanupModel(client: CLIClient(executable: fakeExe, runner: r), notifier: n), r, n)
    }

    @Test func decodesTheRealCliFixture() throws {
        let l = try JSONCoding.decoder().decode(CleanList.self, from: fixture("clean"))
        #expect(l.candidates.map(\.id) == ["129-597", "129-601"])
        #expect(l.candidates[0].safe && l.candidates[0].states == ["DONE": 1] && l.candidates[0].kind == "finished")
        #expect(!l.candidates[1].safe && l.candidates[1].reason.contains("uncommitted"))
    }

    @Test func clientUsesExactArguments() async throws {
        let r = FakeRunner { args in args[0] == "clean" && args.contains("--json") ? try okJSON("clean") : ok("Deleted 129-597.") }
        let c = CLIClient(executable: fakeExe, runner: r)
        _ = try await c.cleanCandidates()
        _ = try await c.deleteWorktrees(["129-597", "129-601"])
        #expect(r.calls.map(\.args) == [["clean", "--json"], ["clean", "--yes", "129-597", "129-601"]])
    }

    @Test func firstLoadIsSilentAndANewSafeWorktreeNotifiesOnce() async throws {
        let list = Box(try okJSON("clean"))
        let (m, _, n) = make { _ in list.value }
        await m.refresh()
        #expect(m.items.count == 2 && n.sent.isEmpty && m.safeItems.map(\.id) == ["129-597"])
        await m.refresh()
        #expect(n.sent.isEmpty)
        list.value = ok(#"{"candidates":[{"id":"129-700","project_id":129,"mr_iid":700,"kind":"orphan","bytes":2000000,"states":{},"safe":true,"reason":"","path":"/x/129-700"}]}"#)
        await m.refresh(); await m.refresh()
        #expect(n.sent.count == 1 && n.sent[0].1.contains("2 MB"))
    }

    @Test func unsafeRowsCanNotBeDeletedFromTheModel() async throws {
        let (m, r, _) = make { _ in try okJSON("clean") }
        await m.refresh()
        await m.delete("129-601")
        #expect(m.banner?.contains("uncommitted") == true && !r.calls.contains { $0.args.contains("--yes") })
    }

    @Test func deleteRunsOneCommandThenRefreshes() async throws {
        let (m, r, _) = make { args in args.contains("--yes") ? ok("Deleted 129-597.") : try okJSON("clean") }
        await m.refresh()
        await m.delete("129-597")
        #expect(r.calls.map(\.args).last == ["clean", "--json"] && r.calls.map(\.args).contains(["clean", "--yes", "129-597"]))
        #expect(m.message == "Deleted 129-597.")
    }

    @Test func deleteAllSafeSendsOnlySafeIds() async throws {
        let (m, r, _) = make { args in args.contains("--yes") ? ok("done") : try okJSON("clean") }
        await m.refresh()
        await m.deleteAllSafe()
        #expect(r.calls.map(\.args).contains(["clean", "--yes", "129-597"]))
        #expect(m.safeBytes == m.items.first!.bytes)
    }

    @Test func aRefusalShowsTheCliMessageAndStillRefreshes() async throws {
        let (m, r, _) = make { args in
            args.contains("--yes") ? CommandResult(status: 1, stdout: "", stderr: "Error: 129-597 was not deleted: it has uncommitted changes") : try okJSON("clean") }
        await m.refresh()
        await m.delete("129-597")
        #expect(m.banner == "Error: 129-597 was not deleted: it has uncommitted changes" && r.calls.last?.args == ["clean", "--json"])
    }

    @Test func deletesAreSerialised() async throws {
        let (m, r, _) = make { args in args.contains("--yes") ? ok("done") : try okJSON("clean") }
        r.delayFor = { $0.contains("--yes") ? 120_000_000 : 0 }
        await m.refresh()
        async let a: Void = m.delete("129-597")
        try? await Task.sleep(nanoseconds: 30_000_000)
        await m.deleteAllSafe()
        await a
        #expect(r.calls.filter { $0.args.contains("--yes") }.count == 1)
    }
}

final class Box: @unchecked Sendable {
    private let lock = NSLock()
    private var v: CommandResult
    init(_ v: CommandResult) { self.v = v }
    var value: CommandResult { get { lock.lock(); defer { lock.unlock() }; return v } set { lock.lock(); v = newValue; lock.unlock() } }
}
