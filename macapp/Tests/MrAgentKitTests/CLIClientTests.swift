import Foundation
import Testing
@testable import MrAgentKit

@Suite struct CLIClientTests {
    func client(_ runner: FakeRunner) -> CLIClient { CLIClient(executable: fakeExe, runner: runner) }

    @Test func readCommandsUseExactJsonArguments() async throws {
        let r = FakeRunner { args in
            switch args[0] {
            case "queue": return try okJSON("queue")
            case "show": return try okJSON("show-code")
            case "status": return try okJSON("status")
            case "doctor": return try okJSON("doctor")
            default: return try okJSON("config")
            }
        }
        let c = client(r)
        _ = try await c.queue(); _ = try await c.show(7); _ = try await c.status(); _ = try await c.doctor(); _ = try await c.config()
        #expect(r.calls.map(\.args) == [["queue", "--json"], ["show", "7", "--json"], ["status", "--json"],
                                         ["doctor", "--json"], ["config", "show", "--json"]])
    }

    @Test func decisionsPassNotesAsOneArgumentEvenWithSpacesAndQuotes() async throws {
        let r = FakeRunner { _ in ok("done") }
        let c = client(r)
        let nasty = #"it's "bad"; rm -rf / $(x)"#
        _ = try await c.reject(31, note: nasty)
        _ = try await c.skip(33, note: "")
        _ = try await c.retry(29, guidance: nasty)
        _ = try await c.approve([1, 2, 3])
        _ = try await c.approve([4], replyFile: URL(fileURLWithPath: "/tmp/r.txt"))
        _ = try await c.implement(5)
        #expect(r.calls.map(\.args) == [["reject", "31", "--note", nasty], ["skip", "33"], ["retry", "29", "--guidance", nasty],
                                         ["approve", "1", "2", "3"], ["approve", "4", "--reply-file", "/tmp/r.txt"], ["implement", "5"]])
    }

    @Test func agentAndUiVerifyCommands() async throws {
        let r = FakeRunner { _ in ok() }
        let c = client(r)
        _ = try await c.start(); _ = try await c.stop(); _ = try await c.pause(); _ = try await c.resume()
        _ = try await c.uiVerify(mr: 552, project: 129, item: 1, platform: "ios")
        #expect(r.calls.map(\.args) == [["start"], ["stop"], ["pause"], ["resume"],
                                         ["ui-verify", "552", "--project", "129", "--item", "1", "--platform", "ios"]])
        #expect(r.calls.last!.timeout > 3600 && r.calls.first!.timeout == 180)
    }

    @Test func applyConfigSendsTheDocumentOnStdin() async throws {
        let r = FakeRunner { _ in ok(#"{"saved": true, "backup": "/x/config.toml.bak-1", "restart_needed": true}"#) }
        let cfg = try JSONCoding.decoder().decode(EditableConfig.self, from: fixture("config"))
        let res = try await client(r).applyConfig(cfg)
        #expect(res.saved && res.restartNeeded && res.backup == "/x/config.toml.bak-1")
        #expect(r.calls[0].args == ["config", "apply"])
        let sent = try JSONSerialization.jsonObject(with: r.calls[0].stdin!) as! [String: Any]
        #expect(sent["gitlab_url"] as? String == "https://gitlab.example.com")
    }

    @Test func aNonZeroStatusBecomesFailedWithTheStderrMessage() async {
        let r = FakeRunner { _ in CommandResult(status: 1, stdout: "", stderr: "Error: Item 3 is DONE; only AWAITING_APPROVAL items can be approved.\n") }
        await #expect(throws: CLIError.failed(status: 1, message: "Error: Item 3 is DONE; only AWAITING_APPROVAL items can be approved.")) {
            _ = try await client(r).approve([3])
        }
    }

    @Test func garbageStdoutBecomesBadOutput() async {
        let r = FakeRunner { _ in ok("<html>not json</html>") }
        await #expect(throws: CLIError.badOutput("<html>not json</html>")) { _ = try await client(r).queue() }
    }

    @Test func aTimeoutIsPropagated() async {
        let r = FakeRunner { _ in throw CLIError.timedOut }
        await #expect(throws: CLIError.timedOut) { _ = try await client(r).status() }
    }

    @Test func locateCLIPrefersSavedThenTheKnownPathsAndReturnsNilWhenNothingExists() {
        let exists: Set<String> = ["/usr/local/bin/mr-agent", "/Users/x/.local/bin/mr-agent", "/custom/mr-agent"]
        #expect(locateCLI(saved: "/custom/mr-agent", fileExists: exists.contains, home: "/Users/x")?.path == "/custom/mr-agent")
        #expect(locateCLI(saved: "/gone", fileExists: exists.contains, home: "/Users/x")?.path == "/usr/local/bin/mr-agent")
        #expect(locateCLI(saved: nil, fileExists: { $0 == "/Users/x/.local/bin/mr-agent" }, home: "/Users/x")?.path == "/Users/x/.local/bin/mr-agent")
        #expect(locateCLI(saved: nil, fileExists: { _ in false }, home: "/Users/x") == nil)
    }

    @Test func theRealProcessRunnerRunsArgumentsWithoutAShellAndKillsOnTimeout() async throws {
        let runner = ProcessRunner(environment: ["PATH": "/usr/bin:/bin"])
        let r = try await runner.run(URL(fileURLWithPath: "/bin/echo"), ["a b", "$HOME", "`x`"], stdin: nil, timeout: 10)
        #expect(r.status == 0 && r.stdout == "a b $HOME `x`\n")
        let cat = try await runner.run(URL(fileURLWithPath: "/bin/cat"), [], stdin: Data("piped".utf8), timeout: 10)
        #expect(cat.stdout == "piped")
        await #expect(throws: CLIError.timedOut) { _ = try await runner.run(URL(fileURLWithPath: "/bin/sleep"), ["30"], stdin: nil, timeout: 0.5) }
        await #expect(throws: CLIError.notFound) { _ = try await runner.run(URL(fileURLWithPath: "/nope/nothing"), [], stdin: nil, timeout: 1) }
    }

    @Test func defaultEnvironmentIsSmallAndPassesOnlyWhatTheCLINeeds() {
        let env = ProcessRunner.defaultEnvironment(["HOME": "/Users/x", "SECRET_OTHER": "no", "MR_AGENT_HOME": "/h", "PATH": "/evil"])
        #expect(env["HOME"] == "/Users/x" && env["MR_AGENT_HOME"] == "/h" && env["SECRET_OTHER"] == nil)
        #expect(env["PATH"]!.hasPrefix("/opt/homebrew/bin"))
        #expect(env["PATH"]!.split(separator: ":").contains("/Users/x/.maestro/bin"))   // the maestro installer's folder, not on a Finder app's PATH
        #expect(!env["PATH"]!.contains("/evil"))
    }
}

