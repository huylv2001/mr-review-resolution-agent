import Foundation
import Observation

@MainActor @Observable
public final class AgentModel {
    public private(set) var status: AgentStatus?
    public private(set) var banner: String?
    public private(set) var busy = false
    private let client: CLIClient?

    public init(client: CLIClient?) { self.client = client }

    public var tokenFraction: Double {
        guard let s = status, s.tokensPerDay > 0 else { return 0 }
        return min(1, Double(s.tokensToday) / Double(s.tokensPerDay))
    }

    public func refresh() async {
        guard let client else { banner = CLIError.notFound.localizedDescription; return }
        do { status = try await client.status(); banner = nil } catch { banner = error.localizedDescription }
    }

    private func perform(_ op: (CLIClient) async throws -> String) async {
        guard let client, !busy else { return }
        busy = true
        defer { busy = false }
        do { _ = try await op(client); banner = nil } catch { banner = error.localizedDescription }
        await refresh()
    }

    public func start() async { await perform { try await $0.start() } }
    public func stop() async { await perform { try await $0.stop() } }
    public func pause() async { await perform { try await $0.pause() } }
    public func resume() async { await perform { try await $0.resume() } }
}
