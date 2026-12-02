import Foundation

public struct DiffLine: Equatable, Sendable, Identifiable {
    public enum Kind: Equatable, Sendable { case context, added, removed }
    public let kind: Kind
    public let old: Int?
    public let new: Int?
    public let text: String
    public var id: String { "\(old ?? -1):\(new ?? -1):\(kind)" }
    public init(kind: Kind, old: Int?, new: Int?, text: String) { self.kind = kind; self.old = old; self.new = new; self.text = text }
}

public struct DiffHunk: Equatable, Sendable, Identifiable {
    public let header: String
    public let lines: [DiffLine]
    public var id: String { header + String(lines.count) }
}

public struct DiffFile: Equatable, Sendable, Identifiable {
    public let path: String
    public let hunks: [DiffHunk]
    public var id: String { path }
    public var added: Int { hunks.reduce(0) { $0 + $1.lines.filter { $0.kind == .added }.count } }
    public var removed: Int { hunks.reduce(0) { $0 + $1.lines.filter { $0.kind == .removed }.count } }
}

/// Parses a unified `git diff` into files, hunks and numbered lines, for a GitLab-style view. Never fails: text it does
/// not understand (a binary notice, "\ No newline") is skipped, and a diff with no file headers becomes one file.
public enum DiffParser {
    public static func parse(_ text: String) -> [DiffFile] {
        var files: [DiffFile] = []
        var path: String?
        var hunks: [DiffHunk] = []
        var header: String?
        var lines: [DiffLine] = []
        var old = 0, new = 0

        func closeHunk() { if let h = header { hunks.append(DiffHunk(header: h, lines: lines)) }; header = nil; lines = [] }
        func closeFile() {
            closeHunk()
            if !hunks.isEmpty || path != nil { files.append(DiffFile(path: path ?? "diff", hunks: hunks)) }
            path = nil; hunks = []
        }

        for raw in text.split(separator: "\n", omittingEmptySubsequences: false) {
            let line = String(raw)
            if line.hasPrefix("diff --git ") {
                closeFile()
                path = line.components(separatedBy: " b/").last.map { $0 } ?? line   // "diff --git a/x b/x" → x
            } else if line.hasPrefix("@@") {
                closeHunk()
                header = line
                (old, new) = Self.starts(line)
            } else if header == nil {
                continue   // index, ---, +++, mode lines
            } else if line.hasPrefix("+") {
                lines.append(DiffLine(kind: .added, old: nil, new: new, text: String(line.dropFirst()))); new += 1
            } else if line.hasPrefix("-") {
                lines.append(DiffLine(kind: .removed, old: old, new: nil, text: String(line.dropFirst()))); old += 1
            } else if line.hasPrefix(" ") {
                lines.append(DiffLine(kind: .context, old: old, new: new, text: String(line.dropFirst()))); old += 1; new += 1
            }   // "\ No newline at end of file" and blanks are ignored
        }
        closeFile()
        return files
    }

    /// `@@ -97,6 +97,8 @@` → (97, 97)
    static func starts(_ header: String) -> (Int, Int) {
        let parts = header.split(separator: " ")
        func num(_ s: Substring) -> Int { Int(s.dropFirst().split(separator: ",").first ?? "") ?? 1 }
        guard parts.count >= 3 else { return (1, 1) }
        return (num(parts[1]), num(parts[2]))
    }
}
