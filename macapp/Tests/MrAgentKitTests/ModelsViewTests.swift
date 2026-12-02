import Foundation
import Testing
@testable import MrAgentKit

final class RecordingNotifier: Notifier, @unchecked Sendable {
    private let lock = NSLock()
    private var _sent: [(String, String)] = []
    var sent: [(String, String)] { lock.lock(); defer { lock.unlock() }; return _sent }
    private var _ids: [Int?] = []
    var itemIds: [Int?] { lock.lock(); defer { lock.unlock() }; return _ids }
    func notify(title: String, body: String) { lock.lock(); _sent.append((title, body)); lock.unlock() }
    func notify(title: String, body: String, itemId: Int?) { lock.lock(); _sent.append((title, body)); _ids.append(itemId); lock.unlock() }
}

func queueJSON(_ ids: [Int], paused: String = "") -> String {
    let items = ids.map { #"{"id":\#($0),"project_id":129,"mr_iid":\#(500 + $0),"state":"AWAITING_APPROVAL","category":"null_check","ui_change":false,"reason":"r\#($0)"}"# }
    return #"{"paused":"\#(paused)","items":[\#(items.joined(separator: ","))]}"#
}

@MainActor @Suite struct ReviewModelTests {
    /// A runner whose queue answer can change between calls.
    final class Script: @unchecked Sendable {
        var queue: [Int] = [1, 2]
        var failQueue = false
        var failDecision: String?
        func run(_ args: [String]) throws -> CommandResult {
            switch args[0] {
            case "queue":
                if failQueue { return CommandResult(status: 1, stdout: "", stderr: "boom") }
                return ok(queueJSON(queue))
            case "show": return try okJSON("show-code")
            default:
                if let m = failDecision { return CommandResult(status: 1, stdout: "", stderr: m) }
                return ok("done \(args[0])")
            }
        }
    }

    func make(_ script: Script = Script(), delay: UInt64 = 0) -> (ReviewModel, FakeRunner, RecordingNotifier, Script) {
        let runner = FakeRunner { try script.run($0) }
        runner.delay = delay
        let n = RecordingNotifier()
        return (ReviewModel(client: CLIClient(executable: fakeExe, runner: runner), notifier: n), runner, n, script)
    }

    @Test func theFirstRefreshNotifiesNothingAndANewItemNotifiesOnce() async {
        let (m, _, n, s) = make()
        await m.refresh()
        #expect(m.items.map(\.id) == [1, 2] && n.sent.isEmpty)
        s.queue = [1, 2, 3]
        await m.refresh(); await m.refresh()
        #expect(n.sent.count == 1 && n.sent[0].0.contains("!503"))
        #expect(n.itemIds == [3])   // the notification knows which item to open when it is clicked
        s.queue = [1, 2]; await m.refresh()
        s.queue = [1, 2, 3]; await m.refresh()
        #expect(n.sent.count == 2)   // it left and came back
    }

    @Test func aFailedRefreshKeepsTheLastListAndSetsABanner() async {
        let (m, _, _, s) = make()
        await m.refresh()
        s.failQueue = true
        await m.refresh()
        #expect(m.items.map(\.id) == [1, 2] && m.banner == "boom")
        s.failQueue = false
        await m.refresh()
        #expect(m.banner == nil)
    }

    @Test func noCLIFoundSetsABannerWithTheInstallHint() async {
        let m = ReviewModel(client: nil, notifier: RecordingNotifier())
        await m.refresh()
        #expect(m.banner?.contains("install-cli.sh") == true)
    }

    @Test func selectLoadsTheDetailAndAnItemThatLeavesClearsIt() async {
        let (m, _, _, s) = make()
        await m.refresh(); await m.select(1)
        #expect(m.detail?.id == 1 && m.focus == 1)
        s.queue = [2]; await m.refresh()
        #expect(m.detail == nil && m.focus == nil)
    }

    @Test func approveRunsOneCommandThenRefreshes() async {
        let (m, r, _, s) = make()
        await m.refresh(); m.selection = [2, 1]
        s.queue = [2]
        await m.approveSelected()
        #expect(r.calls.map(\.args).filter { $0[0] == "approve" } == [["approve", "1", "2"]])
        #expect(r.calls.last?.args == ["queue", "--json"] && m.items.map(\.id) == [2])
        #expect(m.log.contains("$ mr-agent approve 1 2") && m.selection == [2])
    }

    @Test func decisionsAreSerialised() async {
        let (m, r, _, _) = make(delay: 80_000_000)
        await m.refresh()
        async let a: Void = m.reject(1, note: "no")
        try? await Task.sleep(nanoseconds: 20_000_000)
        await m.skip(2)       // while the reject runs: ignored
        await a
        #expect(r.calls.map(\.args).filter { ["reject", "skip"].contains($0[0]) } == [["reject", "1", "--note", "no"]])
    }

    @Test func aDecisionFailureShowsTheMessageAndStillRefreshes() async {
        let (m, r, _, s) = make()
        await m.refresh()
        s.failDecision = "Error: Item 1 is DONE."
        await m.skip(1)
        #expect(m.banner == "Error: Item 1 is DONE." && m.log.last?.contains("Item 1 is DONE") == true)
        #expect(r.calls.last?.args == ["queue", "--json"] && !m.busy)
    }

    @Test func approveWithAnEditedReplyPassesAFileAndRemovesIt() async {
        let (m, r, _, _) = make()
        await m.refresh()
        await m.approve(1, editedReply: "Edited")
        let args = r.calls.first { $0.args[0] == "approve" }!.args
        #expect(args[1] == "1" && args[2] == "--reply-file" && !FileManager.default.fileExists(atPath: args[3]))
    }

    @Test func refreshReloadsTheOpenDetailSoAStaleDiffIsNeverApproved() async {
        let (m, r, _, _) = make()
        await m.refresh(); await m.select(1)
        let before = r.calls.filter { $0.args[0] == "show" }.count
        await m.refresh()
        #expect(r.calls.filter { $0.args[0] == "show" }.count == before + 1)
    }

    @Test func aSlowUiVerifyDoesNotBlockOtherDecisions() async {
        let (m, r, _, _) = make()
        r.delayFor = { $0[0] == "ui-verify" ? 300_000_000 : 0 }
        await m.refresh()
        async let v: Void = m.uiVerify(1)
        try? await Task.sleep(nanoseconds: 50_000_000)
        #expect(m.verifying == [1] && !m.busy)
        await m.skip(2)
        #expect(r.calls.map(\.args).contains(["skip", "2"]))
        await v
        #expect(m.verifying.isEmpty && m.log.contains { $0.contains("$ mr-agent ui-verify 501 --item 1") })
    }

    @Test func aCommandIgnoredBecauseAnotherRunsIsSaidInTheLog() async {
        let (m, _, _, _) = make(delay: 80_000_000)
        await m.refresh()
        async let a: Void = m.reject(1)
        try? await Task.sleep(nanoseconds: 20_000_000)
        await m.skip(2)
        await a
        #expect(m.log.contains { $0.contains("another command is still running") })
    }

    @Test func runCommandMapsTextToTheClientAndRejectsNonsense() async {
        let (m, r, _, _) = make()
        await m.refresh()
        await m.runCommand("reject 2 too risky")
        await m.runCommand("skip 99")
        await m.runCommand("rm -rf /")
        await m.runCommand("retry 1")         // retry needs guidance
        await m.runCommand("ui-verify 1")
        await m.runCommand("approve 1 2")      // extra text: refused, never a partial approve
        let decisions = r.calls.map(\.args).filter { !["queue", "show"].contains($0[0]) }
        #expect(decisions == [["reject", "2", "--note", "too risky"], ["ui-verify", "501", "--project", "129", "--item", "1"]])
        #expect(m.log.contains { $0.contains("item 99 is not in the queue") } && m.log.contains { $0.contains("not a command") })
    }
}

@MainActor @Suite struct AgentAndSetupModelTests {
    @Test func agentStartStopRefreshTheStatus() async throws {
        let runner = FakeRunner { args in args[0] == "status" ? try okJSON("status") : ok("done") }
        let m = AgentModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.start(); await m.stop(); await m.pause(); await m.resume()
        #expect(runner.calls.map(\.args[0]) == ["start", "status", "stop", "status", "pause", "status", "resume", "status"])
        #expect(m.status?.tokensToday == 1234 && abs(m.tokenFraction - 1234.0 / 5_000_000) < 1e-9)
    }

    @Test func agentErrorBecomesABanner() async {
        let runner = FakeRunner { _ in CommandResult(status: 1, stdout: "", stderr: "Error: the agent is already running (pid 9).") }
        let m = AgentModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.start()
        #expect(m.banner == "Error: the agent is already running (pid 9).")
    }

    @Test func testBuildUsesSavedSettingsAndShowsTheResult() async throws {
        let runner = FakeRunner { args in
            args[0] == "config" ? try okJSON("config")
                : ok(#"{"ok":false,"stage":"build","sha":"abc","seconds":3.0,"message":"The build failed: no scheme"}"#)
        }
        let m = SetupModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.load()
        m.draft!.projects["129"]!.lintCmd = "edited"                       // unsaved edits: refused
        await m.testBuild(project: 129, platform: "ios")
        #expect(m.banner?.contains("Save your changes first") == true && !runner.calls.contains { $0.args[0] == "ui-verify" })
        m.discard()
        await m.testBuild(project: 129, platform: "ios")
        #expect(runner.calls.last?.args == ["ui-verify", "--test-build", "--project", "129", "--platform", "ios", "--json"])
        #expect(m.buildResults["129-ios"]?.ok == false && m.buildResults["129-ios"]?.message.contains("no scheme") == true && m.testingBuild == nil)
    }

    @Test func setupSummarisesChangesAndSendsTheWholeDraft() async throws {
        let runner = FakeRunner { args in
            switch args[0] {
            case "config" where args[1] == "show": return try okJSON("config")
            case "config": return ok(#"{"saved":true,"backup":null,"restart_needed":true}"#)
            default: return try okJSON("doctor")
            }
        }
        let m = SetupModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.load()
        #expect(!m.isDirty && m.changes.isEmpty)
        m.draft!.limits.tokensPerDay = 2_000_000
        m.draft!.projects["129"]!.lintCmd = "swiftlint"
        #expect(m.addProject(id: 130, localPath: "/r") == nil && m.addProject(id: 130, localPath: "/r") != nil && m.addProject(id: 0, localPath: "/r") != nil)
        #expect(m.changes.contains { $0.contains("Tokens per day") } && m.changes.contains { $0.contains("lint command (the agent runs it)") }
                && m.changes.contains("Add project 130 (/r)"))
        await m.save()
        #expect(m.message == "Saved. Restart the agent for the changes to apply.")
        let sent = try JSONSerialization.jsonObject(with: runner.calls.first { $0.args == ["config", "apply"] }!.stdin!) as! [String: Any]
        #expect((sent["projects"] as! [String: Any]).keys.sorted() == ["129", "130"])
    }

    @Test func aValidationErrorKeepsTheDraft() async throws {
        let runner = FakeRunner { args in
            if args == ["config", "show", "--json"] { return try okJSON("config") }
            return CommandResult(status: 1, stdout: "", stderr: "Error: limits.tokens_per_day must be an integer of at least 1")
        }
        let m = SetupModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.load()
        m.draft!.limits.tokensPerDay = -5
        await m.save()
        #expect(m.banner?.contains("limits.tokens_per_day") == true && m.draft!.limits.tokensPerDay == -5 && m.isDirty)
        m.discard()
        #expect(!m.isDirty)
    }

    @Test func testRunsDoctor() async throws {
        let runner = FakeRunner { _ in try okJSON("doctor") }
        let m = SetupModel(client: CLIClient(executable: fakeExe, runner: runner))
        await m.test()
        #expect(m.doctor?.checks.count == 5)
    }
}
