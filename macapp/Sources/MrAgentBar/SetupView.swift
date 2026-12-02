import SwiftUI
import AppKit
import MrAgentKit

struct SetupView: View {
    @Bindable var state: AppState
    @State private var confirming = false
    @State private var newId = ""
    @State private var newPath = ""
    @State private var adding = false
    @State private var cliDraft = ""

    var body: some View {
        let setup = state.setup
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Banner(text: setup.banner)
                if let m = setup.message { Text(m).foregroundStyle(.green) }

                GroupBox("First-time setup") {
                    VStack(alignment: .leading, spacing: 8) {
                        check("mr-agent command", state.cliURL != nil, state.cliURL?.path ?? "not found: run scripts/install-cli.sh")
                        ForEach(setup.doctor?.checks ?? []) { c in check(c.name, c.ok, c.detail) }
                        HStack {
                            Button("Test connection") { Task { await setup.test() } }
                            Button("Change GitLab token…") { openTerminal("setup") }
                            Text("The token is typed in Terminal; this app never sees it.").font(.caption).foregroundStyle(.secondary)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                }

                if setup.draft != nil {
                    GroupBox("GitLab") {
                        Form {
                            TextField("GitLab URL", text: bind(\.gitlabUrl))
                            Stepper("Poll every \(setup.draft!.pollSeconds) s", value: bind(\.pollSeconds), in: 10...3600, step: 10)
                            Toggle("Only my own MRs", isOn: bind(\.onlyOwnMrs))
                            Toggle("Post a short reason on threads the agent skips", isOn: bind(\.skipNotices))
                            Toggle("Rebase idle MRs automatically", isOn: bind(\.autoRebase))
                        }.padding(6)
                    }
                    GroupBox("Projects") {
                        VStack(alignment: .leading, spacing: 10) {
                            ForEach(setup.draft!.projects.keys.sorted(), id: \.self) { id in ProjectEditor(setup: setup, id: id) }
                            Button("+ Add project…") { adding = true }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    GroupBox("Limits") {
                        Form {
                            intField("Tokens per day", bindLimit(\.tokensPerDay))
                            intField("Tokens per call", bindLimit(\.tokensPerCall))
                            intField("Pushes per hour", bindLimit(\.pushPerHour))
                            intField("Replies per day", bindLimit(\.replyPerDay))
                        }.padding(6)
                    }
                    HStack {
                        Button("Review changes & save…") { confirming = true }.disabled(!setup.isDirty || setup.busy).buttonStyle(.borderedProminent)
                        Button("Discard changes") { setup.discard() }.disabled(!setup.isDirty)
                        if setup.busy { ProgressView().controlSize(.small) }
                    }
                }

                GroupBox("This app") {
                    Form {
                        HStack {
                            TextField("mr-agent path (blank = auto)", text: $cliDraft).onSubmit { state.setCLIPath(cliDraft) }
                            Button("Apply") { state.setCLIPath(cliDraft) }.disabled(cliDraft == state.cliPath)
                        }
                        Picker("Refresh every", selection: $state.refreshSeconds) {
                            Text("15 seconds").tag(15); Text("30 seconds").tag(30); Text("1 minute").tag(60); Text("5 minutes").tag(300)
                        }
                        Toggle("Notify me about new items", isOn: Binding(
                            get: { UserDefaults.standard.object(forKey: "notifyNewItems") as? Bool ?? true },
                            set: { UserDefaults.standard.set($0, forKey: "notifyNewItems") }))
                    }.padding(6)
                }
                Text("Settings live in ~/.config/mr-agent/config.toml and are changed only through `mr-agent config apply`, which validates them and keeps a backup.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .padding(20)
        }
        .task { cliDraft = state.cliPath; await state.setup.load(); await state.setup.test() }
        .sheet(isPresented: $confirming) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Save these changes?").font(.headline)
                ForEach(setup.changes, id: \.self) { Text(verbatim: "• \($0)").font(.callout) }
                if setup.changes.contains(where: { $0.contains("the agent runs it") }) {
                    Text("Build, test and lint commands are run by the agent on your machine. Only save commands you trust.").foregroundStyle(.orange).font(.callout)
                }
                HStack { Spacer(); Button("Cancel") { confirming = false }
                    Button("Save") { confirming = false; Task { await setup.save() } }.keyboardShortcut(.defaultAction) }
            }.padding(18).frame(width: 460)
        }
        .sheet(isPresented: $adding) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Add a project").font(.headline)
                TextField("GitLab project ID (a number)", text: $newId)
                HStack {
                    TextField("Local repository folder", text: $newPath)
                    Button("Choose…") {
                        let p = NSOpenPanel(); p.canChooseDirectories = true; p.canChooseFiles = false
                        if p.runModal() == .OK, let u = p.url { newPath = u.path }
                    }
                }
                HStack { Spacer(); Button("Cancel") { adding = false }
                    Button("Add") {
                        if let id = Int(newId.trimmingCharacters(in: .whitespaces)), setup.addProject(id: id, localPath: newPath) == nil { adding = false; newId = ""; newPath = "" }
                    }.keyboardShortcut(.defaultAction) }
            }.padding(18).frame(width: 460)
        }
    }

