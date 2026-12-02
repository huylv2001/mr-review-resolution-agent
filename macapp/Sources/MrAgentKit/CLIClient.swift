import Foundation

public struct CommandResult: Equatable, Sendable {
    public let status: Int32
    public let stdout: String
    public let stderr: String
    public init(status: Int32, stdout: String, stderr: String) { self.status = status; self.stdout = stdout; self.stderr = stderr }
}

public enum CLIError: Error, Equatable, LocalizedError {
    case notFound
    case failed(status: Int32, message: String)
    case badOutput(String)
    case timedOut

    public var errorDescription: String? {
        switch self {
        case .notFound: return "mr-agent was not found. Install it with scripts/install-cli.sh, or set its path in Setup."
        case .failed(_, let m): return m
        case .badOutput(let m): return "Unexpected output from mr-agent: \(m)"
        case .timedOut: return "mr-agent did not answer in time."
        }
    }
}

public protocol CommandRunner: Sendable {
    func run(_ executable: URL, _ arguments: [String], stdin: Data?, timeout: TimeInterval) async throws -> CommandResult
}

/// Runs a real process: arguments as an array (never a shell), a small fixed environment, a timeout that kills it.
public struct ProcessRunner: CommandRunner {
    public var environment: [String: String]

    public init(environment: [String: String] = ProcessRunner.defaultEnvironment()) { self.environment = environment }

    /// What the CLI needs from the app's own environment (a Finder-launched app has no shell profile).
    public static func defaultEnvironment(_ source: [String: String] = ProcessInfo.processInfo.environment) -> [String: String] {
        var path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        if let home = source["HOME"] { path += ":\(home)/.maestro/bin" }   // where the maestro installer puts it (UI verification)
        var env = ["PATH": path]
        for key in ["HOME", "USER", "LANG", "TMPDIR", "MR_AGENT_HOME", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"] {
            if let v = source[key] { env[key] = v }
        }
        return env
    }

    private final class Box: @unchecked Sendable {
        private let lock = NSLock()
        private var out = Data(), err = Data()
        var timedOut = false
        func set(out d: Data) { lock.lock(); out = d; lock.unlock() }
        func set(err d: Data) { lock.lock(); err = d; lock.unlock() }
        func get() -> (Data, Data) { lock.lock(); defer { lock.unlock() }; return (out, err) }
    }

    public func run(_ executable: URL, _ arguments: [String], stdin: Data?, timeout: TimeInterval) async throws -> CommandResult {
        let env = environment
        return try await Task.detached {
            let p = Process()
            p.executableURL = executable
            p.arguments = arguments
            p.environment = env
            let outPipe = Pipe(), errPipe = Pipe(), inPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe
            p.standardInput = stdin == nil ? FileHandle.nullDevice : inPipe
            do { try p.run() } catch { throw CLIError.notFound }
            let box = Box()
            let group = DispatchGroup()
            for (pipe, isOut) in [(outPipe, true), (errPipe, false)] {
                group.enter()
                DispatchQueue.global().async {
                    let d = pipe.fileHandleForReading.readDataToEndOfFile()
                    if isOut { box.set(out: d) } else { box.set(err: d) }
                    group.leave()
                }
            }
            if let stdin {
                DispatchQueue.global().async {
                    try? inPipe.fileHandleForWriting.write(contentsOf: stdin)
                    try? inPipe.fileHandleForWriting.close()
                }
            }
            let killer = DispatchWorkItem {
                box.timedOut = true
                p.terminate()
                DispatchQueue.global().asyncAfter(deadline: .now() + 2) { if p.isRunning { kill(p.processIdentifier, SIGKILL) } }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: killer)
            p.waitUntilExit()
            killer.cancel()
            group.wait()
            if box.timedOut { throw CLIError.timedOut }
            let (o, e) = box.get()
            return CommandResult(status: p.terminationStatus, stdout: String(decoding: o, as: UTF8.self), stderr: String(decoding: e, as: UTF8.self))
        }.value
    }
}

/// Where `mr-agent` lives: the saved path, else the places `scripts/install-cli.sh` and Homebrew use.
public func locateCLI(saved: String?, fileExists: (String) -> Bool = { FileManager.default.isExecutableFile(atPath: $0) },
                      home: String = NSHomeDirectory()) -> URL? {
    var candidates: [String] = []
    if let saved, !saved.isEmpty { candidates.append((saved as NSString).expandingTildeInPath) }
    candidates += ["/opt/homebrew/bin/mr-agent", "/usr/local/bin/mr-agent", "\(home)/.local/bin/mr-agent"]
    return candidates.first(where: fileExists).map { URL(fileURLWithPath: $0) }
}

