import SwiftUI
import AppKit
import MrAgentKit

struct ReviewView: View {
    @Bindable var state: AppState
    @State private var command = ""

    var body: some View {
        let review = state.review
        HSplitView {
            VStack(spacing: 0) {
                HStack {
                    Text("Waiting for you").font(.headline)
                    Spacer()
                    Button { Task { await state.refreshAll() } } label: { Image(systemName: "arrow.clockwise") }.help("Refresh")
                }
                .padding(10)
                List(review.items, selection: $state.review.selection) { item in
                    VStack(alignment: .leading, spacing: 2) {
                        HStack {
                            Text("!\(item.mrIid)").bold()
                            Text("#\(item.id)").foregroundStyle(.secondary)
                            Text(item.isEscalated ? "needs you" : "awaiting approval").font(.caption2)
                                .padding(.horizontal, 5).background((item.isEscalated ? Color.red : Color.gray).opacity(0.2), in: .capsule)
                            if item.uiChange { Text("UI").font(.caption2).padding(.horizontal, 5).background(.blue.opacity(0.2), in: .capsule) }
                        }
                        Text(item.reason).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                    }
                    .tag(item.id)
                }
                .overlay { if review.items.isEmpty { Text("Nothing waiting 🎉").foregroundStyle(.secondary) } }
                .onChange(of: review.selection) { _, new in
                    if let id = new.first(where: { $0 != review.focus }) ?? new.first, new.count == 1 || id != review.focus {
                        Task { await state.review.select(id) }
                    }
                }
                Divider()
                HStack {
                    Button("Approve selected (\(review.selection.count))") { Task { await state.review.approveSelected() } }
                        .disabled(review.selection.isEmpty || review.busy)
                    if review.busy { ProgressView().controlSize(.small) }
                }
                .padding(8)
                ScrollView {
                    Text(review.log.suffix(40).joined(separator: "\n")).font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary).frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
                }
                .frame(height: 90).padding(.horizontal, 8)
                HStack {
                    TextField("approve 29 | reject 31 reason | skip 33 | help", text: $command)
                        .font(.system(.body, design: .monospaced))
                        .onSubmit { run() }
                    Button("Run") { run() }.disabled(command.isEmpty || review.busy)
                }
                .padding(8)
            }
            .frame(minWidth: 280, idealWidth: 300, maxWidth: 360)

            VStack(spacing: 0) {
                Banner(text: review.banner).padding([.horizontal, .top], 10)
                if let d = review.detail {
                    DetailView(state: state, detail: d).id(d.id)
                } else {
                    Text("Select an item on the left").foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
            .frame(minWidth: 460)
        }
    }

    private func run() {
        let line = command
        command = ""
        Task { await state.review.runCommand(line) }
    }
}

struct SectionBox<Content: View>: View {
    let title: String
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title.uppercased()).font(.caption).foregroundStyle(.secondary)
            content
        }
    }
}

