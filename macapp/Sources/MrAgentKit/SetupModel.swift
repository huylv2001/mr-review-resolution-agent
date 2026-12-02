import Foundation
import Observation

private func short(_ s: String) -> String { s.count > 60 ? String(s.prefix(57)) + "…" : s }

/// A human summary of what saving would change, shown before anything is written.
public func describeChanges(from a: EditableConfig, to b: EditableConfig) -> [String] {
    var out: [String] = []
    func diff<T: Equatable>(_ name: String, _ x: T, _ y: T) { if x != y { out.append("\(name): \(short("\(x)")) → \(short("\(y)"))") } }
    diff("GitLab URL", a.gitlabUrl, b.gitlabUrl)
    diff("Poll seconds", a.pollSeconds, b.pollSeconds)
    diff("Only my MRs", a.onlyOwnMrs, b.onlyOwnMrs)
    diff("Post notices", a.skipNotices, b.skipNotices)
    diff("Auto rebase", a.autoRebase, b.autoRebase)
    diff("Pushes per hour", a.limits.pushPerHour, b.limits.pushPerHour)
    diff("Replies per day", a.limits.replyPerDay, b.limits.replyPerDay)
    diff("Tokens per day", a.limits.tokensPerDay, b.limits.tokensPerDay)
    diff("Tokens per call", a.limits.tokensPerCall, b.limits.tokensPerCall)
    for id in b.projects.keys.sorted() {
        guard let new = b.projects[id] else { continue }
        guard let old = a.projects[id] else { out.append("Add project \(id) (\(short(new.localPath)))"); continue }
        diff("Project \(id) path", old.localPath, new.localPath)
        diff("Project \(id) build command (the agent runs it)", old.buildCmd, new.buildCmd)
        diff("Project \(id) test command (the agent runs it)", old.testCmd, new.testCmd)
        diff("Project \(id) lint command (the agent runs it)", old.lintCmd, new.lintCmd)
        diff("Project \(id) CI required", old.ciRequired, new.ciRequired)
        diff("Project \(id) UI verify enabled", old.uiVerify.enabled, new.uiVerify.enabled)
        diff("Project \(id) UI verify auto", old.uiVerify.auto, new.uiVerify.auto)
        if old.uiVerify.ios != new.uiVerify.ios { out.append("Project \(id) iOS UI verify settings changed") }
        if old.uiVerify.android != new.uiVerify.android { out.append("Project \(id) Android UI verify settings changed") }
    }
    return out
}

@MainActor @Observable
public final class SetupModel {
    public var draft: EditableConfig?
    public private(set) var original: EditableConfig?
    public private(set) var doctor: DoctorReport?
    public private(set) var banner: String?
    public private(set) var message: String?
    public private(set) var busy = false
    /// Result of the last build test per "<project>-<platform>", and the one running now.
    public private(set) var buildResults: [String: BuildTestResult] = [:]
    public private(set) var testingBuild: String?
    private let client: CLIClient?

    public init(client: CLIClient?) { self.client = client }

    public var changes: [String] {
        guard let a = original, let b = draft else { return [] }
        return describeChanges(from: a, to: b)
    }
    public var isDirty: Bool { draft != original }

    public func load() async {
        guard let client else { banner = CLIError.notFound.localizedDescription; return }
        do { let c = try await client.config(); original = c; draft = c; banner = nil } catch { banner = error.localizedDescription }
    }

    public func discard() { draft = original }

    /// Adds an empty project to the draft (saved only with `save()`).
    @discardableResult
    public func addProject(id: Int, localPath: String) -> String? {
        guard draft != nil else { return "Settings are not loaded." }
        guard id > 0 else { return "The project id must be a positive number." }
        guard draft!.projects[String(id)] == nil else { return "Project \(id) already exists." }
        draft!.projects[String(id)] = ProjectSettings(localPath: localPath)
        return nil
    }

    /// Sends the whole draft; the CLI validates it. On a validation error the draft is kept so nothing typed is lost.
    public func save() async {
        guard let client, let draft, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            let r = try await client.applyConfig(draft)
            message = r.restartNeeded ? "Saved. Restart the agent for the changes to apply." : "Saved."
            banner = nil
            let fresh = try await client.config()
            original = fresh; self.draft = fresh
        } catch {
            banner = error.localizedDescription; message = nil
        }
    }

    public func test() async {
        guard let client, !busy else { return }
        busy = true
        defer { busy = false }
        do { doctor = try await client.doctor(); banner = nil } catch { banner = error.localizedDescription }
    }

    /// Tries the SAVED build command of one platform once. Unsaved edits are not used, so it is refused while dirty.
    public func testBuild(project: Int, platform: String) async {
        let key = "\(project)-\(platform)"
        guard let client, testingBuild == nil, !busy else { return }
        guard !isDirty else { banner = "Save your changes first: the build test uses the saved settings."; return }
        testingBuild = key
        defer { testingBuild = nil }
        do { buildResults[key] = try await client.testBuild(project: project, platform: platform); banner = nil }
        catch { buildResults[key] = nil; banner = error.localizedDescription }
    }
}