public final class CLIClient: @unchecked Sendable {
    public let executable: URL
    private let runner: CommandRunner
    private let timeout: TimeInterval

    public init(executable: URL, runner: CommandRunner = ProcessRunner(), timeout: TimeInterval = 180) {
        self.executable = executable; self.runner = runner; self.timeout = timeout
    }

    @discardableResult
    func text(_ args: [String], stdin: Data? = nil, timeout: TimeInterval? = nil) async throws -> String {
        let r = try await runner.run(executable, args, stdin: stdin, timeout: timeout ?? self.timeout)
        guard r.status == 0 else {
            let msg = r.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
            let fallback = r.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
            throw CLIError.failed(status: r.status, message: msg.isEmpty ? (fallback.isEmpty ? "mr-agent \(args.first ?? "") failed (exit \(r.status))" : fallback) : msg)
        }
        return r.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func json<T: Decodable>(_ args: [String], stdin: Data? = nil) async throws -> T {
        let out = try await text(args, stdin: stdin)
        do { return try JSONCoding.decoder().decode(T.self, from: Data(out.utf8)) }
        catch { throw CLIError.badOutput(String(out.prefix(200))) }
    }

    // Reading
    public func queue() async throws -> QueueSnapshot { try await json(["queue", "--json"]) }
    public func show(_ id: Int) async throws -> ItemDetail { try await json(["show", String(id), "--json"]) }
    public func status() async throws -> AgentStatus { try await json(["status", "--json"]) }
    public func doctor() async throws -> DoctorReport { try await json(["doctor", "--json"]) }
    public func config() async throws -> EditableConfig { try await json(["config", "show", "--json"]) }

    public func cleanCandidates(fetch: Bool = false) async throws -> [CleanCandidate] {
        let l: CleanList = try await json(["clean", "--json"] + (fetch ? ["--fetch"] : []))
        return l.candidates
    }

    /// A build: slow, so a long timeout (the CLI's own build timeout is an hour).
    public func testBuild(project: Int, platform: String) async throws -> BuildTestResult {
        let out = try await text(["ui-verify", "--test-build", "--project", String(project), "--platform", platform, "--json"], timeout: 3900)
        do { return try JSONCoding.decoder().decode(BuildTestResult.self, from: Data(out.utf8)) }
        catch { throw CLIError.badOutput(String(out.prefix(200))) }
    }

    // Deciding (each returns the CLI's own message)
    public func approve(_ ids: [Int], replyFile: URL? = nil) async throws -> String {
        var args = ["approve"] + ids.map(String.init)
        if let replyFile { args += ["--reply-file", replyFile.path] }
        return try await text(args)
    }
    public func reject(_ id: Int, note: String = "") async throws -> String {
        try await text(["reject", String(id)] + (note.isEmpty ? [] : ["--note", note]))
    }
    public func skip(_ id: Int, note: String = "") async throws -> String {
        try await text(["skip", String(id)] + (note.isEmpty ? [] : ["--note", note]))
    }
    public func implement(_ id: Int) async throws -> String { try await text(["implement", String(id)]) }
    public func retry(_ id: Int, guidance: String) async throws -> String { try await text(["retry", String(id), "--guidance", guidance]) }
    /// A build and an agent run: slow, so a long timeout.
    public func uiVerify(mr: Int, project: Int, item: Int, platform: String?) async throws -> String {
        var args = ["ui-verify", String(mr), "--project", String(project), "--item", String(item)]
        if let platform { args += ["--platform", platform] }
        return try await text(args, timeout: 4 * 3600)
    }

    /// Deletes exactly these finished worktrees. The CLI re-checks each one and refuses any with unsaved work.
    public func deleteWorktrees(_ ids: [String]) async throws -> String { try await text(["clean", "--yes"] + ids, timeout: 600) }

    // Agent
    public func start() async throws -> String { try await text(["start"]) }
    public func stop() async throws -> String { try await text(["stop"]) }
    public func pause() async throws -> String { try await text(["pause"]) }
    public func resume() async throws -> String { try await text(["resume"]) }

    // Settings
    public func applyConfig(_ config: EditableConfig) async throws -> ApplyResult {
        let data = try JSONCoding.encoder().encode(config)
        return try await json(["config", "apply"], stdin: data)
    }
}
