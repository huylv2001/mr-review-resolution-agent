import Foundation

public func defaultHome(env: [String: String] = ProcessInfo.processInfo.environment) -> URL {
    if let h = env["MR_AGENT_HOME"], !h.isEmpty { return URL(fileURLWithPath: h) }
    return URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".config/mr-agent")
}

/// An evidence image may only be loaded from inside `<home>/evidence` (symlinks resolved, `..` refused).
public func safeEvidenceURL(_ path: String, root: URL) -> URL? {
    let fm = FileManager.default
    let url = URL(fileURLWithPath: path).resolvingSymlinksInPath().standardizedFileURL
    let base = root.resolvingSymlinksInPath().standardizedFileURL.path
    guard url.path.hasPrefix(base + "/"), ["png", "jpg", "jpeg"].contains(url.pathExtension.lowercased()),
          fm.fileExists(atPath: url.path) else { return nil }
    return url
}

public enum CommandKind: String, Sendable { case approve, reject, skip, implement, retry, uiVerify = "ui-verify" }

public struct ParsedCommand: Equatable, Sendable {
    public let kind: CommandKind
    public let id: Int
    public let text: String
}

/// The command box: `approve 29`, `reject 31 reason`, `skip 33`, `implement 33`, `retry 29 guidance`, `ui-verify 29`.
public func parseCommand(_ line: String) -> ParsedCommand? {
    var words = line.split(separator: " ", maxSplits: 2, omittingEmptySubsequences: true).map(String.init)
    if words.first == "mr-agent" { words.removeFirst() }
    guard words.count >= 2, let kind = CommandKind(rawValue: words[0].lowercased()), let id = Int(words[1]), id > 0 else { return nil }
    var text = words.count > 2 ? words[2].trimmingCharacters(in: .whitespaces) : ""
    switch kind {
    case .approve, .implement, .uiVerify:
        if !text.isEmpty { return nil }   // never act on part of what was typed (`approve 12 13`, `approve 29 --reply-file f`)
    case .reject, .skip:
        if text.hasPrefix("--note") {     // the Commands-tab form: reject 31 --note "reason"
            text = String(text.dropFirst("--note".count)).trimmingCharacters(in: .whitespaces)
            if text.count >= 2, text.hasPrefix("\""), text.hasSuffix("\"") { text = String(text.dropFirst().dropLast()) }
        }
    case .retry: break
    }
    return ParsedCommand(kind: kind, id: id, text: text)
}
