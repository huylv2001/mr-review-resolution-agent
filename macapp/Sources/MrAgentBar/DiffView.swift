import SwiftUI
import MrAgentKit

/// A GitLab-style diff (the caller provides one two-axis ScrollView so long lines scroll sideways; nesting scroll views blocked that): one card per file (path, +added −removed), hunk headers, old/new line numbers and green/red rows.
struct DiffView: View {
    let files: [DiffFile]

    init(text: String) { files = DiffParser.parse(text) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            ForEach(files) { file in
                VStack(spacing: 0) {
                    HStack {
                        Text(verbatim: file.path).font(.system(size: 12, weight: .semibold, design: .monospaced)).lineLimit(1).truncationMode(.head).textSelection(.enabled)
                        Spacer()
                        Text("+\(file.added)").foregroundStyle(.green)
                        Text("−\(file.removed)").foregroundStyle(.red)
                    }
                    .font(.system(size: 12, weight: .semibold))
                    .padding(.horizontal, 10).padding(.vertical, 7)
                    .background(Color.gray.opacity(0.22))
                    // Long lines scroll sideways inside the card; they must never widen the page around it.
                    ScrollView(.horizontal) {
                        VStack(alignment: .leading, spacing: 0) {
                            ForEach(file.hunks) { hunk in
                                Text(verbatim: hunk.header).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                                    .padding(.horizontal, 10).padding(.vertical, 3)
                                    .frame(maxWidth: .infinity, alignment: .leading).background(Color.gray.opacity(0.12))
                                ForEach(hunk.lines) { l in row(l) }
                            }
                        }
                    }
                    .frame(maxWidth: .infinity)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .clipShape(.rect(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.gray.opacity(0.35)))
            }
        }
    }

    private func row(_ l: DiffLine) -> some View {
        let tint: Color = l.kind == .added ? .green : (l.kind == .removed ? .red : .clear)
        return HStack(alignment: .top, spacing: 0) {
            Text(l.old.map(String.init) ?? "").frame(width: 38, alignment: .trailing).foregroundStyle(.secondary)
            Text(l.new.map(String.init) ?? "").frame(width: 38, alignment: .trailing).foregroundStyle(.secondary)
            Text(l.kind == .added ? "+" : (l.kind == .removed ? "−" : " ")).frame(width: 18).foregroundStyle(l.kind == .context ? Color.secondary : tint)
            Text(verbatim: l.text.isEmpty ? " " : l.text).textSelection(.enabled).fixedSize(horizontal: true, vertical: false)
            Spacer(minLength: 0)
        }
        .font(.system(size: 11.5, design: .monospaced))
        .padding(.vertical, 1.5).padding(.trailing, 10)
        .background(tint.opacity(0.18))
    }
}


/// A fenced code block from a reviewer's comment. A GitLab `suggestion` block is drawn like a diff addition
/// (green rows, "+" gutter); any other block is plain monospaced code. Long lines scroll sideways inside the card.
struct CommentCodeBlock: View {
    let lang: String
    let code: String

    private var isSuggestion: Bool { lang.hasPrefix("suggestion") }
    private var lines: [String] { code.components(separatedBy: "\n") }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(isSuggestion ? "Suggested change" : (lang.isEmpty ? "Code" : lang)).font(.system(size: 12, weight: .semibold))
                Spacer()
                if isSuggestion { Text("+\(lines.count)").foregroundStyle(.green).font(.system(size: 12, weight: .semibold)) }
            }
            .padding(.horizontal, 10).padding(.vertical, 7)
            .background(Color.gray.opacity(0.22))
            ScrollView(.horizontal) {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(lines.enumerated()), id: \.offset) { i, text in
                        HStack(alignment: .top, spacing: 0) {
                            if isSuggestion {
                                Text("+").frame(width: 22).foregroundStyle(.green)
                            }
                            Text(verbatim: text.isEmpty ? " " : text).textSelection(.enabled).fixedSize(horizontal: true, vertical: false)
                            Spacer(minLength: 0)
                        }
                        .font(.system(size: 11.5, design: .monospaced))
                        .padding(.vertical, 1.5).padding(.leading, isSuggestion ? 0 : 10).padding(.trailing, 10)
                        .background(isSuggestion ? Color.green.opacity(0.18) : Color.clear)
                    }
                }
                .padding(.vertical, 4)
            }
            .frame(maxWidth: .infinity)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .clipShape(.rect(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.gray.opacity(0.35)))
    }
}
