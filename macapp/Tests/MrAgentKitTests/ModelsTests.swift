import Foundation
import Testing
@testable import MrAgentKit

@Suite struct ModelsTests {
    @Test func queueDecodes() throws {
        let q = try JSONCoding.decoder().decode(QueueSnapshot.self, from: fixture("queue"))
        #expect(q.paused == "")
        #expect(q.items.map(\.id) == [1, 2, 3])
        #expect(q.items[0].uiChange && q.items[0].category == "small_refactor" && q.items[0].mrIid == 552)
        #expect(q.items[2].isEscalated)
    }

    @Test func detailDecodesACodeItem() throws {
        let d = try JSONCoding.decoder().decode(ItemDetail.self, from: fixture("show-code"))
        #expect(d.comment == .init(author: "an.nguyen", text: "The title is cut off on SE."))
        #expect(d.plan?.kind == "code_change" && d.plan?.files == ["HomeBannerCell.swift"])
        #expect(d.reviewer?.verdict == "resolves" && d.diff?.contains("+new") == true)
        #expect(d.evidence.count == 1 && d.evidence[0].platform == "ios" && d.evidence[0].images.count == 1)
        #expect(d.actions == ["approve", "reject", "skip", "retry", "ui_verify"] && d.can("ui_verify"))
        #expect(d.draftReply?.hasPrefix("Done: it wraps now.") == true)
    }

    @Test func detailDecodesAReplyAndAnEscalatedItem() throws {
        let r = try JSONCoding.decoder().decode(ItemDetail.self, from: fixture("show-reply"))
        #expect(r.plan?.kind == "question" && !r.can("ui_verify") && r.evidence.isEmpty)
        let e = try JSONCoding.decoder().decode(ItemDetail.self, from: fixture("show-escalated"))
        #expect(e.can("implement") && !e.can("approve"))
    }

    @Test func missingOptionalPartsDecodeAsNilOrEmptyAndUnknownFieldsAreIgnored() throws {
        let json = #"{"id":9,"project_id":1,"mr_iid":2,"state":"NEW","brand_new_field":{"x":1}}"#
        let d = try JSONCoding.decoder().decode(ItemDetail.self, from: Data(json.utf8))
        #expect(d.comment == nil && d.plan == nil && d.diff == nil && d.violations.isEmpty && d.actions.isEmpty && d.evidence.isEmpty)
    }

    @Test func aBrokenDocumentThrows() {
        #expect(throws: (any Error).self) { try JSONCoding.decoder().decode(QueueSnapshot.self, from: Data("{\"items\": 5}".utf8)) }
    }

    @Test func statusDoctorAndConfigDecode() throws {
        let s = try JSONCoding.decoder().decode(AgentStatus.self, from: fixture("status"))
        #expect(!s.running && s.pid == nil && s.tokensToday == 1234 && s.tokensPerDay == 5_000_000)
        let d = try JSONCoding.decoder().decode(DoctorReport.self, from: fixture("doctor"))
        #expect(d.checks.first(where: { $0.name == "token" })?.ok == false)
        let c = try JSONCoding.decoder().decode(EditableConfig.self, from: fixture("config"))
        #expect(c.gitlabUrl == "https://gitlab.example.com" && c.projects["129"]?.uiVerify.ios?.appId == "vn.app")
        #expect(c.projects["129"]?.uiVerify.android == nil && c.limits.tokensPerDay == 5_000_000)
    }

    @Test func configEncodesBackToTheSnakeCaseShapeThePythonSideExpects() throws {
        let c = try JSONCoding.decoder().decode(EditableConfig.self, from: fixture("config"))
        let obj = try JSONSerialization.jsonObject(with: JSONCoding.encoder().encode(c)) as! [String: Any]
        #expect(Set(obj.keys) == ["gitlab_url", "poll_seconds", "only_own_mrs", "skip_notices", "auto_rebase", "limits", "projects"])
        let ios = (((obj["projects"] as! [String: Any])["129"] as! [String: Any])["ui_verify"] as! [String: Any])["ios"] as! [String: Any]
        #expect(Set(ios.keys) == ["app_id", "device", "build_cmd", "app_path"])  // no `image` for iOS
    }
}