struct DetailView: View {
    @Bindable var state: AppState
    let detail: ItemDetail
    @State private var sheet: Sheet?
    enum Sheet: Identifiable { case reject, skip, retry, editReply; var id: Int { hashValue } }
    @State private var text = ""

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("!\(detail.mrIid) · item \(detail.id)").font(.title2).bold()
            HStack(spacing: 6) {
                Chip(text: detail.state.replacingOccurrences(of: "_", with: " ").lowercased(), color: .gray)
                if let c = detail.plan?.category { Chip(text: c.replacingOccurrences(of: "_", with: " "), color: .gray) }
                if detail.uiChange { Chip(text: "UI change · needs a visual check", color: .blue) }
                if let author = detail.comment?.author { Text(verbatim: author).font(.caption).foregroundStyle(.secondary) }
            }
        }
    }

    /// One line that answers "is it safe?": checks, the AI reviewer's verdict, violations, policy.
    private var verdictStrip: some View {
        HStack(spacing: 6) {
            if let c = detail.checks {
                let t = c.replacingOccurrences(of: "Checks: ", with: "")
                Chip(text: t, color: t.lowercased().contains("fail") ? .red : (t.contains("build ok") ? .green : .orange))
            }
            if let r = detail.reviewer { Chip(text: "AI review: \(r.verdict)", color: r.verdict == "resolves" ? .green : .orange) }
            if let t = detail.regressionTest {
                switch (t.status, t.proof) {
                case ("added", "verified"): Chip(text: "test fails before, passes after", color: .green)
                case ("added", "not_reproducing"): Chip(text: "test does not reproduce", color: .red)
                case ("added", "missing"): Chip(text: "test missing", color: .red)
                case ("added", _): Chip(text: "test added, not proven", color: .orange).help("No test command is configured, so it was not run on the original code")
                case ("not_needed", _): Chip(text: "no test needed", color: .gray).help(t.note)
                default: Chip(text: "no regression test", color: .orange).help(t.note.isEmpty ? "The agent did not add a test that reproduces the comment" : t.note)
                }
            }
            if !detail.violations.isEmpty { Chip(text: "\(detail.violations.count) violation(s)", color: .red) }
            if let p = detail.policy { Chip(text: "policy: \(p.action)", color: p.action.lowercased().contains("auto") ? .green : .orange).help(p.reasons.joined(separator: "; ")) }
        }
    }

    private func commentCard(_ c: ItemDetail.Comment) -> some View {
        let parts = ReviewText.split(c.text)
        return Card(title: "What the reviewer asked") {
            if let tag = parts.tag { Chip(text: tag, color: .orange) }
            ForEach(Array(ReviewText.blocks(parts.body).enumerated()), id: \.offset) { _, block in
                switch block {
                case .text(let t): Text(ReviewText.inline(t)).lineSpacing(3).textSelection(.enabled)
                case .code(let lang, let body): CommentCodeBlock(lang: lang, code: body)
                }
            }
            if !detail.violations.isEmpty {
                ForEach(detail.violations, id: \.self) { Text(verbatim: "⚠ \($0)").foregroundStyle(.red).font(.callout) }
            }
        }
    }

    private func planCard(_ p: ItemDetail.Plan) -> some View {
        Card(title: "What the agent did") {
            Text(ReviewText.inline(p.summary)).font(.body.weight(.semibold)).lineSpacing(3).textSelection(.enabled)
            if let s = p.scenario, !s.isEmpty {
                VStack(alignment: .leading, spacing: 3) {
                    Text("TEST SCENARIO").font(.caption2.weight(.semibold)).foregroundStyle(.secondary)
                    Text(ReviewText.inline(s)).lineSpacing(2).textSelection(.enabled)
                }
                .padding(8).frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.blue.opacity(0.10), in: .rect(cornerRadius: 8))
            }
            ForEach(Array(p.steps.enumerated()), id: \.offset) { i, step in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text("\(i + 1)").font(.caption.monospacedDigit()).frame(width: 18, height: 18)
                        .background(Color.gray.opacity(0.25), in: .circle)
                    Text(ReviewText.inline(step)).foregroundStyle(.secondary).lineSpacing(2).textSelection(.enabled)
                }
            }
            ForEach(p.files, id: \.self) { f in
                HStack(spacing: 6) {
                    Image(systemName: "doc.text").foregroundStyle(.secondary)
                    Text(verbatim: URL(fileURLWithPath: f).lastPathComponent).font(.system(size: 12, weight: .semibold, design: .monospaced))
                    Text(verbatim: URL(fileURLWithPath: f).deletingLastPathComponent().path).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.head)
                }.textSelection(.enabled)
            }
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    header
                    verdictStrip
                    if let c = detail.comment { commentCard(c) }
                    if let p = detail.plan { planCard(p) }
                    if let diff = detail.diff, !diff.isEmpty {
                        Card(title: "Change") { DiffView(text: diff) }
                    }
                    if let r = detail.reviewer, !r.notes.isEmpty {
                        DisclosureGroup("Why the AI reviewer said “\(r.verdict)”") {
                            Text(ReviewText.inline(r.notes)).foregroundStyle(.secondary).padding(.top, 4).frame(maxWidth: .infinity, alignment: .leading)
                        }.padding(.horizontal, 2)
                    }
                    if !detail.evidence.isEmpty || !detail.missingEvidence.isEmpty {
                        SectionBox(title: "UI evidence") {
                            ForEach(detail.missingEvidence, id: \.self) { Text("\($0): no evidence for the current build").foregroundStyle(.orange) }
                            ForEach(Array(detail.evidence.enumerated()), id: \.offset) { _, e in
                                Text(verbatim: "\(e.platform) · \(e.status)\(e.olderBuild ? " · older build" : ""): \(e.summary)").font(.callout)
                                ScrollView(.horizontal) {
                                    HStack {
                                        ForEach(e.images, id: \.self) { path in
                                            if let url = safeEvidenceURL(path, root: state.evidenceRoot), let img = NSImage(contentsOf: url) {
                                                Image(nsImage: img).resizable().scaledToFit().frame(height: 260).clipShape(.rect(cornerRadius: 10))
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if let r = detail.draftReply { SectionBox(title: "Reply to post") { Text(verbatim: r).textSelection(.enabled) } }
                    if !detail.lastReason.isEmpty { Text(verbatim: "Last reason: \(detail.lastReason)").font(.caption).foregroundStyle(.secondary) }
                }
                .padding(14)
            }
            Divider()
            HStack {
                if detail.can("approve") {
                    Button("✓ Approve") { Task { await state.review.approve(detail.id) } }.buttonStyle(.borderedProminent).tint(.green)
                    Button("Edit reply & approve…") { text = detail.draftReply ?? ""; sheet = .editReply }
                }
                if detail.can("reject") { Button("✕ Reject…") { text = ""; sheet = .reject }.foregroundStyle(.red) }
                if detail.can("skip") { Button("Skip…") { text = ""; sheet = .skip } }
                if detail.can("implement") { Button("Implement") { Task { await state.review.implement(detail.id) } } }
                if detail.can("retry") { Button("Retry…") { text = ""; sheet = .retry } }
                if detail.can("ui_verify") { Button("▶ ui-verify") { Task { await state.review.uiVerify(detail.id) } } }
                Spacer()
                if state.review.busy { ProgressView().controlSize(.small) }
            }
            .disabled(state.review.busy)
            .padding(10)
        }
        .sheet(item: $sheet) { which in
            VStack(alignment: .leading, spacing: 10) {
                switch which {
                case .reject: Text("Reject item \(detail.id)").font(.headline); Text("Optional reason (posted on the thread when notices are on):").font(.caption)
                case .skip: Text("Skip item \(detail.id)").font(.headline); Text("Optional reason:").font(.caption)
                case .retry: Text("Retry item \(detail.id)").font(.headline); Text("Guidance for the next attempt (required):").font(.caption)
                case .editReply: Text("Edit the reply, then approve").font(.headline); Text("Secrets and disallowed text are refused by the CLI.").font(.caption)
                }
                TextEditor(text: $text).font(.body).frame(width: 440, height: which == .editReply ? 180 : 90).border(.quaternary)
                HStack {
                    Spacer()
                    Button("Cancel") { sheet = nil }
                    Button(which == .editReply ? "Approve" : "Confirm") {
                        let t = text, id = detail.id
                        sheet = nil
                        Task {
                            switch which {
                            case .reject: await state.review.reject(id, note: t)
                            case .skip: await state.review.skip(id, note: t)
                            case .retry: await state.review.retry(id, guidance: t)
                            case .editReply: await state.review.approve(id, editedReply: t)
                            }
                        }
                    }
                    .keyboardShortcut(.defaultAction).disabled(which == .retry && text.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .padding(18)
        }
    }
}


struct Chip: View {
    let text: String
    let color: Color
    var body: some View {
        Text(verbatim: text).font(.caption.weight(.medium)).padding(.horizontal, 8).padding(.vertical, 3)
            .background(color.opacity(0.18), in: .capsule).foregroundStyle(color == .gray ? Color.secondary : color)
    }
}

struct Card<Content: View>: View {
    let title: String
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title.uppercased()).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
            content
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.gray.opacity(0.12), in: .rect(cornerRadius: 10))
    }
}
