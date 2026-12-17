import XCTest
@testable import GravedecayKit

final class GraveSummaryTests: XCTestCase {
    private func sampleSummary() -> Data {
        Data(#"{"product":"gravedecay","api_version":1,"node":{"host":"Mac","platform":"macos","mode":"companion","uptime_s":null},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":0},"health":{"services_failed":0,"containers_problem":0},"links":{}}"#.utf8)
    }

    func testOSLogoUsesValidatedKeyAndSupportsOldSummaries() {
        let raw = #"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"linux","mode":"developer","os_icon":"archlinux","os_name":"Omarchy"},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":0},"health":{"services_failed":0,"containers_problem":0},"links":{}}"#
        let summary = GraveSummary.decode(Data(raw.utf8))!
        XCTAssertEqual(GravePresentation.osIcon(summary.node), "archlinux")
        XCTAssertEqual(summary.node.os_name, "Omarchy")
        let malicious = GraveSummary.decode(Data(raw.replacingOccurrences(of: "archlinux", with: "../../secret").utf8))!
        XCTAssertEqual(GravePresentation.osIcon(malicious.node), "tux")
        let legacy = GraveSummary.decode(Data(raw.replacingOccurrences(of: #","os_icon":"archlinux","os_name":"Omarchy""#, with: "").utf8))!
        XCTAssertNil(legacy.node.os_icon)
        XCTAssertEqual(GravePresentation.osIcon(legacy.node), "tux")
    }

    func testPlotIdentityAndConnectionAreIndependentOfT3State() throws {
        XCTAssertEqual(GravePresentation.accent("MAC.TAIL.TS.NET."), 0xc399ed)
        XCTAssertEqual(GravePresentation.accent("vm.tail.ts.net"), 0xf194b0)
        XCTAssertEqual(GravePresentation.machineIcon("container"), "shippingbox")
        let data = sampleSummary()
        let old = try XCTUnwrap(GraveSummary.decode(data))
        XCTAssertEqual(GravePresentation.connection(summary: old, reachable: true), "Dashboard reachable · T3 status unknown")
        var value = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        value["health"] = ["services_failed": 0, "containers_problem": 0, "t3": "stopped"]
        let stopped = try XCTUnwrap(GraveSummary.decode(JSONSerialization.data(withJSONObject: value)))
        XCTAssertEqual(GravePresentation.connection(summary: stopped, reachable: true), "Dashboard reachable · T3 stopped")
        XCTAssertEqual(GravePresentation.connection(summary: stopped, reachable: true, checking: true), "Checking connection…")
        XCTAssertEqual(GravePresentation.connection(summary: stopped, reachable: false), "Unreachable — check Tailscale or dashboard")
    }
    func testSavedPlotsSurviveRestartAndFailedDiscoveryWithoutLosingIdentity() throws {
        let summary = try XCTUnwrap(GraveSummary.decode(sampleSummary()))
        let mac = GravePlot(candidate: .init(id: "mac", dns: "mac.tail.ts.net", name: "Mac"), summary: summary)
        let vm = GravePlot(candidate: .init(id: "vm", dns: "vm.tail.ts.net", name: "VM"), summary: summary)
        let restored = GravePlot.restore(try JSONEncoder().encode([mac, vm]))
        XCTAssertEqual(restored.map(\.id), ["mac", "vm"])
        XCTAssertTrue(restored.allSatisfy { !$0.reachable })
        XCTAssertEqual(restored[0].lastSeen.timeIntervalSince1970, mac.lastSeen.timeIntervalSince1970, accuracy: 0.001)
        let merged = GravePlot.merge(saved: restored, discovered: [vm])
        XCTAssertEqual(merged.count, 2)
        XCTAssertEqual(merged.first { $0.id == "mac" }?.reachable, false)
        XCTAssertEqual(merged.first { $0.id == "vm" }?.reachable, true)
        XCTAssertEqual(GravePlot.merge(saved: merged, discovered: []).count, 2)
        let renamed = GravePlot(candidate: .init(id: "vm", dns: "new.tail.ts.net", name: "Renamed VM"), summary: summary)
        let updated = GravePlot.merge(saved: merged, discovered: [renamed])
        XCTAssertEqual(updated.count, 2)
        XCTAssertEqual(updated.first { $0.id == "vm" }?.candidate.dns, "new.tail.ts.net")
    }

    func testSavedPlotsRejectCorruptAndUnsafeInventory() throws {
        XCTAssertTrue(GravePlot.restore(Data("bad json".utf8)).isEmpty)
        XCTAssertTrue(GravePlot.restore(Data(repeating: 65, count: 1_048_577)).isEmpty)
        let summary = try XCTUnwrap(GraveSummary.decode(sampleSummary()))
        let unsafe = GravePlot(candidate: .init(id: "bad", dns: "vm.ts.net@evil.example", name: "Bad"), summary: summary)
        XCTAssertTrue(GravePlot.restore(try JSONEncoder().encode([unsafe])).isEmpty)
        let good = GravePlot(candidate: .init(id: "mac", dns: "mac.tail.ts.net", name: "Mac"), summary: summary)
        XCTAssertEqual(GravePlot.restore(try JSONEncoder().encode([good, good])).count, 1)
    }

    func testTailscaleStateKeepsUnavailableDistinctFromMissing() {
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: false, statusData: nil), .missing)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: nil), .unavailable)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{"BackendState":"NeedsLogin"}"#.utf8)), .loggedOut)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{"BackendState":"Stopped"}"#.utf8)), .loggedOut)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{"BackendState":"NeedsMachineAuth"}"#.utf8)), .loggedOut)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{"BackendState":"Running"}"#.utf8)), .running)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{}"#.utf8)), .unavailable)
        XCTAssertEqual(GraveDiscovery.tailscaleState(executableFound: true, statusData: Data(#"{"BackendState":"Starting"}"#.utf8)), .unavailable)
    }

    func testCandidatesFilterAndDeduplicate() {
        let input = #"{"Self":{"Online":true,"DNSName":"One.Tail.ts.net.","ID":"1"},"Peer":{"a":{"Online":true,"DNSName":"two.tail.ts.net","StableID":"2"},"b":{"Online":true,"DNSName":"bad_thing","ID":"3"},"c":{"Online":true,"DNSName":"other.tail.ts.net","ID":"1"}}}"#.data(using: .utf8)!
        XCTAssertEqual(GraveDiscovery.candidates(statusData: input), [GraveCandidate(id: "1", dns: "one.tail.ts.net", name: "one.tail.ts.net"), GraveCandidate(id: "2", dns: "two.tail.ts.net", name: "two.tail.ts.net")])
    }
    func testSelectedGraveFallsBackToFirstReachableCandidate() {
        let graves = [GraveCandidate(id: "first", dns: "first.tail.ts.net", name: "first"), GraveCandidate(id: "second", dns: "second.tail.ts.net", name: "second")]
        XCTAssertEqual(GraveDiscovery.selectedID(previousID: nil, candidates: graves), "first")
        XCTAssertEqual(GraveDiscovery.selectedID(previousID: "second", candidates: graves), "second")
        XCTAssertEqual(GraveDiscovery.selectedID(previousID: "missing", candidates: graves), "first")
        XCTAssertNil(GraveDiscovery.selectedID(previousID: "second", candidates: []))
    }
    func testSummaryValidationAndFormatting() {
        let data = #"{"product":"gravedecay","api_version":1,"observed_at":"2026-08-23T12:00:00Z","node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":90061},"resources":{"cpu_pct":4.2,"memory_pct":31.1,"disk_pct":42,"cpu_temp_c":null,"gpu_temp_c":54},"activity":{"sessions_live":1,"sessions_frozen":2},"health":{"services_failed":1,"containers_problem":2},"links":{"dashboard":"/grave/","t3":"/","terminal":"/term/","network":"/net/"}}"#.data(using: .utf8)!
        XCTAssertEqual(GraveSummary.decode(data)?.problems, 3)
        XCTAssertEqual(GravePresentation.percent(4.2), "4%")
        XCTAssertEqual(GravePresentation.temperature(54), "54°C")
        XCTAssertEqual(GravePresentation.uptime(90061), "1d 1h")
        XCTAssertNil(GraveSummary.decode(Data("{}".utf8)))
    }
    func testSafeSameHostLinks() {
        XCTAssertEqual(GravePresentation.link(host: "grave.tail.ts.net", path: "/grave/")?.host, "grave.tail.ts.net")
        XCTAssertEqual(GravePresentation.link(host: "GRAVE.tail.ts.net.", path: "/grave/")?.host, "grave.tail.ts.net")
        XCTAssertNil(GravePresentation.link(host: "gråve.tail.ts.net", path: "/grave/"))
        XCTAssertNil(GravePresentation.link(host: "grave.tail.ts.net", path: "//elsewhere"))
        XCTAssertNil(GravePresentation.link(host: "grave.tail.ts.net", path: "/bad\\path"))
    }

    func testSetupCapabilityIsOptionalAndOnlyOpensDashboardControls() throws {
        let data = sampleSummary()
        var value = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertNil(GraveSummary.decode(data)?.links.t3_setup)
        XCTAssertNil(GraveSummary.decode(data)?.links.discord_models)
        value["links"] = ["t3_setup": "/grave/", "discord_models": "/grave/"]
        let summary = try XCTUnwrap(GraveSummary.decode(JSONSerialization.data(withJSONObject: value)))
        XCTAssertEqual(GravePresentation.discordModelsLink(host: "vm.tail.ts.net", path: summary.links.discord_models)?.absoluteString,
                       "https://vm.tail.ts.net/grave/#discord-models")
        XCTAssertEqual(summary.links.t3_setup, "/grave/")
        XCTAssertEqual(GravePresentation.t3SetupLink(host: "vm.tail.ts.net", path: summary.links.t3_setup)?.absoluteString,
                       "https://vm.tail.ts.net/grave/#t3-setup")
        for path in ["//evil.example", "/term/", "/grave/?token=secret", "/grave/#token=secret"] {
            XCTAssertNil(GravePresentation.discordModelsLink(host: "vm.tail.ts.net", path: path))
            XCTAssertNil(GravePresentation.t3SetupLink(host: "vm.tail.ts.net", path: path))
        }
    }

    func testCapabilitiesRequirePublishedSafeTerminal() throws {
        let summary = try XCTUnwrap(GraveSummary.decode(Data(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"companion"},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":0},"health":{"services_failed":0,"containers_problem":0},"links":{"dashboard":"/grave/","terminal":"/elsewhere","network":"/net/"}}"#.utf8)))
        XCTAssertNil(summary.capabilities.terminal)
        XCTAssertNil(GravePresentation.safePath("/grave/../term"))
        XCTAssertNil(BoxConfig(host: "grave.tail.ts.net", terminalPath: "/elsewhere"))
        XCTAssertEqual(BoxConfig(host: "grave.tail.ts.net", terminalPath: "/term/")?.terminalWebSocketURL().path, "/term/ws")
    }

    func testHostOwnerUsesSelfAndRejectsMissingOrInvalidIdentity() {
        func owner(_ json: String) -> String? { MacHostIdentity.owner(Data(json.utf8)) }
        XCTAssertEqual(owner(#"{"BackendState":"Running","Self":{"UserID":42},"User":{"1":{"LoginName":"wrong@example.test"},"42":{"LoginName":"owner@example.test"}}}"#), "owner@example.test")
        XCTAssertNil(owner(#"{"BackendState":"Stopped","Self":{"UserID":42},"User":{"42":{"LoginName":"owner@example.test"}}}"#))
        XCTAssertNil(owner(#"{"BackendState":"Running","Self":{"UserID":42},"User":{"1":{"LoginName":"wrong@example.test"}}}"#))
        XCTAssertNil(owner(#"{"BackendState":"Running","Self":{"UserID":42},"User":{"42":{"LoginName":"owner@example.test,other@example.test"}}}"#))
        XCTAssertNil(owner("{}"))
    }

    func testTerminalTokenResponseClassification() {
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(#"{"token":"abc"}"#.utf8), statusCode: 200), .token("abc"))
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(#"{"token":""}"#.utf8), statusCode: 200), .token(""))
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(#"{"token":null}"#.utf8), statusCode: 200), .token(""))
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(#"{}"#.utf8), statusCode: 200), .invalidResponse)
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(#"{"token":1}"#.utf8), statusCode: 200), .invalidResponse)
        XCTAssertEqual(TerminalTokenResponse.classify(data: Data(), statusCode: 404), .http(404))
    }

    func testConditionsAndClampedFormatting() {
        let summary = GraveSummary.decode(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":-1},"resources":{},"activity":{"sessions_live":1,"sessions_frozen":1},"health":{"services_failed":-2,"containers_problem":3},"links":{}}"#.data(using: .utf8)!)!
        XCTAssertEqual(summary.problems, 3)
        XCTAssertEqual(GravePresentation.condition(summary: summary, reachable: false), .unreachable)
        XCTAssertEqual(GravePresentation.condition(summary: summary, reachable: true), .warning)
        let active = GraveSummary.decode(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":0},"resources":{},"activity":{"sessions_live":1,"sessions_frozen":1},"health":{"services_failed":0,"containers_problem":0},"links":{}}"#.data(using: .utf8)!)!
        XCTAssertEqual(GravePresentation.condition(summary: active, reachable: true), .active)
        let frozen = GraveSummary.decode(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":0},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":1},"health":{"services_failed":0,"containers_problem":0},"links":{}}"#.data(using: .utf8)!)!
        XCTAssertEqual(GravePresentation.condition(summary: frozen, reachable: true), .frozen)
        let healthy = GraveSummary.decode(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":0},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":0},"health":{"services_failed":0,"containers_problem":0},"links":{}}"#.data(using: .utf8)!)!
        XCTAssertEqual(GravePresentation.condition(summary: healthy, reachable: true), .healthy)
        XCTAssertEqual(GravePresentation.condition(summary: nil, reachable: true), .unreachable)
        XCTAssertEqual(GravePresentation.uptime(-1), "0h 0m")
        XCTAssertEqual(GravePresentation.uptime(1e308), "106751991167300d 15h")
        XCTAssertEqual(GravePresentation.uptime(.infinity), "—")
        XCTAssertEqual(GravePresentation.age(Date.now.addingTimeInterval(-10)), "10s ago")
        XCTAssertEqual(GravePresentation.age(Date.now.addingTimeInterval(-90)), "1m ago")
        XCTAssertEqual(GravePresentation.age(Date.now.addingTimeInterval(-7_200)), "2h ago")
        XCTAssertEqual(GravePresentation.age(Date.now.addingTimeInterval(-172_800)), "2d ago")
        XCTAssertEqual(GravePresentation.age(Date.now.addingTimeInterval(60)), "just now")
    }

    func testProblemCountSaturates() {
        let summary = GraveSummary.decode(#"{"product":"gravedecay","api_version":1,"node":{"host":"grave","platform":"macos","mode":"developer","uptime_s":0},"resources":{},"activity":{"sessions_live":0,"sessions_frozen":0},"health":{"services_failed":9223372036854775807,"containers_problem":9223372036854775807},"links":{}}"#.data(using: .utf8)!)!
        XCTAssertEqual(summary.problems, Int.max)
    }
}
