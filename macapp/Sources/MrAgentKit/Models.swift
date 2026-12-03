import Foundation

// The JSON contract of the `mr-agent` CLI (docs/specs/2026-12-03-mac-app-design.md). Unknown fields are ignored;
// optional parts decode as nil or empty. Every string is untrusted text: show it as plain Text only.

public struct QueueItem: Decodable, Identifiable, Equatable, Sendable {
    public let id: Int
    public let projectId: Int
    public let mrIid: Int
    public let state: String
    public let category: String?
    public let uiChange: Bool
    public let reason: String
    public var isEscalated: Bool { state == "ESCALATED" }
}

public struct QueueSnapshot: Decodable, Equatable, Sendable {
    public let paused: String
    public let items: [QueueItem]
}

public struct Evidence: Decodable, Equatable, Sendable {
    public let status: String
    public let platform: String
    public let tip: String
    public let olderBuild: Bool
    public let summary: String
    public let dir: String
    public let images: [String]
}

public struct ItemDetail: Decodable, Equatable, Sendable {
    public struct Comment: Decodable, Equatable, Sendable { public let author: String; public let text: String }
    public struct Plan: Decodable, Equatable, Sendable {
        public let kind: String; public let category: String; public let summary: String
        public let steps: [String]; public let files: [String]
        public let scenario: String?
    }
    /// Whether a test reproduces the comment: `proof` is only "verified" when it was seen failing on the original code.
    public struct RegressionTest: Decodable, Equatable, Sendable {
        public let status: String; public let files: [String]; public let note: String; public let proof: String?
    }
    public struct Reviewer: Decodable, Equatable, Sendable { public let verdict: String; public let notes: String }
    public struct Policy: Decodable, Equatable, Sendable { public let action: String; public let reasons: [String] }
    public struct Commit: Decodable, Equatable, Sendable { public let sha: String; public let base: String }

    public let id: Int
    public let projectId: Int
    public let mrIid: Int
    public let discussionId: String
    public let state: String
    public let uiChange: Bool
    public let comment: Comment?
    public let plan: Plan?
    public let checks: String?
    public let reviewer: Reviewer?
    public let violations: [String]
    public let regressionTest: RegressionTest?
    public let diff: String?
    public let policy: Policy?
    public let draftReply: String?
    public let lastReason: String
    public let evidence: [Evidence]
    public let missingEvidence: [String]
    public let commit: Commit?
    public let actions: [String]

    public func can(_ action: String) -> Bool { actions.contains(action) }

    private enum Keys: String, CodingKey {
        case id, projectId, mrIid, discussionId, state, uiChange, comment, plan, checks, reviewer, violations, regressionTest, diff
        case policy, draftReply, lastReason, evidence, missingEvidence, commit, actions
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        id = try c.decode(Int.self, forKey: .id)
        projectId = try c.decode(Int.self, forKey: .projectId)
        mrIid = try c.decode(Int.self, forKey: .mrIid)
        discussionId = try c.decodeIfPresent(String.self, forKey: .discussionId) ?? ""
        state = try c.decode(String.self, forKey: .state)
        uiChange = try c.decodeIfPresent(Bool.self, forKey: .uiChange) ?? false
        comment = try c.decodeIfPresent(Comment.self, forKey: .comment)
        plan = try c.decodeIfPresent(Plan.self, forKey: .plan)
        checks = try c.decodeIfPresent(String.self, forKey: .checks)
        reviewer = try c.decodeIfPresent(Reviewer.self, forKey: .reviewer)
        violations = try c.decodeIfPresent([String].self, forKey: .violations) ?? []
        regressionTest = try c.decodeIfPresent(RegressionTest.self, forKey: .regressionTest)
        diff = try c.decodeIfPresent(String.self, forKey: .diff)
        policy = try c.decodeIfPresent(Policy.self, forKey: .policy)
        draftReply = try c.decodeIfPresent(String.self, forKey: .draftReply)
        lastReason = try c.decodeIfPresent(String.self, forKey: .lastReason) ?? ""
        evidence = try c.decodeIfPresent([Evidence].self, forKey: .evidence) ?? []
        missingEvidence = try c.decodeIfPresent([String].self, forKey: .missingEvidence) ?? []
        commit = try c.decodeIfPresent(Commit.self, forKey: .commit)
        actions = try c.decodeIfPresent([String].self, forKey: .actions) ?? []
    }
}

