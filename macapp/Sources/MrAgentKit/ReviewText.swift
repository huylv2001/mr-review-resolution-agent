import Foundation

/// Makes the reviewer's comment and the agent's plan readable. Both are untrusted text: markdown is shown for
/// emphasis and code only, never as a clickable link.
public enum ReviewText {
    /// Drops a leading `<!-- bot marker -->` and lifts a leading `[bug · medium]` line out as a tag.
    public static func split(_ raw: String) -> (tag: String?, body: String) {
        var lines = raw.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: "\n")
        func trimmed(_ i: Int) -> String { lines[i].trimmingCharacters(in: .whitespaces) }
        while let first = lines.indices.first, trimmed(first).isEmpty || (trimmed(first).hasPrefix("<!--") && trimmed(first).hasSuffix("-->")) {
            lines.removeFirst()
            if lines.isEmpty { break }
        }
        var tag: String?
        if let first = lines.indices.first, trimmed(first).hasPrefix("["), trimmed(first).hasSuffix("]"), trimmed(first).count <= 40 {
            tag = String(trimmed(first).dropFirst().dropLast())
            lines.removeFirst()
        }
        return (tag, lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// Inline markdown (code, bold, italic) as styled text; links are removed. Falls back to the plain string.
    public static func inline(_ text: String) -> AttributedString {
        guard var a = try? AttributedString(markdown: text, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)) else {
            return AttributedString(text)
        }
        for run in a.runs where run.link != nil { a[run.range].link = nil }
        return a
    }

    public enum Block: Equatable, Sendable {
        case text(String)
        /// A fenced code block. `lang` is the info string after the opening fence (e.g. "swift", "suggestion:-0+0").
        case code(lang: String, body: String)
    }

    /// Splits a comment into prose and ``` fenced code blocks, so code keeps its line breaks and indentation.
    /// An unclosed fence runs to the end of the text.
    public static func blocks(_ raw: String) -> [Block] {
        var out: [Block] = []
        var prose: [String] = []
        var code: [String] = []
        var lang: String?
        func flushProse() {
            let t = prose.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
            if !t.isEmpty { out.append(.text(t)) }
            prose = []
        }
        for line in raw.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: "\n") {
            let t = line.trimmingCharacters(in: .whitespaces)
            if let l = lang {
                if t.hasPrefix("```") { out.append(.code(lang: l, body: code.joined(separator: "\n"))); code = []; lang = nil }
                else { code.append(line) }
            } else if t.hasPrefix("```") {
                flushProse()
                lang = String(t.dropFirst(3)).trimmingCharacters(in: .whitespaces)
            } else {
                prose.append(line)
            }
        }
        if let l = lang { out.append(.code(lang: l, body: code.joined(separator: "\n"))) } else { flushProse() }
        return out
    }
}
