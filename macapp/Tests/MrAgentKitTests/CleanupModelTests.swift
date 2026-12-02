import Foundation
import Testing
@testable import MrAgentKit

@MainActor @Suite struct CleanupModelTests {
    func make(_ handler: @escaping @Sendable ([String]) throws -> CommandResult) -> (CleanupModel, FakeRunner) {
        let r = FakeRunner(handler)
        return (CleanupModel(client: CLIClient(executable: fakeExe, runner: r)), r)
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

    @Test func refreshWithFetchPassesTheFlagAndPlainRefreshDoesNot() async throws {
        let (m, r) = make { _ in try okJSON("clean") }
        await m.refresh()
        await m.refresh(fetch: true)
        #expect(r.calls.map(\.args) == [["clean", "--json"], ["clean", "--json", "--fetch"]])
    }

    @Test func unsafeRowsCanNotBeDeletedFromTheModel() async throws {
        let (m, r) = make { _ in try okJSON("clean") }
        await m.refresh()
        await m.delete("129-601")
        #expect(m.banner?.contains("uncommitted") == true && !r.calls.contains { $0.args.contains("--yes") })
    }

    @Test func deleteRunsOneCommandThenRefreshes() async throws {
        let (m, r) = make { args in args.contains("--yes") ? ok("Deleted 129-597.") : try okJSON("clean") }
        await m.refresh()
        await m.delete("129-597")
        #expect(r.calls.map(\.args).last == ["clean", "--json"] && r.calls.map(\.args).contains(["clean", "--yes", "129-597"]))
        #expect(m.message == "Deleted 129-597.")
    }

    @Test func deleteAllSafeSendsOnlySafeIds() async throws {
        let (m, r) = make { args in args.contains("--yes") ? ok("done") : try okJSON("clean") }
        await m.refresh()
        await m.deleteAllSafe(ids: ["129-597", "129-601"])   // 129-601 is unsafe and is dropped
        #expect(r.calls.map(\.args).contains(["clean", "--yes", "129-597"]))
        #expect(m.safeBytes == m.items.first!.bytes)
    }

    @Test func aRefusalShowsTheCliMessageAndStillRefreshes() async throws {
        let (m, r) = make { args in
            args.contains("--yes") ? CommandResult(status: 1, stdout: "", stderr: "Error: 129-597 was not deleted: it has uncommitted changes") : try okJSON("clean") }
        await m.refresh()
        await m.delete("129-597")
        #expect(m.banner == "Error: 129-597 was not deleted: it has uncommitted changes" && r.calls.last?.args == ["clean", "--json"])
    }

    @Test func deletesAreSerialised() async throws {
        let (m, r) = make { args in args.contains("--yes") ? ok("done") : try okJSON("clean") }
        r.delayFor = { $0.contains("--yes") ? 120_000_000 : 0 }
        await m.refresh()
        async let a: Void = m.delete("129-597")
        try? await Task.sleep(nanoseconds: 30_000_000)
        await m.deleteAllSafe(ids: ["129-597"])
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
