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

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    VStack(alignment: .leading) {
                        Text("!\(detail.mrIid) · item \(detail.id)").font(.title2).bold()
                        Text("\(detail.comment?.author ?? "unknown") · \(detail.plan?.category ?? "-") · \(detail.state)").foregroundStyle(.secondary)
                        if detail.uiChange { Text("⚠ UI change — needs a visual check").foregroundStyle(.blue) }
                    }
                    if let c = detail.comment {
                        SectionBox(title: "Reviewer comment (untrusted, shown as plain text)") {
                            Text(verbatim: c.text).padding(.leading, 10).overlay(alignment: .leading) { Rectangle().fill(.quaternary).frame(width: 3) }
                        }
                    }
                    if let p = detail.plan {
                        SectionBox(title: "Plan (\(p.kind))") {
                            Text(verbatim: p.summary)
                            ForEach(p.steps, id: \.self) { Text(verbatim: "• \($0)").foregroundStyle(.secondary) }
                            if !p.files.isEmpty { Text(verbatim: "Files: " + p.files.joined(separator: ", ")).font(.caption).foregroundStyle(.secondary) }
                        }
                    }
                    if let c = detail.checks { SectionBox(title: "Checks") { Text(verbatim: c) } }
                    if let r = detail.reviewer { SectionBox(title: "Reviewer (\(r.verdict))") { Text(verbatim: r.notes) } }
                    if !detail.violations.isEmpty {
                        SectionBox(title: "Violations") { ForEach(detail.violations, id: \.self) { Text(verbatim: "• \($0)").foregroundStyle(.red) } }
                    }
                    if let p = detail.policy { SectionBox(title: "Policy") { Text(verbatim: "\(p.action): \(p.reasons.joined(separator: "; "))") } }
                    if let diff = detail.diff, !diff.isEmpty {
                        SectionBox(title: "Diff") {
                            ScrollView([.horizontal, .vertical]) {
                                Text(verbatim: diff).font(.system(size: 11, design: .monospaced)).textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .frame(maxHeight: 220).padding(6).background(.quaternary.opacity(0.4), in: .rect(cornerRadius: 8))
                        }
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
