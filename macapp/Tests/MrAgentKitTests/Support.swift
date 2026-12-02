import Foundation
import MrAgentKit

func fixture(_ name: String) throws -> Data {
    let url = Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures")!
    return try Data(contentsOf: url)
}

/// A scripted runner: records every call and answers from a closure (or a queue of results).
final class FakeRunner: CommandRunner, @unchecked Sendable {
    struct Call: Equatable { let args: [String]; let stdin: Data?; let timeout: TimeInterval }
    private let lock = NSLock()
    private var _calls: [Call] = []
    var handler: @Sendable ([String]) throws -> CommandResult
    var delay: UInt64 = 0
    var delayFor: @Sendable ([String]) -> UInt64 = { _ in 0 }

    init(_ handler: @escaping @Sendable ([String]) throws -> CommandResult = { _ in CommandResult(status: 0, stdout: "", stderr: "") }) {
        self.handler = handler
    }
    private func record(_ c: Call) { lock.lock(); _calls.append(c); lock.unlock() }
    var calls: [Call] { lock.lock(); defer { lock.unlock() }; return _calls }

    func run(_ executable: URL, _ arguments: [String], stdin: Data?, timeout: TimeInterval) async throws -> CommandResult {
        record(Call(args: arguments, stdin: stdin, timeout: timeout))
        let d = delay + delayFor(arguments)
        if d > 0 { try await Task.sleep(nanoseconds: d) }
        return try handler(arguments)
    }
}

func ok(_ out: String = "") -> CommandResult { CommandResult(status: 0, stdout: out, stderr: "") }
func okJSON(_ name: String) throws -> CommandResult { ok(String(decoding: try fixture(name), as: UTF8.self)) }
let fakeExe = URL(fileURLWithPath: "/usr/local/bin/mr-agent")
