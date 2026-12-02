import Testing
@testable import MrAgentKit

@Suite struct DiffParserTests {
    let sample = """
    diff --git a/A/Pay.swift b/A/Pay.swift
    index 1ce4cf9..fcc5bee 100644
    --- a/A/Pay.swift
    +++ b/A/Pay.swift
    @@ -97,6 +97,8 @@ enum Pay {
         return a
     case .X:
         return b
    +case .APPLE:
    +    return "Apple"
     default:
    -    return old
    +    return new
     }
    diff --git a/B.swift b/B.swift
    --- a/B.swift
    +++ b/B.swift
    @@ -1 +1,2 @@
     keep
    +added
    """

    @Test func splitsFilesWithCountsAndPaths() {
        let files = DiffParser.parse(sample)
        #expect(files.map(\.path) == ["A/Pay.swift", "B.swift"])
        #expect(files[0].added == 3 && files[0].removed == 1 && files[1].added == 1 && files[1].removed == 0)
    }

    @Test func numbersLinesFromTheHunkHeader() {
        let h = DiffParser.parse(sample)[0].hunks[0]
        #expect(h.header.hasPrefix("@@ -97,6 +97,8 @@"))
        #expect(h.lines[0] == DiffLine(kind: .context, old: 97, new: 97, text: "    return a"))
        let add = h.lines.first { $0.text.contains("APPLE") }!
        #expect(add.kind == .added && add.old == nil && add.new == 100)
        let del = h.lines.first { $0.kind == .removed }!
        #expect(del.old == 101 && del.new == nil)
        let after = h.lines.last!
        #expect(after.kind == .context && after.old == 102 && after.new == 104)
    }

    @Test func aDiffWithoutFileHeadersStillShowsItsLines() {
        let files = DiffParser.parse("@@ -1 +1 @@\n-a\n+b")
        #expect(files.count == 1 && files[0].added == 1 && files[0].removed == 1)
    }

    @Test func emptyInputGivesNothing() { #expect(DiffParser.parse("").isEmpty) }
}