    private func check(_ name: String, _ ok: Bool, _ detail: String) -> some View {
        HStack(alignment: .top) {
            Image(systemName: ok ? "checkmark.circle.fill" : "xmark.octagon.fill").foregroundStyle(ok ? .green : .red)
            Text(name).bold()
            Text(verbatim: detail).foregroundStyle(.secondary).textSelection(.enabled)
        }
    }

    private func bind<T>(_ kp: WritableKeyPath<EditableConfig, T>) -> Binding<T> {
        Binding(get: { state.setup.draft![keyPath: kp] }, set: { state.setup.draft![keyPath: kp] = $0 })
    }
    private func bindLimit(_ kp: WritableKeyPath<LimitSettings, Int>) -> Binding<Int> {
        Binding(get: { state.setup.draft!.limits[keyPath: kp] }, set: { state.setup.draft!.limits[keyPath: kp] = $0 })
    }
    private func intField(_ title: String, _ b: Binding<Int>) -> some View { TextField(title, value: b, format: .number.grouping(.never)) }

    private func openTerminal(_ sub: String) {
        guard let exe = state.cliURL?.path else { return }
        let quoted = "'" + exe.replacingOccurrences(of: "'", with: "'\\''") + "'"
        let script = "tell application \"Terminal\"\nactivate\ndo script \"\(quoted.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")) \(sub)\"\nend tell"
        var err: NSDictionary?
        NSAppleScript(source: script)?.executeAndReturnError(&err)
    }
}

struct ProjectEditor: View {
    @Bindable var setup: SetupModel
    let id: String
    @State private var open = false

    private func b<T>(_ kp: WritableKeyPath<ProjectSettings, T>) -> Binding<T> {
        Binding(get: { setup.draft!.projects[id]![keyPath: kp] }, set: { setup.draft!.projects[id]![keyPath: kp] = $0 })
    }
    private func platform(_ kp: WritableKeyPath<UiVerifySettings, PlatformSettings?>, android: Bool) -> some View {
        let on = Binding(get: { setup.draft!.projects[id]!.uiVerify[keyPath: kp] != nil },
                         set: { setup.draft!.projects[id]!.uiVerify[keyPath: kp] = $0 ? PlatformSettings(image: android ? "" : nil) : nil })
        return VStack(alignment: .leading) {
            Toggle(android ? "Android UI verify" : "iOS UI verify", isOn: on)
            if on.wrappedValue {
                let p = Binding(get: { setup.draft!.projects[id]!.uiVerify[keyPath: kp] ?? PlatformSettings() },
                                set: { setup.draft!.projects[id]!.uiVerify[keyPath: kp] = $0 })
                TextField(android ? "Application ID" : "Bundle ID", text: p.appId)
                TextField(android ? "Device profile (e.g. pixel_6)" : "Simulator (e.g. iPhone 17 Pro)", text: p.device)
                TextField("Build command", text: p.buildCmd)
                TextField(android ? "APK path" : "App path", text: p.appPath)
                buildTest(platform: android ? "android" : "ios")
                if android { TextField("System image (system-images;android-34;google_apis;arm64-v8a)", text: Binding(get: { p.wrappedValue.image ?? "" }, set: { var v = p.wrappedValue; v.image = $0; p.wrappedValue = v })) }
            }
        }
    }

    private func buildTest(platform: String) -> some View {
        let key = "\(id)-\(platform)"
        return VStack(alignment: .leading, spacing: 4) {
            HStack {
                Button("Test build command") { Task { await setup.testBuild(project: Int(id) ?? 0, platform: platform) } }
                    .disabled(setup.isDirty || setup.testingBuild != nil || setup.busy)
                if setup.testingBuild == key { ProgressView().controlSize(.small); Text("Building… this can take minutes").font(.caption).foregroundStyle(.secondary) }
                else if setup.isDirty { Text("Save first: it tests the saved settings").font(.caption).foregroundStyle(.secondary) }
            }
            if let r = setup.buildResults[key] {
                Text(verbatim: (r.ok ? "✓ " : "✗ ") + r.message).font(.caption).foregroundStyle(r.ok ? .green : .red).textSelection(.enabled)
            }
        }
    }

    var body: some View {
        DisclosureGroup("Project \(id) — \(URL(fileURLWithPath: setup.draft!.projects[id]!.localPath).lastPathComponent)", isExpanded: $open) {
            VStack(alignment: .leading, spacing: 8) {
                TextField("Local repository folder", text: b(\.localPath))
                TextField("Build command", text: b(\.buildCmd))
                TextField("Test command", text: b(\.testCmd))
                TextField("Lint command", text: b(\.lintCmd))
                Toggle("Wait for CI before delivering", isOn: b(\.ciRequired))
                Toggle("UI verification enabled", isOn: Binding(get: { setup.draft!.projects[id]!.uiVerify.enabled }, set: { setup.draft!.projects[id]!.uiVerify.enabled = $0 }))
                Toggle("Run it automatically", isOn: Binding(get: { setup.draft!.projects[id]!.uiVerify.auto }, set: { setup.draft!.projects[id]!.uiVerify.auto = $0 }))
                platform(\.ios, android: false)
                platform(\.android, android: true)
            }.padding(.top, 6)
        }
    }
}