public struct AgentStatus: Decodable, Equatable, Sendable {
    public struct Activity: Decodable, Equatable, Sendable { public let ts: Double; public let item: Int; public let reason: String }
    public let running: Bool
    public let pid: Int?
    public let paused: String
    public let tokensToday: Int
    public let tokensPerDay: Int
    public let recent: [Activity]
}

public struct DoctorCheck: Decodable, Equatable, Sendable, Identifiable {
    public let name: String
    public let ok: Bool
    public let detail: String
    public var id: String { name }
}

public struct DoctorReport: Decodable, Equatable, Sendable { public let checks: [DoctorCheck] }

public struct ApplyResult: Decodable, Equatable, Sendable {
    public let saved: Bool
    public let backup: String?
    public let restartNeeded: Bool
}

public struct CleanCandidate: Decodable, Identifiable, Equatable, Sendable {
    public let id: String
    public let projectId: Int
    public let mrIid: Int
    public let kind: String      // finished | orphan | build_copy | build_cache
    /// What to call it in a list: the MR for a worktree, otherwise what the leftover is.
    public var title: String {
        switch kind {
        case "build_copy": return "Leftover build copy"
        case "build_cache": return "Build cache (project \(projectId))"
        default: return "!\(mrIid)"
        }
    }
    public let bytes: Int
    public let states: [String: Int]
    public let safe: Bool
    public let reason: String
    public let path: String
}

/// `ui-verify --test-build --json`: one try of a project's build command.
public struct BuildTestResult: Decodable, Equatable, Sendable {
    public let ok: Bool
    public let stage: String
    public let sha: String
    public let seconds: Double
    public let message: String
}

public struct CleanList: Decodable, Equatable, Sendable { public let candidates: [CleanCandidate] }

// MARK: - Editable settings (`config show --json` / `config apply`)

public struct PlatformSettings: Codable, Equatable, Sendable {
    public var appId: String
    public var device: String
    public var buildCmd: String
    public var appPath: String
    public var image: String?   // android only; nil is omitted so iOS never sends it
    public init(appId: String = "", device: String = "", buildCmd: String = "", appPath: String = "", image: String? = nil) {
        self.appId = appId; self.device = device; self.buildCmd = buildCmd; self.appPath = appPath; self.image = image
    }
}

public struct UiVerifySettings: Codable, Equatable, Sendable {
    public var enabled: Bool
    public var auto: Bool
    public var ios: PlatformSettings?
    public var android: PlatformSettings?
    public init(enabled: Bool = false, auto: Bool = false, ios: PlatformSettings? = nil, android: PlatformSettings? = nil) {
        self.enabled = enabled; self.auto = auto; self.ios = ios; self.android = android
    }
}

public struct ProjectSettings: Codable, Equatable, Sendable {
    public var localPath: String
    public var buildCmd: String
    public var testCmd: String
    public var lintCmd: String
    public var ciRequired: Bool
    public var uiVerify: UiVerifySettings
    public init(localPath: String = "", buildCmd: String = "", testCmd: String = "", lintCmd: String = "",
                ciRequired: Bool = true, uiVerify: UiVerifySettings = UiVerifySettings()) {
        self.localPath = localPath; self.buildCmd = buildCmd; self.testCmd = testCmd; self.lintCmd = lintCmd
        self.ciRequired = ciRequired; self.uiVerify = uiVerify
    }
}

public struct LimitSettings: Codable, Equatable, Sendable {
    public var pushPerHour: Int
    public var replyPerDay: Int
    public var tokensPerDay: Int
    public var tokensPerCall: Int
}

public struct EditableConfig: Codable, Equatable, Sendable {
    public var gitlabUrl: String
    public var pollSeconds: Int
    public var onlyOwnMrs: Bool
    public var skipNotices: Bool
    public var autoRebase: Bool
    public var limits: LimitSettings
    public var projects: [String: ProjectSettings]
}

public enum JSONCoding {
    public static func decoder() -> JSONDecoder {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }
    public static func encoder() -> JSONEncoder {
        let e = JSONEncoder()
        e.keyEncodingStrategy = .convertToSnakeCase
        e.outputFormatting = [.sortedKeys]
        return e
    }
}