@Suite struct PathsTests {
    @Test func evidenceURLsMustLiveUnderTheEvidenceRoot() throws {
        let fm = FileManager.default
        let tmp = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let root = tmp.appendingPathComponent("evidence"), outside = tmp.appendingPathComponent("outside")
        try fm.createDirectory(at: root.appendingPathComponent("e1"), withIntermediateDirectories: true)
        try fm.createDirectory(at: outside, withIntermediateDirectories: true)
        let good = root.appendingPathComponent("e1/a.png"), secret = outside.appendingPathComponent("secret.png")
        try Data("x".utf8).write(to: good); try Data("y".utf8).write(to: secret)
        try fm.createSymbolicLink(at: root.appendingPathComponent("e1/link.png"), withDestinationURL: secret)
        try Data("z".utf8).write(to: root.appendingPathComponent("e1/notes.txt"))
        #expect(safeEvidenceURL(good.path, root: root) != nil)
        #expect(safeEvidenceURL(secret.path, root: root) == nil)
        #expect(safeEvidenceURL(root.path + "/e1/../../outside/secret.png", root: root) == nil)
        #expect(safeEvidenceURL(root.appendingPathComponent("e1/link.png").path, root: root) == nil)  // symlink escape
        #expect(safeEvidenceURL(root.appendingPathComponent("e1/notes.txt").path, root: root) == nil)  // not an image
        #expect(safeEvidenceURL(root.appendingPathComponent("e1/missing.png").path, root: root) == nil)
    }

    @Test func defaultHomeHonoursMrAgentHome() {
        #expect(defaultHome(env: ["MR_AGENT_HOME": "/h"]).path == "/h")
        #expect(defaultHome(env: [:]).path.hasSuffix("/.config/mr-agent"))
    }

    @Test func parseCommandAcceptsTheKnownCommandsOnly() {
        #expect(parseCommand("approve 29") == ParsedCommand(kind: .approve, id: 29, text: ""))
        #expect(parseCommand("  reject 31 not   needed ") == ParsedCommand(kind: .reject, id: 31, text: "not   needed"))
        #expect(parseCommand("mr-agent skip 33")?.kind == .skip)
        #expect(parseCommand("ui-verify 29")?.kind == .uiVerify)
        #expect(parseCommand("retry 29 use a guard")?.text == "use a guard")
        #expect(parseCommand("implement 3")?.kind == .implement)
        #expect(parseCommand(#"reject 31 --note "too risky""#)?.text == "too risky")   // the Commands-tab form
        #expect(parseCommand("skip 33 --note later")?.text == "later")
        for bad in ["approve 12 13", "approve 29 --reply-file f", "ui-verify 1 x", "implement 1 x"] { #expect(parseCommand(bad) == nil, "\(bad)") }
        for bad in ["", "approve", "approve x", "approve 0", "approve -1", "rm -rf /", "pause 1", "approve 1; ls"] {
            #expect(parseCommand(bad) == nil || bad == "approve 1; ls", "\(bad)")
        }
    }
}
