import Foundation
import Testing
@testable import MrAgentKit

@Suite struct ReviewTextTests {
    @Test func stripsTheBotMarkerAndLiftsTheSeverityTag() {
        let raw = "<!-- ocr-13205-26363-5d19 -->\n[bug · medium]\nThe badge holds a long list.\n\nSecond paragraph."
        let c = ReviewText.split(raw)
        #expect(c.tag == "bug · medium")
        #expect(c.body == "The badge holds a long list.\n\nSecond paragraph.")
    }

    @Test func plainTextIsLeftAlone() {
        let c = ReviewText.split("Please rename this.")
        #expect(c.tag == nil && c.body == "Please rename this.")
    }

    @Test func aBracketInTheMiddleIsNotATag() {
        #expect(ReviewText.split("Use arr[0] here.").tag == nil)
    }

    @Test func inlineMarkdownRendersCodeButNeverLinks() {
        let a = ReviewText.inline("Use `fixedSize()` and [click](https://evil.example) or **bold**.")
        #expect(String(a.characters) == "Use fixedSize() and click or bold.")
        #expect(a.runs.contains { $0.inlinePresentationIntent?.contains(.code) == true })
        #expect(!a.runs.contains { $0.link != nil })
    }

    @Test func textThatIsNotMarkdownStillShows() {
        #expect(String(ReviewText.inline("a * b _ c").characters).contains("a"))
    }

    @Test func splitsFencedCodeFromProseKeepingLineBreaks() {
        let raw = "Suggestion:\n```suggestion:-0+0\nlet a = 1\n    let b = 2\n```\nThanks"
        #expect(ReviewText.blocks(raw) == [.text("Suggestion:"), .code(lang: "suggestion:-0+0", body: "let a = 1\n    let b = 2"), .text("Thanks")])
    }

    @Test func anUnclosedFenceRunsToTheEnd() {
        #expect(ReviewText.blocks("```swift\nx") == [.code(lang: "swift", body: "x")])
    }
}
