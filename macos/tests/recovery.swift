import Foundation

// Invoke with macos/tests/recovery.sh. Only the disposable test worker can crash.
@main
struct RecoveryChecks {
    static func expect(_ condition: () -> Bool, _ message: String) {
        let end = Date().addingTimeInterval(5)
        while !condition() && Date() < end {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(condition(), message)
    }

    static func main() throws {
        let resources = URL(fileURLWithPath: CommandLine.arguments[1])
        let suite = "MinuteWatchTests." + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let scenario = resources.appendingPathComponent("case")
        func create(_ name: String, host: Bool = false) throws -> Engine {
            defaults.removePersistentDomain(forName: suite)
            defaults.set(true, forKey: "resumeOnLaunch")
            try name.write(to: scenario, atomically: true, encoding: .utf8)
            let engine = Engine(resources: resources, defaults: defaults, backoff: [0.12,0.12,0.12])
            engine.start(hostRecovered: host)
            return engine
        }
        func attempts() -> Int { defaults.array(forKey: "paperRestarts")?.count ?? 0 }

        let engine = try create("crash-once")
        expect({ engine.phase == .recovering }, "failed to detect worker crash")
        expect({ engine.phase == .running && engine.message == "restored" }, "failed to restore worker")
        precondition(attempts() == 1)
        engine.toggle()
        expect({ engine.phase == .paused }, "manual pause did not stop")
        precondition(!defaults.bool(forKey: "resumeOnLaunch") && attempts() == 1)

        let cancelled = try create("crash-always")
        expect({ cancelled.phase == .recovering }, "missing countdown")
        cancelled.toggle()
        expect({ cancelled.phase == .paused }, "failed to cancel recovery")
        RunLoop.main.run(until: Date().addingTimeInterval(0.25))
        precondition(cancelled.phase == .paused && attempts() == 1)

        let critical = try create("bad-book")
        expect({ critical.phase == .error }, "invalid ledger must not restart")
        precondition(attempts() == 0 && critical.message == "invalid ledger")

        let repeated = try create("crash-always")
        expect({ repeated.phase == .error }, "restart loop did not stop")
        precondition(attempts() == 3 && repeated.message.contains("10분"))

        let host = try create("stable", host: true)
        expect({ host.phase == .running }, "host restore failed")
        var quit = false
        host.onQuit = { quit = true }
        precondition(!host.prepareToQuit())
        expect({ quit }, "app did not quit gracefully")
        precondition(defaults.bool(forKey: "resumeOnLaunch") && attempts() == 1)

        let quitEarly = try create("crash-always", host: true)
        precondition(quitEarly.prepareToQuit())
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
        precondition(attempts() == 1)
        print("PASS · Swift supervisor: worker crash, pause, cancelled restart, ledger error, bounded retries, host recovery, quit")
    }
}
