import Foundation
import Testing
@testable import HeadroomCore

// MARK: - Fixtures

struct NoSpeedEnvironment: SpeedEnvironment {
    func isSpeedToolAvailable() -> Bool { false }
    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? { nil }
}

/// One `accounts[]` object. `readingAt` is when its cached reading was taken; `nil` means no reading at all.
private func accountJSON(
    id: String,
    name: String,
    vendor: String = "anthropic",
    readingAt: TimeInterval?,
    now: TimeInterval,
    busy: Bool = false,
    refreshFailed: Bool? = nil,
    note: String = ""
) -> String {
    let age = readingAt.map { String(now - $0) } ?? "null"
    let readingAtJSON = readingAt.map { String($0) } ?? "null"
    let windows = readingAt == nil
        ? "[]"
        : #"[{"length_h":168,"used":40,"left_h":100,"resets_at":\#(now + 360_000),"rolled":false}]"#
    let state = readingAt == nil ? #""unknown","reason":"no_data","score":null"# : #""ok","reason":null,"score":1.7"#
    return #"{"id":"\#(id)","name":"\#(name)","subtitle":"","vendor":"\#(vendor)","kind":"claude","#
        + #""meter":"claude","seats":["\#(name)"],"seat_scores":[],"windows":\#(windows),"limits":{},"#
        + #""state":\#(state),"reserve_pct":null,"blocked":false,"busy":\#(busy),"rolled":false,"#
        + #""age_s":\#(age),"reading_at":\#(readingAtJSON),"source":"live","note":"\#(note)","command":"\#(name)""#
        + (refreshFailed.map { #","refresh_failed":\#($0)"# } ?? "") + "}"
}

private func envelopeJSON(now: TimeInterval, schema: String? = #""schema":1,"#, accounts: [String]) -> String {
    #"{\#(schema ?? "")"now":\#(now),"configured":true,"daily_pct":14,"floor_pct":5,"refresh_minutes":10,"best":null,"#
        + #""vendors":[],"seats":{"claude":{"score":"throttled"}},"accounts":[\#(accounts.joined(separator: ","))]}"#
}

/// A single-account reading, as `ScriptedClient` hands it to the model.
private func reading(
    at readingAt: TimeInterval?,
    now: TimeInterval,
    busy: Bool = false,
    refreshFailed: Bool? = nil,
    name: String = "claude",
    id: String = "claude:claude"
) -> QuotaFetch {
    let account = accountJSON(
        id: id, name: name, readingAt: readingAt, now: now, busy: busy, refreshFailed: refreshFailed
    )
    return QuotaFetch(result: HeadroomEnvelope.decode(from: Data(envelopeJSON(now: now, accounts: [account]).utf8)))
}

@MainActor
private func waitUntil(_ what: String, _ condition: @MainActor () -> Bool) async {
    for _ in 0..<2_000 where !condition() {
        try? await Task.sleep(for: .milliseconds(2))
    }
    #expect(condition(), "timed out waiting until \(what)")
}

/// Answers each `fetch` call from a fixed script, and can hold a call open to stage an overlap.
private final class ScriptedClient: QuotaClient, @unchecked Sendable {
    private let lock = NSLock()
    private let responses: [QuotaFetch]
    private var forcedFlags: [Bool] = []
    private var heldCalls: Set<Int>
    private var cancelledCalls = 0

    init(_ responses: [QuotaFetch], holding heldCalls: Set<Int> = []) {
        self.responses = responses
        self.heldCalls = heldCalls
    }

    var calls: [Bool] { lock.withLock { forcedFlags } }
    var cancellations: Int { lock.withLock { cancelledCalls } }

    func release(_ call: Int) {
        lock.withLock { _ = heldCalls.remove(call) }
    }

    func fetch(forceLive: Bool, thebeesPath: String) async -> QuotaFetch {
        let call = lock.withLock {
            forcedFlags.append(forceLive)
            return forcedFlags.count - 1
        }
        while lock.withLock({ heldCalls.contains(call) }) {
            if Task.isCancelled {
                lock.withLock { cancelledCalls += 1 }
                break
            }
            try? await Task.sleep(for: .milliseconds(2))
        }
        return responses[min(call, responses.count - 1)]
    }

    func configFileURL() async -> URL {
        URL(fileURLWithPath: "/nonexistent/config.yaml")
    }
}

/// A scratch home with a fake login shell and a fake `thebees` whose behavior a `mode` file selects.
private final class FakeCLI {
    let root: URL
    let home: URL
    var thebeesPath: String { root.appendingPathComponent("thebees").path }
    var configPath: String { root.appendingPathComponent("config.yaml").path }

    init() throws {
        let fm = FileManager.default
        root = fm.temporaryDirectory.appendingPathComponent("headroom-tests-\(UUID().uuidString)")
        home = root.appendingPathComponent("home")
        try fm.createDirectory(at: home.appendingPathComponent(".local/bin"), withIntermediateDirectories: true)

        try script(home.appendingPathComponent(".local/bin/headroom-test-helper"), "echo helper-ran")
        try script(root.appendingPathComponent("login-shell"), #"""
        dir="$(dirname "$0")"
        echo call >> "$dir/shell-calls"
        if [ -e "$dir/shell-hang-once" ]; then rm "$dir/shell-hang-once"; exec sleep 30; fi
        echo "motd noise a profile printed"
        printf '\0__HEADROOM_ENV_BEGIN__\0PATH=/usr/bin:/bin\0THEBEES_CONFIG=%s\0__HEADROOM_ENV_END__\0' "$dir/config.yaml"
        """#)
        try script(root.appendingPathComponent("thebees"), #"""
        dir="$(dirname "$0")"
        echo "$*" >> "$dir/args"
        case "$(cat "$dir/mode")" in
          good) cat "$dir/good.json" ;;
          env) note="$(headroom-test-helper)|$THEBEES_CONFIG"; sed "s#__NOTE__#$note#" "$dir/good.json" ;;
          env-probe) note="${HEADROOM_INHERITED-unset}|$HEADROOM_MARKED|$(pwd -P)|$PATH"
                     sed "s#__NOTE__#$note#" "$dir/good.json" ;;
          hang) echo $$ > "$dir/pid"; exec sleep 30 ;;
          config-error) echo "thebees: config.yaml: mapping values are not allowed here" >&2; exit 1 ;;
          usage-error) printf 'usage: thebees headroom [-h]\nerror: argument --pick: expected one argument\n' >&2; exit 2 ;;
          other-flag) printf 'usage: thebees [-h]\nthebees: error: unrecognized arguments: --bogus\n' >&2; exit 2 ;;
          old-cloud-only) printf 'usage: thebees [-h]\nthebees: error: unrecognized arguments: --cloud-only --json\n' >&2; exit 2 ;;
          old-refresh) printf 'usage: thebees [-h]\nthebees: error: unrecognized arguments: --refresh\n' >&2; exit 2 ;;
          longer-cloud-only) printf 'usage: thebees [-h]\nthebees: error: unrecognized arguments: --cloud-only-extra\n' >&2; exit 2 ;;
          longer-refresh) printf 'usage: thebees [-h]\nthebees: error: unrecognized arguments: --refresh-mode\n' >&2; exit 2 ;;
          not-json) echo "hello from a broken wrapper" ;;
          no-schema) cat "$dir/no-schema.json" ;;
          schema-99) cat "$dir/schema-99.json" ;;
        esac
        """#)

        let account = accountJSON(id: "claude:claude", name: "claude", readingAt: 940, now: 1000, note: "__NOTE__")
        try write("good.json", envelopeJSON(now: 1000, accounts: [account]))
        try write("no-schema.json", envelopeJSON(now: 1000, schema: nil, accounts: [account]))
        try write("schema-99.json", envelopeJSON(now: 1000, schema: #""schema":99,"#, accounts: [account]))
        setMode("good")
    }

    deinit {
        try? FileManager.default.removeItem(at: root)
    }

    private func script(_ url: URL, _ body: String) throws {
        try Data("#!/bin/bash\n\(body)\n".utf8).write(to: url)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
    }

    private func write(_ name: String, _ text: String) throws {
        try Data("\(text)\n".utf8).write(to: root.appendingPathComponent(name))
    }

    func setMode(_ mode: String) {
        try? Data(mode.utf8).write(to: root.appendingPathComponent("mode"))
    }

    func hangLoginShellOnce() {
        try? Data().write(to: root.appendingPathComponent("shell-hang-once"))
    }

    /// A client whose login shell is the real bash, so the app's own capture script runs against
    /// this scratch home's `.profile`.
    func realShellClient(profile: String, inherited: [String: String] = [:]) throws -> ThebeesClient {
        try Data(profile.utf8).write(to: home.appendingPathComponent(".profile"))
        return ThebeesClient(
            homeURL: home,
            baseEnvironment: ["PATH": "/usr/bin:/bin", "HOME": home.path].merging(inherited) { _, new in new },
            shellPath: "/bin/bash",
            environmentTimeout: 10,
            commandTimeout: 10
        )
    }

    /// The `env-probe` mode's note: what the child saw as `HEADROOM_INHERITED`, `HEADROOM_MARKED`, cwd, `PATH`.
    func probe(_ client: ThebeesClient) async throws -> (fetch: QuotaFetch, seen: [String]) {
        setMode("env-probe")
        let fetch = await client.fetch(forceLive: false, thebeesPath: thebeesPath)
        let note = try #require(try fetch.result.get().accounts.first?.note)
        return (fetch, note.split(separator: "|", omittingEmptySubsequences: false).map(String.init))
    }

    func lines(_ name: String) -> [String] {
        let text = (try? String(contentsOf: root.appendingPathComponent(name), encoding: .utf8)) ?? ""
        return text.split(separator: "\n").map(String.init)
    }

    /// A client as a GUI app would build it: launchd's bare `PATH`, the fake login shell, a scratch home.
    func client(commandTimeout: TimeInterval = 10, environmentTimeout: TimeInterval = 5) -> ThebeesClient {
        ThebeesClient(
            homeURL: home,
            baseEnvironment: ["PATH": "/usr/bin:/bin", "HOME": home.path],
            shellPath: root.appendingPathComponent("login-shell").path,
            environmentTimeout: environmentTimeout,
            commandTimeout: commandTimeout
        )
    }

    @MainActor
    func model(commandTimeout: TimeInterval = 10, environmentTimeout: TimeInterval = 5) -> HeadroomModel {
        HeadroomModel(
            client: client(commandTimeout: commandTimeout, environmentTimeout: environmentTimeout),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual, thebeesPath: thebeesPath))
        )
    }
}

// MARK: - ThebeesClient (failure matrix rows 1, 2, 3, 5, 6)

@Suite("ThebeesClient")
struct ThebeesClientTests {
    @Test("Row 1: a missing binary is .notFound, by explicit path and by PATH lookup")
    func missingBinary() async throws {
        let cli = try FakeCLI()
        let explicit = await cli.client().fetch(forceLive: false, thebeesPath: cli.root.path + "/no-such-thebees")
        #expect(explicit.result == .failure(.notFound))

        let directory = await cli.client().fetch(forceLive: false, thebeesPath: cli.root.path)
        #expect(directory.result == .failure(.notFound))

        let hermetic = ThebeesClient(
            homeURL: cli.home,
            baseEnvironment: ["PATH": "/usr/bin:/bin"],
            shellPath: cli.root.appendingPathComponent("login-shell").path,
            developerDirectories: [cli.home.appendingPathComponent(".local/bin").path, "/usr/bin", "/bin"]
        )
        let lookup = await hermetic.fetch(forceLive: false, thebeesPath: "")
        #expect(lookup.result == .failure(.notFound))
        #expect(ThebeesClientError.notFound.title == "thebees not found")
    }

    @Test("Row 2: an explicit thebeesPath still gets the login-shell env and the augmented PATH")
    func explicitPathGetsResolvedEnvironment() async throws {
        let cli = try FakeCLI()
        cli.setMode("env")
        let client = cli.client()

        let plain = await client.fetch(forceLive: false, thebeesPath: cli.thebeesPath)
        let envelope = try plain.result.get()
        #expect(envelope.accounts.first?.note == "helper-ran|\(cli.configPath)")
        #expect(plain.usedFallbackEnvironment == false)

        _ = await client.fetch(forceLive: true, thebeesPath: cli.thebeesPath)
        #expect(cli.lines("args") == ["headroom --cloud-only --json", "headroom --cloud-only --refresh --json"])
        #expect(await client.configFileURL().path == cli.configPath)
    }

    @Test("Row 2: the binary is found on the augmented PATH when no path is set")
    func pathLookupUsesDeveloperDirectories() async throws {
        let cli = try FakeCLI()
        let onPath = cli.home.appendingPathComponent(".local/bin/thebees")
        try FileManager.default.copyItem(at: URL(fileURLWithPath: cli.thebeesPath), to: onPath)
        for file in ["mode", "good.json"] {
            try FileManager.default.copyItem(
                at: cli.root.appendingPathComponent(file),
                to: onPath.deletingLastPathComponent().appendingPathComponent(file)
            )
        }
        let fetch = await cli.client().fetch(forceLive: false, thebeesPath: "")
        #expect(try fetch.result.get().accounts.map(\.id) == ["claude:claude"])
    }

    @Test("Row 2: a failed login-shell capture falls back, is not cached, and recovers on the next refresh")
    @MainActor
    func failedEnvironmentCaptureRetries() async throws {
        let cli = try FakeCLI()
        cli.setMode("env")
        cli.hangLoginShellOnce()
        let model = cli.model(environmentTimeout: 2)

        await model.refresh(forceLive: false).value
        #expect(model.usedFallbackEnvironment == true)
        #expect(model.lastError == nil)
        #expect(model.snapshot.accounts.first?.note == "helper-ran|")

        await model.refresh(forceLive: false).value
        #expect(model.usedFallbackEnvironment == false)
        #expect(model.snapshot.accounts.first?.note == "helper-ran|\(cli.configPath)")

        await model.refresh(forceLive: false).value
        #expect(cli.lines("shell-calls").count == 2, "a successful capture is cached for the process lifetime")
    }

    @Test("Row 3: a CLI slower than the timeout is killed and the last good snapshot stays, marked stale")
    @MainActor
    func timeoutKeepsLastGoodSnapshot() async throws {
        let cli = try FakeCLI()
        let model = cli.model(commandTimeout: 2)
        await model.refresh(forceLive: false).value
        #expect(model.snapshot.accounts.map(\.id) == ["claude:claude"])
        #expect(model.isStale == false)

        cli.setMode("hang")
        await model.refresh(forceLive: true).value
        #expect(model.lastError == .timedOut)
        #expect(model.snapshot.accounts.map(\.id) == ["claude:claude"])
        #expect(model.isStale == true)
        #expect(model.staleReason == HeadroomModel.lastGoodReason)
        #expect(
            model.bannerText == "\(ThebeesClientError.timedOut.message) · \(HeadroomModel.lastGoodReason)",
            "the error must not hide that the numbers on screen are old"
        )

        let pid = try #require(cli.lines("pid").first.flatMap { Int32($0) })
        await waitUntil("the timed-out child is gone") { kill(pid, 0) == -1 && errno == ESRCH }
    }

    @Test(
        "Row 5: config errors and non-JSON output are their own errors and keep the last good snapshot",
        arguments: [
            ("config-error", ThebeesClientError.cliFailed("thebees: config.yaml: mapping values are not allowed here")),
            ("usage-error", ThebeesClientError.cliFailed("usage: thebees headroom [-h]")),
            ("other-flag", ThebeesClientError.cliFailed("usage: thebees [-h]")),
            ("longer-cloud-only", ThebeesClientError.cliFailed("usage: thebees [-h]")),
            ("longer-refresh", ThebeesClientError.cliFailed("usage: thebees [-h]")),
            ("not-json", ThebeesClientError.invalidOutput("output is not a JSON object")),
        ]
    )
    @MainActor
    func cliFailures(mode: String, expected: ThebeesClientError) async throws {
        let cli = try FakeCLI()
        let model = cli.model()
        await model.refresh(forceLive: false).value
        #expect(model.lastError == nil)

        cli.setMode(mode)
        await model.refresh(forceLive: false).value
        #expect(model.lastError == expected)
        #expect(model.lastError != .needsThebeesUpdate)
        #expect(model.snapshot.accounts.map(\.id) == ["claude:claude"])
        #expect(model.isStale == true)
        #expect(model.bannerText == "\(expected.message) · \(HeadroomModel.lastGoodReason)")

        cli.setMode("good")
        await model.refresh(forceLive: false).value
        #expect(model.lastError == nil)
        #expect(model.isStale == false)
    }

    @Test(
        "Row 6: CLI and app skew maps to an update prompt, never a partial decode",
        arguments: [
            ("old-cloud-only", ThebeesClientError.needsThebeesUpdate),
            ("old-refresh", ThebeesClientError.needsThebeesUpdate),
            ("no-schema", ThebeesClientError.needsThebeesUpdate),
            ("schema-99", ThebeesClientError.needsAppUpdate),
        ]
    )
    @MainActor
    func versionSkew(mode: String, expected: ThebeesClientError) async throws {
        let cli = try FakeCLI()
        cli.setMode(mode)
        let model = cli.model()
        await model.refresh(forceLive: false).value
        #expect(model.lastError == expected)
        #expect(model.snapshot.accounts.isEmpty, "a refused schema must not reach the screen")
        #expect(ThebeesClientError.needsThebeesUpdate.title == "Update thebees")
        #expect(ThebeesClientError.needsAppUpdate.title == "Update Headroom")
    }

    @Test("Login-shell output is read between the NUL-framed sentinels only")
    func environmentFraming() {
        let framed = "noise\n\0__HEADROOM_ENV_BEGIN__\0PATH=/a:/b\0MULTI=line one\nline two\0EMPTY=\0__HEADROOM_ENV_END__\0tail"
        #expect(ThebeesClient.parseEnvironment(framed) == ["PATH": "/a:/b", "MULTI": "line one\nline two", "EMPTY": ""])
        #expect(ThebeesClient.parseEnvironment("PATH=/a\0") == nil)
        #expect(ThebeesClient.parseEnvironment("\0__HEADROOM_ENV_BEGIN__\0PATH=/a\0") == nil)
        #expect(ThebeesClient.parseEnvironment("\0__HEADROOM_ENV_BEGIN__\0HOME=/x\0__HEADROOM_ENV_END__\0") == nil)

        let markerInValues = "\0__HEADROOM_ENV_BEGIN__\0A=x__HEADROOM_ENV_END__\0B=__HEADROOM_ENV_BEGIN__\0PATH=/a\0__HEADROOM_ENV_END__\0"
        #expect(
            ThebeesClient.parseEnvironment(markerInValues)
                == ["A": "x__HEADROOM_ENV_END__", "B": "__HEADROOM_ENV_BEGIN__", "PATH": "/a"],
            "a marker inside a value is not a record, so it cannot cut the frame short"
        )
        #expect(
            ThebeesClient.parseEnvironment("\0__HEADROOM_ENV_BEGIN__\0PATH=/a\0__HEADROOM_ENV_END__") == nil,
            "the end sentinel must itself be NUL-terminated so truncation mid-marker cannot match"
        )
    }

    @Test("Row 2: a truncated login-shell capture is refused and not cached")
    func truncatedLoginShellCaptureIsRefused() async throws {
        let cli = try FakeCLI()
        let noisyShell = cli.root.appendingPathComponent("noisy-login-shell")
        let body = #"""
        #!/bin/bash
        dir="$(dirname "$0")"
        echo call >> "$dir/noisy-calls"
        printf '\0__HEADROOM_ENV_BEGIN__\0PATH=/usr/bin:/bin\0THEBEES_CONFIG=%s\0__HEADROOM_ENV_END__\0' "$dir/config.yaml"
        dd if=/dev/zero bs=65536 count=66 2>/dev/null | tr '\0' 'A'
        """#
        try Data("\(body)\n".utf8).write(to: noisyShell)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: noisyShell.path)

        let client = ThebeesClient(
            homeURL: cli.home,
            baseEnvironment: ["PATH": "/usr/bin:/bin", "HOME": cli.home.path],
            shellPath: noisyShell.path,
            environmentTimeout: 10,
            commandTimeout: 10
        )
        let first = await client.fetch(forceLive: false, thebeesPath: cli.thebeesPath)
        let second = await client.fetch(forceLive: false, thebeesPath: cli.thebeesPath)
        #expect(first.usedFallbackEnvironment == true)
        #expect(second.usedFallbackEnvironment == true)
        #expect(cli.lines("noisy-calls").count == 2, "a truncated capture must not be cached")
    }

    private static let probeProfile = #"""
    echo call >> "$HOME/shell-calls"
    echo "motd noise a profile printed"
    unset HEADROOM_INHERITED
    export HEADROOM_MARKED="x__HEADROOM_ENV_END__"
    export PATH="relative-bin:./bin:$PATH"
    [ -e "$HOME/exit-nonzero" ] && trap 'exit 7' EXIT
    """#

    @Test("Row 2: the real capture script keeps a login-shell unset, a marker inside a value, and an absolute-only PATH")
    func realLoginShellCapture() async throws {
        let cli = try FakeCLI()
        let client = try cli.realShellClient(profile: Self.probeProfile, inherited: ["HEADROOM_INHERITED": "leaked"])
        let (fetch, seen) = try await cli.probe(client)

        #expect(fetch.usedFallbackEnvironment == false)
        #expect(seen[0] == "unset", "a variable the login profile unset must not come back from the app's own environment")
        #expect(seen[1] == "x__HEADROOM_ENV_END__")
        #expect(seen[2] == cli.home.path.withCString { String(cString: realpath($0, nil)) }, "the CLI runs in the home directory")
        let path = seen[3].split(separator: ":").map(String.init)
        #expect(path.contains("/usr/bin"))
        #expect(path.allSatisfy { $0.hasPrefix("/") }, "relative PATH entries reached the child: \(path)")
    }

    @Test("Row 2: a login shell that prints the whole frame but exits non-zero is refused and retried")
    func failedLoginShellIsNotCached() async throws {
        let cli = try FakeCLI()
        let client = try cli.realShellClient(profile: Self.probeProfile)
        let exitFlag = cli.home.appendingPathComponent("exit-nonzero")
        try Data().write(to: exitFlag)

        #expect(try await cli.probe(client).fetch.usedFallbackEnvironment == true)
        #expect(try await cli.probe(client).fetch.usedFallbackEnvironment == true)
        #expect(cli.home.appendingPathComponent("shell-calls").lineCount == 2, "a refused capture is not cached")

        try FileManager.default.removeItem(at: exitFlag)
        let recovered = try await cli.probe(client)
        #expect(recovered.fetch.usedFallbackEnvironment == false)
        #expect(recovered.seen[1] == "x__HEADROOM_ENV_END__")
    }

    @Test("Relative PATH entries are dropped from the fallback environment too")
    func fallbackPathIsAbsoluteOnly() async throws {
        let cli = try FakeCLI()
        let client = ThebeesClient(
            homeURL: cli.home,
            baseEnvironment: ["PATH": ".:./bin:/usr/bin:/bin", "HOME": cli.home.path],
            shellPath: "/nonexistent/login-shell",
            developerDirectories: []
        )
        let (fetch, seen) = try await cli.probe(client)
        #expect(fetch.usedFallbackEnvironment == true)
        #expect(seen[3] == "/usr/bin:/bin")
    }

    @Test(
        "Settings resolves the config file exactly as thebees does",
        arguments: [
            ConfigCase(present: [], variable: nil, expected: ".config/thebees/config.yaml"),
            ConfigCase(present: [".config/swarm/config.yaml"], variable: nil, expected: ".config/swarm/config.yaml"),
            ConfigCase(present: [".config/messagebus/swarm.yaml"], variable: nil, expected: ".config/messagebus/swarm.yaml"),
            ConfigCase(
                present: [".config/swarm/config.yaml", ".config/messagebus/swarm.yaml"],
                variable: nil,
                expected: ".config/swarm/config.yaml"
            ),
            ConfigCase(
                present: [".config/thebees/config.yaml", ".config/swarm/config.yaml"],
                variable: nil,
                expected: ".config/thebees/config.yaml"
            ),
            ConfigCase(present: [".config/swarm/config.yaml"], variable: "conf/own.yaml", expected: "conf/own.yaml"),
            ConfigCase(present: [], variable: "~/own.yaml", expected: "~/own.yaml"),
            ConfigCase(present: [".config/thebees/config.yaml"], variable: "", expected: ".config/thebees/config.yaml"),
        ]
    )
    func configFileResolution(_ configCase: ConfigCase) async throws {
        let cli = try FakeCLI()
        for relative in configCase.present {
            let file = cli.home.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data("seats: {}\n".utf8).write(to: file)
        }
        var environment = ["PATH": "/usr/bin:/bin", "HOME": cli.home.path]
        environment["THEBEES_CONFIG"] = configCase.variable
        let client = ThebeesClient(homeURL: cli.home, baseEnvironment: environment, shellPath: "/nonexistent/login-shell")
        #expect(await client.configFileURL().path == cli.home.appendingPathComponent(configCase.expected).path)

        environment["THEBEES_CONFIG"] = "/etc/absolute.yaml"
        let absolute = ThebeesClient(homeURL: cli.home, baseEnvironment: environment, shellPath: "/nonexistent/login-shell")
        #expect(await absolute.configFileURL().path == "/etc/absolute.yaml")
    }

    @Test("Relative PATH entries and relative thebeesPath are rejected against CWD hijacking")
    func rejectsRelativeBinaryPaths() async throws {
        let cli = try FakeCLI()
        let cwdDir = cli.root.appendingPathComponent("cwd")
        try FileManager.default.createDirectory(at: cwdDir, withIntermediateDirectories: true)
        let localBin = cwdDir.appendingPathComponent("thebees")
        try "#!/bin/sh\necho hijacked\n".write(to: localBin, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: localBin.path)

        let prevCWD = FileManager.default.currentDirectoryPath
        #expect(FileManager.default.changeCurrentDirectoryPath(cwdDir.path))
        defer { _ = FileManager.default.changeCurrentDirectoryPath(prevCWD) }

        let client = ThebeesClient(
            homeURL: cli.home,
            baseEnvironment: ["PATH": ".:./bin", "HOME": cli.home.path],
            shellPath: "/nonexistent/login-shell",
            developerDirectories: []
        )
        #expect(await client.fetch(forceLive: false, thebeesPath: "").result == .failure(.notFound))
        #expect(await client.fetch(forceLive: false, thebeesPath: "./thebees").result == .failure(.notFound))
        #expect(await client.fetch(forceLive: false, thebeesPath: "thebees").result == .failure(.notFound))

        let relative = await ProcessRunner.run(
            executable: "thebees", arguments: [], environment: [:], timeout: 5, workingDirectory: cwdDir
        )
        #expect(relative.stdout == "", "a relative executable must never be resolved against any directory")
        #expect(relative.ending == .launchFailed("No such file or directory"))
    }

    @Test("ProcessRunner uses unlinked fds, runs in the given directory, and reports a capped stdout as truncated")
    func processRunnerHardening() async throws {
        // Unlinked fds: while child runs, no headroom-run-* directory exists in temporaryDirectory.
        let privateTmp = FileManager.default.temporaryDirectory.appendingPathComponent("headroom-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: privateTmp, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: privateTmp) }
        let probe = await ProcessRunner.run(
            executable: "/bin/sh",
            arguments: ["-c", "ls -1A \"\(privateTmp.path)\" | wc -l; pwd -P"],
            environment: ["PATH": "/usr/bin:/bin"],
            timeout: 5,
            workingDirectory: privateTmp,
            temporaryDirectory: privateTmp
        )
        #expect(probe.ending == .exited(0))
        #expect(
            probe.stdout.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
                == ["0", privateTmp.path.withCString { String(cString: realpath($0, nil)) }]
        )

        func printing(_ bytes: Int) async -> ProcessResult {
            await ProcessRunner.run(
                executable: "/bin/sh",
                arguments: ["-c", "dd if=/dev/zero bs=\(bytes) count=1 2>/dev/null | tr '\\0' 'A'"],
                environment: ["PATH": "/usr/bin:/bin"],
                timeout: 5,
                maxOutputBytes: 64
            )
        }
        let capped = await printing(4096)
        #expect(capped.ending == .exited(0))
        #expect(capped.stdout.count == 64)
        #expect(capped.stdoutTruncated == true)
        let oneOver = await printing(65)
        #expect(oneOver.stdout.count == 64)
        #expect(oneOver.stdoutTruncated == true)
        let exactFit = await printing(64)
        #expect(exactFit.stdout.count == 64)
        #expect(exactFit.stdoutTruncated == false)

        // A noisy 16 MiB producer never touches disk and returns bounded output + truncated=true.
        let noisy = await ProcessRunner.run(
            executable: "/bin/sh",
            arguments: ["-c", "dd if=/dev/zero bs=65536 count=256 2>/dev/null | tr '\\0' 'A'"],
            environment: ["PATH": "/usr/bin:/bin"],
            timeout: 10,
            maxOutputBytes: 64,
            temporaryDirectory: privateTmp
        )
        #expect(noisy.ending == .exited(0))
        #expect(noisy.stdout.count == 64)
        #expect(noisy.stdoutTruncated == true)
        #expect((try FileManager.default.contentsOfDirectory(atPath: privateTmp.path)).isEmpty)

        // A grandchild inheriting stdout after the leader exits 0 does not stall completion.
        let grandchildPidFile = privateTmp.appendingPathComponent("gc.pid")
        let started = ContinuousClock.now
        let leaked = await ProcessRunner.run(
            executable: "/bin/sh",
            arguments: ["-c", #"echo ok; sleep 30 & echo $! > "$1"; exit 0"#, "sh", grandchildPidFile.path],
            environment: ["PATH": "/usr/bin:/bin"],
            timeout: 10
        )
        if let pid = Int32(((try? String(contentsOf: grandchildPidFile, encoding: .utf8)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)) {
            kill(pid, SIGKILL)
        }
        #expect(leaked.ending == .exited(0))
        #expect(leaked.stdout == "ok\n")
        #expect(ContinuousClock.now - started < .seconds(2))

        // A chatty grandchild that keeps writing continuously after the leader exits 0 hits the hard post-exit bound.
        let chattyPidFile = privateTmp.appendingPathComponent("chatty.pid")
        let chattyStart = ContinuousClock.now
        let chattyScript = #"""
        /usr/bin/python3 -c 'import os, sys, time
        with open(sys.argv[1], "w") as f: f.write(str(os.getpid()))
        for _ in range(500):
            sys.stdout.write("x"); sys.stdout.flush(); time.sleep(0.005)' "$1" &
        exit 0
        """#
        let chatty = await ProcessRunner.run(
            executable: "/bin/sh",
            arguments: ["-c", chattyScript, "sh", chattyPidFile.path],
            environment: ["PATH": "/usr/bin:/bin"],
            timeout: 0.25,
            maxOutputBytes: 64
        )
        if let pid = Int32(((try? String(contentsOf: chattyPidFile, encoding: .utf8)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)) {
            kill(pid, SIGKILL)
        }
        #expect(chatty.ending == .exited(0))
        #expect(ContinuousClock.now - chattyStart < .seconds(1), "active grandchild writes must not extend completion indefinitely")
    }

    @Test(
        "Rows 3 and 7: a timeout or a cancel kills the whole process group, TERM-ignoring grandchild included",
        arguments: [ProcessResult.Ending.timedOut, .cancelled]
    )
    func stopKillsTheProcessGroup(_ expected: ProcessResult.Ending) async throws {
        let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("headroom-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: scratch) }
        let pidFile = scratch.appendingPathComponent("sleep.pid")

        let started = ContinuousClock.now
        let run = Task {
            await ProcessRunner.run(
                executable: "/bin/sh",
                arguments: ["-c", #"trap '' TERM; sleep 30 & echo $! > "$1"; wait"#, "sh", pidFile.path],
                environment: ["PATH": "/usr/bin:/bin"],
                timeout: expected == .timedOut ? 1 : 30
            )
        }
        await waitUntil("the grandchild has started") { pidFile.lineCount == 1 }
        let sleepPid = try #require(Int32(try String(contentsOf: pidFile, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)))
        #expect(kill(sleepPid, 0) == 0)
        if expected == .cancelled { run.cancel() }

        let result = await run.value
        #expect(result.ending == expected)
        #expect(ContinuousClock.now - started < .seconds(10))
        await waitUntil("the grandchild sleep is gone") { kill(sleepPid, 0) == -1 && errno == ESRCH }
    }

    @Test("Row 3: timeout sends SIGTERM to the whole process group before escalating to SIGKILL")
    func sigtermReachesWholeProcessGroupBeforeSigkill() async throws {
        let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("headroom-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: scratch) }
        let marker = scratch.appendingPathComponent("term-received")

        let started = ContinuousClock.now
        let script = #"sh -c 'trap "echo term > \"$1\"; exit 0" TERM; sleep 30 & wait' sh "$1" & wait"#
        let result = await ProcessRunner.run(
            executable: "/bin/sh",
            arguments: ["-c", script, "sh", marker.path],
            environment: ["PATH": "/usr/bin:/bin"],
            timeout: 1
        )
        #expect(result.ending == .timedOut)
        #expect(ContinuousClock.now - started < .seconds(2.5), "clean SIGTERM exit must not wait for SIGKILL")
        let content = try String(contentsOf: marker, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)
        #expect(content == "term")
    }

    @Test("interpret checks exit status 2 strictly and decodes the last non-empty stdout line")
    func interpretStatusAndLastLine() throws {
        let wrongCode = ProcessResult(
            ending: .exited(1),
            stdout: "",
            stderr: "thebees: error: unrecognized arguments: --cloud-only\n"
        )
        #expect(
            ThebeesClient.interpret(wrongCode)
                == .failure(.cliFailed("thebees: error: unrecognized arguments: --cloud-only"))
        )

        let noisy = ProcessResult(
            ending: .exited(0),
            stdout: "warning: shell profile noise\n\(envelopeJSON(now: 1000, accounts: [accountJSON(id: "claude:c", name: "c", readingAt: 990, now: 1000)]))\n",
            stderr: ""
        )
        let decoded = try ThebeesClient.interpret(noisy).get()
        #expect(decoded.accounts.map(\.id) == ["claude:c"])

        let truncated = ProcessResult(ending: .exited(0), stdout: noisy.stdout, stderr: "", stdoutTruncated: true)
        #expect(
            ThebeesClient.interpret(truncated) == .failure(.invalidOutput("thebees output exceeded limit")),
            "a complete line inside a cut-off stdout is not the CLI's final answer"
        )
    }
}

struct ConfigCase: Sendable, CustomTestStringConvertible {
    /// Config files to create, relative to the scratch home.
    let present: [String]
    /// `$THEBEES_CONFIG`, or `nil` to leave it unset.
    let variable: String?
    /// The file Settings must open, relative to the scratch home.
    let expected: String

    var testDescription: String {
        "present \(present), THEBEES_CONFIG \(variable.map { "'\($0)'" } ?? "unset") -> \(expected)"
    }
}

private extension URL {
    var lineCount: Int {
        ((try? String(contentsOf: self, encoding: .utf8)) ?? "").split(separator: "\n").count
    }
}

// MARK: - HeadroomModel coalescing and the busy freshness proof (row 7)

@Suite("HeadroomModel refresh")
@MainActor
struct HeadroomModelRefreshTests {
    private static let recheckDelays: [Duration] = [.milliseconds(20), .milliseconds(60)]

    /// Checkpoints far enough out that a test can run several refreshes before the first one.
    private static let distantDelays: [Duration] = [.seconds(30), .seconds(60)]

    private func model(_ client: ScriptedClient, delays: [Duration] = recheckDelays) -> HeadroomModel {
        HeadroomModel(
            client: client,
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual)),
            busyRecheckDelays: delays
        )
    }

    @Test("Row 7: a plain refresh joins a running ⌘R instead of cancelling it")
    func plainJoinsForced() async {
        let client = ScriptedClient([reading(at: 940, now: 1000)], holding: [0])
        let model = model(client)

        let forced = model.refresh(forceLive: true)
        await waitUntil("the forced call is in flight") { client.calls.count == 1 }
        #expect(model.isForcedRefreshing == true)
        let plain = model.refresh(forceLive: false)
        #expect(plain == forced)

        client.release(0)
        await forced.value
        #expect(client.calls == [true])
        #expect(client.cancellations == 0)
        #expect(model.snapshot.accounts.count == 1)
        #expect(model.isRefreshing == false)
    }

    @Test("Row 7: ⌘R cancels a running plain refresh and its late answer is dropped")
    func forcedReplacesPlain() async {
        let client = ScriptedClient(
            [reading(at: 400, now: 1000, name: "from-plain"), reading(at: 940, now: 1000, name: "from-forced")],
            holding: [0]
        )
        let model = model(client)

        let plain = model.refresh(forceLive: false)
        await waitUntil("the plain call is in flight") { client.calls.count == 1 }
        #expect(model.isRefreshing == true)
        #expect(model.isForcedRefreshing == false, "the Refresh button and ⌘R stay enabled during an ordinary poll")
        let forced = model.refresh(forceLive: true)
        #expect(forced != plain)
        #expect(model.isForcedRefreshing == true)

        await forced.value
        await plain.value
        #expect(client.calls == [false, true])
        #expect(client.cancellations == 1)
        #expect(model.snapshot.accounts.first?.name == "from-forced")
        #expect(model.isRefreshing == false)
        #expect(model.isForcedRefreshing == false)
    }

    @Test("Row 7: a second ⌘R joins the forced refresh already running")
    func forcedJoinsForced() async {
        let client = ScriptedClient([reading(at: 940, now: 1000)], holding: [0])
        let model = model(client)

        let first = model.refresh(forceLive: true)
        await waitUntil("the forced call is in flight") { client.calls.count == 1 }
        #expect(model.refresh(forceLive: true) == first)

        client.release(0)
        await first.value
        #expect(client.calls == [true])
    }

    @Test("Row 7a: busy clears only once the reading moves past the busy response's own reading")
    func busyClearsAfterCacheAdvances() async {
        let client = ScriptedClient(
            [
                reading(at: 400, now: 1000),
                reading(at: 940, now: 1000, busy: true),
                reading(at: 940, now: 1003),
                reading(at: 1005, now: 1013),
            ],
            holding: [3]
        )
        let model = model(client)
        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)

        await model.refresh(forceLive: true).value
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)
        let recheck = model.busyRecheckTask

        await waitUntil("the second re-read has started") { client.calls.count == 4 }
        #expect(model.snapshot.collectedAt == 1003, "the first re-read was applied")
        #expect(model.snapshot.accounts.first?.busy == false)
        #expect(model.staleReason == HeadroomModel.busyInProgressReason, "940 is past the pre-⌘R 400 but not past the busy 940")

        client.release(3)
        await recheck?.value
        #expect(client.calls == [false, true, false, false])
        #expect(model.isStale == false)
        #expect(model.busyRecheckTask == nil)
    }

    @Test("Row 7b: busy with no cache yet clears only when a reading appears")
    func busyClearsWhenMissingCacheAppears() async {
        let client = ScriptedClient(
            [
                reading(at: nil, now: 1000),
                reading(at: nil, now: 1000, busy: true),
                reading(at: nil, now: 1003),
                reading(at: 1005, now: 1013),
            ],
            holding: [3]
        )
        let model = model(client)
        await model.refresh(forceLive: false).value
        await model.refresh(forceLive: true).value
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)
        let recheck = model.busyRecheckTask

        await waitUntil("the second re-read has started") { client.calls.count == 4 }
        #expect(model.snapshot.collectedAt == 1003)
        #expect(model.staleReason == HeadroomModel.busyInProgressReason, "nil to nil is not an advance")

        client.release(3)
        await recheck?.value
        #expect(model.isStale == false)
    }

    @Test("Row 7c: a cache that never advances stays marked stale after the last re-read")
    func busyGivesUpStale() async {
        let client = ScriptedClient([
            reading(at: 400, now: 1000),
            reading(at: 940, now: 1000, busy: true),
            reading(at: 940, now: 1003),
            reading(at: 940, now: 1013),
        ])
        let model = model(client)
        await model.refresh(forceLive: false).value
        await model.refresh(forceLive: true).value
        await model.busyRecheckTask?.value

        #expect(client.calls == [false, true, false, false])
        #expect(model.isStale == true)
        #expect(model.staleReason == HeadroomModel.busyGaveUpReason)

        await model.refresh(forceLive: false).value
        #expect(model.isStale == true, "a later plain read that has not advanced still does not clear it")
    }

    @Test("Row 7: a plain reply that omits the busy account is not proof of a newer reading")
    func omittedAccountDoesNotClearBusy() async {
        let client = ScriptedClient(
            [
                reading(at: 940, now: 1000, busy: true),
                reading(at: 1002, now: 1003, name: "other", id: "claude:other"),
                reading(at: 940, now: 1013),
                reading(at: 1014, now: 1015),
            ],
            holding: [2]
        )
        let model = model(client)
        await model.refresh(forceLive: true).value
        let recheck = model.busyRecheckTask

        await waitUntil("the second re-read has started") { client.calls.count == 3 }
        #expect(model.snapshot.accounts.map(\.id) == ["claude:other"], "the first re-read left the busy account out")
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)

        client.release(2)
        await recheck?.value
        #expect(model.snapshot.accounts.map(\.id) == ["claude:claude"])
        #expect(model.staleReason == HeadroomModel.busyGaveUpReason, "it came back with the same 940 reading")

        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)
        #expect(client.calls == [true, false, false, false])
    }

    @Test("Row 7: a busy account that left the config stops marking the panel stale once the checkpoints are spent")
    func removedAccountDoesNotPinStale() async {
        let client = ScriptedClient([
            reading(at: 940, now: 1000, busy: true),
            reading(at: 1002, now: 1003, name: "other", id: "claude:other"),
        ])
        let model = model(client)
        await model.refresh(forceLive: true).value
        await model.busyRecheckTask?.value

        #expect(client.calls == [true, false, false])
        #expect(model.isStale == false)
        await model.refresh(forceLive: true).value
        #expect(model.busyRecheckTask == nil, "nothing on screen is busy, so a later ⌘R schedules no re-reads")
    }

    @Test("Row 7: a second ⌘R that returns the same reading, no longer busy, does not clear busy")
    func secondForcedWithSameReadingStaysStale() async {
        let client = ScriptedClient([
            reading(at: 940, now: 1000, busy: true),
            reading(at: 940, now: 1002),
            reading(at: 990, now: 1004),
        ])
        let model = model(client, delays: Self.distantDelays)
        await model.refresh(forceLive: true).value
        let recheck = model.busyRecheckTask

        await model.refresh(forceLive: true).value
        #expect(model.snapshot.accounts.first?.busy == false)
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)
        #expect(model.busyRecheckTask == recheck, "the checkpoints already running are kept")

        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)
        #expect(model.busyRecheckTask == nil)
        #expect(client.calls == [true, true, false])
    }

    @Test("Row 7: a second ⌘R that fails keeps the busy baseline and its checkpoints")
    func failedSecondForcedKeepsBusy() async {
        let client = ScriptedClient([
            reading(at: 940, now: 1000, busy: true),
            QuotaFetch(result: .failure(.timedOut)),
            reading(at: 940, now: 1003),
            reading(at: 1005, now: 1013),
        ])
        let model = model(client, delays: [.milliseconds(300), .milliseconds(400)])
        await model.refresh(forceLive: true).value
        let recheck = model.busyRecheckTask

        await model.refresh(forceLive: true).value
        #expect(client.calls == [true, true])
        #expect(model.lastError == .timedOut)
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)
        #expect(model.bannerText == "\(ThebeesClientError.timedOut.message) · \(HeadroomModel.busyInProgressReason)")

        await recheck?.value
        #expect(client.calls == [true, true, false, false], "the checkpoints survived the failed ⌘R")
        #expect(model.lastError == nil)
        #expect(model.isStale == false)
    }

    @Test("Row 7: a slow first re-read does not stack overlapping calls, and takes one fresh post-checkpoint read if still busy")
    func slowRecheckDoesNotDelayGiveUp() async throws {
        let client = ScriptedClient(
            [
                reading(at: 940, now: 1000, busy: true),
                reading(at: 940, now: 1003),  // slow first re-read still sampled 940
                reading(at: 1009, now: 1014), // fresh read after slow one finishes picks up 1009
            ],
            holding: [1]
        )
        let model = model(client)
        await model.refresh(forceLive: true).value
        let recheck = model.busyRecheckTask

        try await Task.sleep(for: .milliseconds(200))
        #expect(client.calls == [true, false], "the last checkpoint joined the re-read still in flight without stacking")
        client.release(1)
        await recheck?.value
        #expect(client.calls == [true, false, false], "one fresh post-checkpoint read ran once the slow one ended")
        #expect(model.isStale == false)

        // Same invariant when the final checkpoint joins an ordinary panel-open refresh (not checkpoint 1).
        let openClient = ScriptedClient(
            [
                reading(at: 940, now: 1000, busy: true),
                reading(at: 940, now: 1003, busy: true), // checkpoint 1 finishes fast, still busy
                reading(at: 940, now: 1005, busy: true), // panel-open ordinary refresh held across final checkpoint
                reading(at: 1012, now: 1014),            // fresh read after panel-open refresh finishes clears stale
            ],
            holding: [2]
        )
        let openModel = self.model(openClient, delays: [.milliseconds(20), .milliseconds(160)])
        await openModel.refresh(forceLive: true).value
        let openRecheck = openModel.busyRecheckTask
        await waitUntil("checkpoint 1 finished") { openClient.calls.count == 2 && !openModel.isRefreshing }
        _ = openModel.refresh(forceLive: false) // simulate panel open starting a slow ordinary refresh
        await waitUntil("panel-open refresh in flight") { openClient.calls.count == 3 }
        try await Task.sleep(for: .milliseconds(200))
        openClient.release(2)
        await openRecheck?.value
        #expect(openClient.calls == [true, false, false, false], "final checkpoint must run a fresh read after joining a panel-open refresh")
        #expect(openModel.isStale == false)
    }

    @Test("Row 7: an older schema-1 CLI that omits refresh_failed still marks a failed forced refresh stale via note")
    func legacyFailedForcedRefreshWithoutFlagIsStale() async throws {
        let account = accountJSON(
            id: "claude:claude", name: "claude", readingAt: 940, now: 1000,
            refreshFailed: nil, note: "live refresh failed: claude exited 3"
        )
        let failed = QuotaFetch(result: HeadroomEnvelope.decode(from: Data(envelopeJSON(now: 1000, accounts: [account]).utf8)))
        let client = ScriptedClient([failed, reading(at: 940, now: 1003), reading(at: 1005, now: 1013)])
        let model = model(client)
        await model.refresh(forceLive: true).value
        #expect(model.isStale == true)
        #expect(model.bannerText == "Live refresh failed for claude — showing cached data")
        await model.refresh(forceLive: false).value
        #expect(model.isStale == true)
        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)
    }

    @Test("Row 7: unclipped reading_at prevents false-positive advance when cache mtime was ahead of frozen now")
    func unclippedReadingAtPreventsFalseAdvance() async throws {
        func clipped(now: TimeInterval, age: TimeInterval, readingAt: TimeInterval, busy: Bool) throws -> QuotaFetch {
            let json = #"""
            {"schema":1,"now":\#(now),"configured":true,"daily_pct":14,"floor_pct":5,"refresh_minutes":10,"best":null,"vendors":[],"seats":{},
             "accounts":[{"id":"claude:claude","name":"claude","subtitle":"","vendor":"anthropic","kind":"claude","meter":"claude",
              "seats":["claude"],
              "seat_scores":[{"seat":"claude","score":10,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":\#(age),"reading_at":\#(readingAt),"busy":\#(busy),"refresh_failed":false}],
              "windows":[{"length_h":168,"used":10,"left_h":100,"resets_at":\#(now + 360_000),"rolled":false}],
              "limits":{},"state":"ok","reason":null,"score":10,"reserve_pct":null,"blocked":false,"busy":\#(busy),
              "refresh_failed":false,"rolled":false,"age_s":\#(age),"reading_at":\#(readingAt),"source":"session","note":"","command":"claude"}]}
            """#
            return QuotaFetch(result: .success(try HeadroomEnvelope.decode(from: Data(json.utf8)).get()))
        }
        let client = ScriptedClient([
            try clipped(now: 1000, age: 0, readingAt: 1000.2, busy: true),
            try clipped(now: 1003, age: 2.8, readingAt: 1000.2, busy: false),
            try clipped(now: 1006, age: 0, readingAt: 1006.0, busy: false),
        ])
        let model = model(client, delays: Self.distantDelays)
        await model.refresh(forceLive: true).value
        #expect(model.isStale == true)
        await model.refresh(forceLive: false).value
        #expect(model.isStale == true, "same 1000.2 file must not clear stale even though age was clipped to 0")
        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)
    }

    @Test("Row 3: a timed-out stale snapshot suppresses activeBestAccount and blocks ⌘C / unfocused Return copy")
    func staleSnapshotSuppressesBestCopy() async throws {
        let goodJSON = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000),
        ]).replacingOccurrences(of: #""best":null"#, with: #""best":"claude:claude""#)
        let good = QuotaFetch(result: HeadroomEnvelope.decode(from: Data(goodJSON.utf8)))
        let client = ScriptedClient([good, QuotaFetch(result: .failure(.timedOut))])
        let model = model(client)
        var copied: [String] = []
        model.onCopyCommand = { copied.append($0) }

        await model.refresh(forceLive: false).value
        #expect(model.activeBestAccount?.id == "claude:claude")
        #expect(model.handleKey(.confirm) == true)
        #expect(copied == ["claude"])

        await model.refresh(forceLive: true).value
        #expect(model.isStale == true)
        #expect(model.activeBestAccount == nil)
        #expect(!model.subtitleLine.contains("Spend claude next"))
        model.copyBestSeatCommand()
        #expect(model.handleKey(.confirm) == true)
        #expect(copied == ["claude"], "stale snapshot must not copy the old Best account on ⌘C or unfocused Return")
    }

    @Test("A ⌘R whose live meter failed keeps the cached numbers marked stale until a newer reading arrives")
    func failedForcedRefreshIsStale() async {
        let client = ScriptedClient([
            reading(at: 940, now: 1000, refreshFailed: true),
            reading(at: 940, now: 1003),
            reading(at: 1005, now: 1013, refreshFailed: false),
        ])
        let model = model(client)
        await model.refresh(forceLive: true).value

        #expect(model.snapshot.accounts.first?.state == .ok)
        #expect(model.snapshot.accounts.first?.busy == false)
        #expect(model.lastError == nil)
        #expect(model.isStale == true)
        #expect(model.bannerText == "Live refresh failed for claude — showing cached data")
        #expect(model.busyRecheckTask == nil, "nothing is in progress, so there is nothing to re-read for")

        await model.refresh(forceLive: false).value
        #expect(model.isStale == true, "the same 940 reading is still the one the refresh failed to replace")

        await model.refresh(forceLive: false).value
        #expect(model.isStale == false)
        #expect(model.bannerText == nil)
    }

    @Test("A failed ⌘R on an account with no cached windows is its failed row, not a stale banner")
    func failedForcedRefreshWithoutCacheIsNotStale() async {
        let client = ScriptedClient([reading(at: nil, now: 1000, refreshFailed: true)])
        let model = model(client)
        await model.refresh(forceLive: true).value
        #expect(model.isStale == false)
        #expect(model.subtitleLine == "No readings yet — run a session or refresh")
    }

    @Test("Settings opens the config thebees reported, and the client's own guess only before any report")
    func configURLPrefersTheReportedPath() async throws {
        let json = envelopeJSON(now: 1000, accounts: [])
            .replacingOccurrences(of: #""schema":1,"#, with: #""schema":1,"config_path":"/srv/thebees/own.yaml","#)
        let client = ScriptedClient([QuotaFetch(result: HeadroomEnvelope.decode(from: Data(json.utf8)))])
        let model = model(client)
        #expect(await model.thebeesConfigURL().path == "/nonexistent/config.yaml")

        await model.refresh(forceLive: false).value
        #expect(model.snapshot.configPath == "/srv/thebees/own.yaml")
        #expect(await model.thebeesConfigURL().path == "/srv/thebees/own.yaml")
    }

    @Test("The freshness predicate is strict on both timelines")
    func freshnessPredicate() {
        #expect(HeadroomModel.hasAdvanced(from: 940, to: 940) == false)
        #expect(HeadroomModel.hasAdvanced(from: 940, to: 940.01) == false)
        #expect(HeadroomModel.hasAdvanced(from: 940, to: 940.02) == true)
        #expect(HeadroomModel.hasAdvanced(from: 940, to: nil) == false)
        #expect(HeadroomModel.hasAdvanced(from: nil, to: nil) == false)
        #expect(HeadroomModel.hasAdvanced(from: nil, to: 1005) == true)
    }

    @Test("A ⌘R with no busy account is fresh at once")
    func forcedWithoutBusyIsFresh() async {
        let client = ScriptedClient([reading(at: 999, now: 1000)])
        let model = model(client)
        await model.refresh(forceLive: true).value
        #expect(model.isStale == false)
        #expect(model.busyRecheckTask == nil)
        #expect(client.calls == [true])
    }

    @Test("Row 7: busy clears only when EVERY busy account advances, not just one")
    func busyRequiresEveryAccountToAdvance() async throws {
        func pair(aAt: TimeInterval, bAt: TimeInterval, now: TimeInterval, busy: Bool = false) throws -> QuotaFetch {
            let json = envelopeJSON(now: now, accounts: [
                accountJSON(id: "claude:a", name: "a", readingAt: aAt, now: now, busy: busy),
                accountJSON(id: "claude:b", name: "b", readingAt: bAt, now: now, busy: busy),
            ])
            return QuotaFetch(result: .success(try HeadroomEnvelope.decode(from: Data(json.utf8)).get()))
        }
        let client = ScriptedClient(
            [
                try pair(aAt: 940, bAt: 940, now: 1000, busy: true),
                try pair(aAt: 1005, bAt: 940, now: 1003),
                try pair(aAt: 1005, bAt: 1008, now: 1013),
            ],
            holding: [2]
        )
        let model = model(client)
        await model.refresh(forceLive: true).value
        #expect(model.staleReason == HeadroomModel.busyInProgressReason)
        let recheck = model.busyRecheckTask

        await waitUntil("second recheck started") { client.calls.count == 3 }
        #expect(model.snapshot.collectedAt == 1003)
        #expect(model.staleReason == HeadroomModel.busyInProgressReason, "only account a advanced; b is still at 940")

        client.release(2)
        await recheck?.value
        #expect(model.isStale == false)
    }

    @Test("Row 7: a cancelled plain refresh returning late with an error cannot clobber an in-flight ⌘R")
    func cancelledPlainErrorDoesNotClobberForced() async {
        let client = ScriptedClient(
            [
                QuotaFetch(result: .failure(.cliFailed("late plain failure"))),
                reading(at: 990, now: 1000, name: "from-forced"),
            ],
            holding: [0, 1]
        )
        let model = model(client)

        let plain = model.refresh(forceLive: false)
        await waitUntil("plain call in flight") { client.calls.count == 1 }
        let forced = model.refresh(forceLive: true)
        await waitUntil("forced call in flight") { client.calls.count == 2 }

        // Release the stale plain call while forced is STILL in flight.
        client.release(0)
        await plain.value
        #expect(model.lastError == nil, "stale plain failure must not overwrite lastError")
        #expect(model.isRefreshing == true, "stale plain completion must not clear isRefreshing")
        #expect(model.refresh(forceLive: false) == forced, "stale plain completion must not clear refreshTask")

        client.release(1)
        await forced.value
        #expect(model.lastError == nil)
        #expect(model.snapshot.accounts.first?.name == "from-forced")
        #expect(model.isRefreshing == false)
    }

    @Test("An ordinary refresh whose overdue live meter failed still marks cached windows stale")
    func ordinaryRefreshFailureMarksCachedWindowsStale() async {
        let client = ScriptedClient([
            reading(at: 940, now: 1000, refreshFailed: true),
            reading(at: 940, now: 1005, refreshFailed: false),
            reading(at: 1010, now: 1010, refreshFailed: false),
        ])
        let model = model(client)
        await model.refresh(forceLive: false).value
        #expect(model.isStale == true)
        #expect(model.activeBestAccount == nil)
        await model.refresh(forceLive: false).value
        #expect(model.isStale == true, "unchanged cached reading stays stale")
        await model.refresh(forceLive: false).value
        #expect(model.isStale == false, "newer reading clears stale")
    }

    @Test("Row 7: a later busy response with a nil or older reading never lowers the freshness baseline")
    func busyBaselineNeverRegresses() async {
        // 940 -> nil -> 940 must stay stale (nil must not reset baseline so 940 looks "new").
        let nilClient = ScriptedClient([
            reading(at: 940, now: 1000, busy: true),
            reading(at: nil, now: 1002, busy: true),
            reading(at: 940, now: 1004),
            reading(at: 941, now: 1006),
        ])
        let nilModel = model(nilClient, delays: Self.distantDelays)
        await nilModel.refresh(forceLive: true).value
        await nilModel.refresh(forceLive: true).value
        await nilModel.refresh(forceLive: false).value
        #expect(nilModel.isStale == true, "returning to 940 after a nil busy snapshot is not a fresh reading")
        await nilModel.refresh(forceLive: false).value
        #expect(nilModel.isStale == false)

        // 940 -> 900 -> 940 must stay stale (an older 900 reading must not replace the 940 baseline).
        let olderClient = ScriptedClient([
            reading(at: 940, now: 1000, busy: true),
            reading(at: 900, now: 1002, busy: true),
            reading(at: 940, now: 1004),
            reading(at: 941, now: 1006),
        ])
        let olderModel = model(olderClient, delays: Self.distantDelays)
        await olderModel.refresh(forceLive: true).value
        await olderModel.refresh(forceLive: true).value
        await olderModel.refresh(forceLive: false).value
        #expect(olderModel.isStale == true, "returning to 940 after an older 900 busy snapshot is not a fresh reading")
        await olderModel.refresh(forceLive: false).value
        #expect(olderModel.isStale == false)
    }

    @Test("Row 7: a pooled sibling that unlocks without writing keeps the account stale even when another seat has a newer cache")
    func pooledSiblingUnlockWithoutWriteStaysStale() async throws {
        func pooled(now: TimeInterval, aAge: TimeInterval, bAge: TimeInterval, bBusy: Bool) throws -> QuotaFetch {
            let acctAge = bBusy ? bAge : aAge
            let json = #"""
            {"schema":1,"now":\#(now),"configured":true,"daily_pct":14,"floor_pct":5,"refresh_minutes":10,"best":null,"vendors":[],"seats":{},
             "accounts":[{"id":"agy:pool-0123456789ab:Gemini Models","name":"a","subtitle":"a, b","vendor":"google","kind":"agy","meter":"agy",
              "seats":["a","b"],
              "seat_scores":[
                {"seat":"a","score":10,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":\#(aAge),"reading_at":\#(now - aAge),"busy":false,"refresh_failed":false},
                {"seat":"b","score":10,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":\#(bAge),"reading_at":\#(now - bAge),"busy":\#(bBusy),"refresh_failed":false}
              ],
              "windows":[{"length_h":168,"used":10,"left_h":100,"resets_at":\#(now + 360_000),"rolled":false}],
              "limits":{},"state":"ok","reason":null,"score":10,"reserve_pct":null,"blocked":false,"busy":\#(bBusy),
              "refresh_failed":false,"rolled":false,"age_s":\#(acctAge),"reading_at":\#(now - acctAge),"source":"live","note":"","command":"agy"}]}
            """#
            return QuotaFetch(result: .success(try HeadroomEnvelope.decode(from: Data(json.utf8)).get()))
        }
        let client = ScriptedClient([
            try pooled(now: 1000, aAge: 0, bAge: 60, bBusy: true),
            try pooled(now: 1003, aAge: 3, bAge: 63, bBusy: false), // B unlocked without writing; account age switched to A's 3s
            try pooled(now: 1006, aAge: 6, bAge: 0, bBusy: false),  // B finally refreshed
        ])
        let model = model(client, delays: Self.distantDelays)
        await model.refresh(forceLive: true).value
        #expect(model.isStale == true)

        await model.refresh(forceLive: false).value
        #expect(model.isStale == true, "B's reading stayed at 940; A's newer reading must not clear B's stale baseline")

        await model.refresh(forceLive: false).value
        #expect(model.isStale == false, "once B advances past 940, stale clears")
    }

    @Test("Row 7: removing a failed sibling clears stale, and clearing the last busy sibling exposes a remaining failure")
    func removedSiblingClearsStaleAndMixedBusyFailedTransitionsCleanly() async throws {
        func seatEntry(_ seat: String, now: TimeInterval, age: TimeInterval, busy: Bool = false, failed: Bool = false) -> String {
            #"{"seat":"\#(seat)","score":10,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false,"age_s":\#(age),"reading_at":\#(now - age),"busy":\#(busy),"refresh_failed":\#(failed)}"#
        }
        func makeAccount(now: TimeInterval, seats: [String], scores: [String], busy: Bool, failed: Bool, age: TimeInterval) throws -> QuotaFetch {
            let seatsList = seats.map { #""\#($0)""# }.joined(separator: ",")
            let json = #"""
            {"schema":1,"now":\#(now),"configured":true,"daily_pct":14,"floor_pct":5,"refresh_minutes":10,"best":null,"vendors":[],"seats":{},
             "accounts":[{"id":"agy:pool-0123456789ab:Gemini Models","name":"a","subtitle":"\#(seats.joined(separator: ", "))","vendor":"google","kind":"agy","meter":"agy",
              "seats":[\#(seatsList)],"seat_scores":[\#(scores.joined(separator: ","))],
              "windows":[{"length_h":168,"used":10,"left_h":100,"resets_at":\#(now + 360_000),"rolled":false}],
              "limits":{},"state":"ok","reason":null,"score":10,"reserve_pct":null,"blocked":false,"busy":\#(busy),
              "refresh_failed":\#(failed),"rolled":false,"age_s":\#(age),"reading_at":\#(now - age),"source":"live","note":"","command":"agy"}]}
            """#
            return QuotaFetch(result: .success(try HeadroomEnvelope.decode(from: Data(json.utf8)).get()))
        }

        // Case 1: failed sibling B is removed from config -> stale clears immediately once A is healthy.
        let removeClient = ScriptedClient([
            try makeAccount(
                now: 1000, seats: ["a", "b"],
                scores: [seatEntry("a", now: 1000, age: 0), seatEntry("b", now: 1000, age: 60, failed: true)],
                busy: false, failed: true, age: 60
            ),
            try makeAccount(
                now: 1005, seats: ["a"],
                scores: [seatEntry("a", now: 1005, age: 0)],
                busy: false, failed: false, age: 0
            ),
        ])
        let removeModel = model(removeClient, delays: Self.distantDelays)
        await removeModel.refresh(forceLive: true).value
        #expect(removeModel.isStale == true)
        await removeModel.refresh(forceLive: true).value
        #expect(removeModel.isStale == false, "a removed seat must not pin its account stale forever")

        // Case 2: A failed + B busy -> B clears -> cause switches to refreshFailed and busy rechecks stop.
        let mixedClient = ScriptedClient([
            try makeAccount(
                now: 1000, seats: ["a", "b"],
                scores: [seatEntry("a", now: 1000, age: 60, failed: true), seatEntry("b", now: 1000, age: 60, busy: true)],
                busy: true, failed: true, age: 60
            ),
            try makeAccount(
                now: 1003, seats: ["a", "b"],
                scores: [seatEntry("a", now: 1003, age: 63, failed: true), seatEntry("b", now: 1003, age: 0)],
                busy: false, failed: true, age: 63
            ),
            try makeAccount(
                now: 1006, seats: ["a", "b"],
                scores: [seatEntry("a", now: 1006, age: 0), seatEntry("b", now: 1006, age: 3)],
                busy: false, failed: false, age: 0
            ),
        ])
        let mixedModel = model(mixedClient, delays: Self.distantDelays)
        await mixedModel.refresh(forceLive: true).value
        #expect(mixedModel.staleReason == HeadroomModel.busyInProgressReason)
        #expect(mixedModel.busyRecheckTask != nil)

        await mixedModel.refresh(forceLive: false).value
        #expect(mixedModel.staleReason == "Live refresh failed for a — showing cached data")
        #expect(mixedModel.busyRecheckTask == nil, "clearing the last busy seat must end busy rechecks")

        await mixedModel.refresh(forceLive: false).value
        #expect(mixedModel.isStale == false)

        // Case 3: the SAME seat that was busy fails on a subsequent plain recheck -> transitions to
        // refreshFailed while preserving its 940 baseline and stops busy rechecks.
        let sameSeatClient = ScriptedClient([
            try makeAccount(
                now: 1000, seats: ["a"],
                scores: [seatEntry("a", now: 1000, age: 60, busy: true)],
                busy: true, failed: false, age: 60
            ),
            try makeAccount(
                now: 1003, seats: ["a"],
                scores: [seatEntry("a", now: 1003, age: 63, failed: true)],
                busy: false, failed: true, age: 63
            ),
            try makeAccount(
                now: 1006, seats: ["a"],
                scores: [seatEntry("a", now: 1006, age: 66)],
                busy: false, failed: false, age: 66
            ),
            try makeAccount(
                now: 1009, seats: ["a"],
                scores: [seatEntry("a", now: 1009, age: 0)],
                busy: false, failed: false, age: 0
            ),
        ])
        let sameSeatModel = model(sameSeatClient, delays: Self.distantDelays)
        await sameSeatModel.refresh(forceLive: true).value
        #expect(sameSeatModel.staleReason == HeadroomModel.busyInProgressReason)
        #expect(sameSeatModel.busyRecheckTask != nil)

        await sameSeatModel.refresh(forceLive: false).value
        #expect(sameSeatModel.staleReason == "Live refresh failed for a — showing cached data")
        #expect(sameSeatModel.busyRecheckTask == nil, "a confirmed failure for the busy seat must end busy rechecks")

        await sameSeatModel.refresh(forceLive: false).value
        #expect(sameSeatModel.isStale == true, "same 940 reading stays stale even after failure cooldown")

        await sameSeatModel.refresh(forceLive: false).value
        #expect(sameSeatModel.isStale == false)
    }
}

// MARK: - Panel behavior on the demo data

@Suite("HeadroomModel panel")
@MainActor
struct HeadroomModelPanelTests {
    @Test("Opens, refreshes, navigates rows in thebees order, and copies commands")
    func panelLifecycleAndNavigation() async {
        let model = HeadroomModel(
            client: DemoQuotaClient(),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(),
            clock: { DemoData.referenceNow }
        )
        var events: [PanelLifecycleEvent] = []
        var copied: [String] = []
        model.onPanelEvent = { events.append($0) }
        model.onCopyCommand = { copied.append($0) }

        model.open()
        #expect(events.first == .opened)
        await model.refresh(forceLive: false).value

        #expect(model.snapshot.accounts.map(\.name) == ["agy", "claude", "claude-pro", "claude-team", "codex"])
        #expect(model.snapshot.bestAccount?.id == "codex:~/.codex")
        #expect(model.subtitleLine == "Spend codex next · ~14% would go unused at reset")
        #expect(model.snapshot.vendorSummaries.map(\.vendor) == ["google", "anthropic", "openai"])
        #expect(model.snapshot.vendorRunCount == 3)

        #expect(model.handleKey(.confirm) == true)
        #expect(copied == ["codex"], "Return with no focus copies the best account")
        #expect(model.handleKey(.down) == true)
        #expect(model.focusedSeatID == "agy:default:Gemini Models")
        #expect(model.handleKey(.up) == true)
        #expect(model.focusedSeatID == "codex:~/.codex")
        #expect(model.handleKey(.down) == true)
        #expect(model.handleKey(.confirm) == true)
        #expect(copied.last == "agy")

        model.showingSettings = true
        #expect(model.handleKey(.escape) == true)
        #expect(model.showingSettings == false)
        #expect(model.isOpen == true)
        #expect(model.handleKey(.escape) == true)
        #expect(model.isOpen == false)
        #expect(events.last == .closed)
    }

    @Test("An account without a command copies nothing")
    func copyIsNoOpWithoutCommand() throws {
        let json = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "command:probe", name: "probe", readingAt: 940, now: 1000)
                .replacingOccurrences(of: #""command":"probe""#, with: #""command":null"#),
        ])
        let account = try #require(try HeadroomEnvelope.decode(from: Data(json.utf8)).get().accounts.first)
        let model = HeadroomModel(client: DemoQuotaClient(), speed: NoSpeedEnvironment(), store: InMemoryPreferencesStore())
        var copied: [String] = []
        model.onCopyCommand = { copied.append($0) }

        model.copySeatCommand(account)
        model.copyBestSeatCommand()
        #expect(copied.isEmpty)
        #expect(model.copiedBanner == nil)
    }

    @Test("Preferences persist, including the thebees path and dual-slot pins by account id")
    func persistsPreferences() {
        let suite = "com.strml.headroom.tests.\(UUID().uuidString)"
        defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
        let store = UserDefaultsPreferencesStore(suiteName: suite)
        var prefs = store.load()
        #expect(prefs.thebeesPath == "")
        #expect(prefs.iconMode == .vendorRings)

        prefs.iconMode = .dualRingsPlusPercent
        prefs.displayMode = .remaining
        prefs.thebeesPath = "~/.local/bin/thebees"
        prefs.setDualSeatID("agy:default:Gemini Models", at: 0)
        prefs.setDualSeatID("codex:~/.codex", at: 1)
        prefs.setDualSeatTitle("AGY-my-extra", at: 0)
        prefs.setDualSeatTitle("CDX", at: 1)
        #expect(prefs.dualSeatTitles == ["AGY-my", "CDX"])

        prefs.setDualSeatID("codex:~/.codex", at: 0)
        #expect(prefs.dualSeatIDs == ["codex:~/.codex", "agy:default:Gemini Models"])
        #expect(prefs.dualSeatTitles == ["CDX", "AGY-my"])

        store.save(prefs)
        #expect(store.load() == prefs)
    }

    @Test("Dual slots honor pins by account id and fall back in thebees order")
    func resolvedDualSlots() throws {
        let snapshot = HeadroomSnapshot(envelope: try HeadroomEnvelope.decode(from: Data(DemoData.envelopeJSON.utf8)).get())

        #expect(snapshot.resolvedDualSlots(preferredIDs: []).map(\.account.name) == ["agy", "claude"])
        #expect(
            snapshot.resolvedDualSlots(preferredIDs: ["codex:~/.codex", "claude:claude-team"]).map(\.account.name)
                == ["codex", "claude-team"]
        )

        let partial = snapshot.resolvedDualSlots(preferredIDs: ["", "agy:default:Gemini Models"])
        #expect(partial.map(\.account.name) == ["claude", "agy"])

        let missing = snapshot.resolvedDualSlots(preferredIDs: ["claude:gone", "codex:~/.codex"])
        #expect(missing.map(\.isFallbackForMissingPin) == [true, false])
        #expect(missing.map(\.account.name) == ["agy", "codex"])

        let duplicate = snapshot.resolvedDualSlots(preferredIDs: ["codex:~/.codex", "codex:~/.codex"])
        #expect(duplicate.map(\.account.name) == ["codex", "agy"])
        #expect(HeadroomSnapshot.empty.resolvedDualSlots(preferredIDs: ["codex:~/.codex"]).isEmpty)
    }

    @Test("UsageDisplayMode converts between used and remaining percentages")
    func usageDisplayModeConversion() {
        #expect(UsageDisplayMode.used.displayPercent(fromUsed: 39) == 39)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 39) == 61)
        #expect(UsageDisplayMode.remaining.displayPercent(fromUsed: 120) == 0)
        #expect(UsageDisplayMode.used.displayPercent(fromUsed: -5) == 0)
    }
}

// MARK: - The schema 1 contract (rows 9, 10, 12, 13, 14)

@Suite("Schema 1 contract")
struct ContractTests {
    static let goldenFixtureURL = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()
        .deletingLastPathComponent()
        .deletingLastPathComponent()
        .appendingPathComponent("../../tests/fixtures/headroom-readings.json")
        .standardizedFileURL

    /// Hand-written to the plan's contract tables: one account per case the display has to draw.
    static let inlineContract = #"""
    {"schema":1,"now":1000000,"configured":true,"daily_pct":14.3,"floor_pct":5,"refresh_minutes":10,
     "a_future_additive_key":{"ignored":true},
     "best":"claude:claude",
     "vendors":[{"vendor":"anthropic","account_id":"claude:claude"},
                {"vendor":"google","account_id":"agy:default:Gemini Models"},
                {"vendor":"mistral","account_id":"command:le-chat"}],
     "seats":{"claude":{"score":12.5},"claude-team":{"score":"reserved"},"codex":{"score":"failed"},
              "agy":{"score":"throttled"},"le-chat":{"score":null}},
     "accounts":[
      {"id":"claude:claude","name":"claude","subtitle":"","vendor":"anthropic","kind":"claude","meter":"claude",
       "seats":["claude"],
       "seat_scores":[{"seat":"claude","score":12.5,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false}],
       "windows":[{"length_h":5,"used":12,"left_h":3.5,"resets_at":1012600,"rolled":false},
                  {"length_h":168,"used":60,"left_h":46,"resets_at":1165600,"rolled":false}],
       "limits":{"sonnet":{"length_h":168,"used":20.5,"left_h":46,"resets_at":1165600,"rolled":false,"score":52.1},
                 "fable":{"length_h":168,"used":0,"left_h":168,"resets_at":1604800,"rolled":true,"score":null}},
       "state":"ok","reason":null,"score":12.5,"reserve_pct":null,"blocked":false,"busy":false,"rolled":false,
       "age_s":42.5,"reading_at":999957.5,"source":"live","note":"","command":"claude"},
      {"id":"claude:claude-team","name":"claude-team","subtitle":"","vendor":"anthropic","kind":"claude","meter":"claude",
       "seats":["claude-team"],
       "seat_scores":[{"seat":"claude-team","score":null,"state":"throttled","reason":"reserve","weight":0.5,"reserve_pct":80,"blocked":false}],
       "windows":[{"length_h":168,"used":81,"left_h":30,"resets_at":1108000,"rolled":false}],
       "limits":{},
       "state":"throttled","reason":"reserve","score":null,"reserve_pct":80,"blocked":false,"busy":true,"rolled":false,
       "age_s":300,"reading_at":999700,"source":"session","note":"19% left is inside the 80% reserve","command":"claude-team"},
      {"id":"claude:claude-old","name":"claude-old","subtitle":"","vendor":"anthropic","kind":"claude","meter":"claude",
       "seats":["claude-old"],
       "seat_scores":[{"seat":"claude-old","score":30,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":true}],
       "windows":[{"length_h":168,"used":0,"left_h":168,"resets_at":1604800,"rolled":true}],
       "limits":{},
       "state":"ok","reason":null,"score":30,"reserve_pct":null,"blocked":true,"busy":false,"rolled":true,
       "age_s":90000,"reading_at":910000,"source":"session","note":"blocked until 2026-12-20: rate limited","command":"claude-old"},
      {"id":"codex:~/.codex","name":"codex","subtitle":"","vendor":"openai","kind":"codex","meter":"codex",
       "seats":["codex"],
       "seat_scores":[{"seat":"codex","score":null,"state":"failed","reason":"meter_failed","weight":1,"reserve_pct":null,"blocked":false}],
       "windows":[],"limits":{},
       "state":"failed","reason":"meter_failed","score":null,"reserve_pct":null,"blocked":false,"busy":false,"rolled":false,
       "age_s":null,"reading_at":null,"source":null,"note":"codex app-server gave no rate limits","command":"codex"},
      {"id":"agy:default:Gemini Models","name":"agy","subtitle":"agy, agy-worker","vendor":"google","kind":"agy","meter":"agy",
       "seats":["agy","agy-worker"],
       "seat_scores":[{"seat":"agy","score":8,"state":"ok","reason":null,"weight":1,"reserve_pct":null,"blocked":false},
                      {"seat":"agy-worker","score":4,"state":"ok","reason":null,"weight":0.5,"reserve_pct":null,"blocked":false}],
       "windows":[{"length_h":168,"used":45,"left_h":83,"resets_at":1298800,"rolled":false}],
       "limits":{},
       "state":"ok","reason":null,"score":8,"reserve_pct":null,"blocked":false,"busy":false,"rolled":false,
       "age_s":180,"reading_at":999820,"source":"live","note":"","command":"agy"},
      {"id":"command:le-chat","name":"le-chat","subtitle":"","vendor":"mistral","kind":"cmd","meter":"command",
       "seats":["le-chat"],
       "seat_scores":[{"seat":"le-chat","score":null,"state":"paused","reason":"quota_holiday","weight":1,"reserve_pct":null,"blocked":false}],
       "windows":[{"length_h":24,"used":99,"left_h":2,"resets_at":null,"rolled":false}],
       "limits":{},
       "state":"paused","reason":"quota_holiday","score":null,"reserve_pct":null,"blocked":false,"busy":false,"rolled":false,
       "age_s":5,"reading_at":999995,"source":"live","note":"","command":null}
     ]}
    """#

    private func decodeInline() throws -> HeadroomEnvelope {
        try HeadroomEnvelope.decode(from: Data(Self.inlineContract.utf8)).get()
    }

    @Test("Decodes every account case in thebees order and never touches seats")
    func decodesInlineContract() throws {
        let envelope = try decodeInline()
        #expect(envelope.schema == 1)
        #expect(envelope.now == 1_000_000)
        #expect(envelope.dailyPct == 14.3)
        #expect(envelope.floorPct == 5)
        #expect(envelope.refreshMinutes == 10)
        #expect(envelope.configPath == nil, "config_path is additive: an envelope without it still decodes")
        #expect(envelope.accounts.allSatisfy { $0.refreshFailed == false }, "refresh_failed defaults to false")
        #expect(envelope.accounts.map(\.id) == [
            "claude:claude", "claude:claude-team", "claude:claude-old", "codex:~/.codex",
            "agy:default:Gemini Models", "command:le-chat",
        ])

        let healthy = envelope.accounts[0]
        #expect(healthy.state == .ok)
        #expect(healthy.reason == nil)
        #expect(healthy.score == 12.5)
        #expect(healthy.ageSeconds == 42.5)
        #expect(healthy.source == "live")
        #expect(healthy.command == "claude")
        #expect(healthy.window5h == QuotaWindow(lengthHours: 5, used: 12, leftHours: 3.5, resetsAt: 1_012_600))
        #expect(healthy.window7d?.used == 60)
        #expect(healthy.badgeText == "+13%")
        #expect(healthy.limits["sonnet"]?.score == 52.1)
        #expect(healthy.limits["sonnet"]?.window.resetsAt == 1_165_600)
        #expect(healthy.limits["fable"]?.window.rolled == true)
        #expect(healthy.limits["fable"]?.score == nil)
        #expect(healthy.limitLabels(for: .used) == ["fable 0% (rolled)", "sonnet 21%"])
        #expect(healthy.limitLabels(for: .remaining) == ["fable 100% (rolled)", "sonnet 80%"])

        let reserved = envelope.accounts[1]
        #expect(reserved.state == .throttled)
        #expect(reserved.reason == .reserve)
        #expect(reserved.isReserved)
        #expect(reserved.reservePct == 80)
        #expect(reserved.score == nil)
        #expect(reserved.busy == true)
        #expect(reserved.badgeText == "reserve")
        #expect(reserved.seatScores.first?.weight == 0.5)

        let blocked = envelope.accounts[2]
        #expect(blocked.blocked == true)
        #expect(blocked.isReady == false)
        #expect(blocked.rolled == true)
        #expect(blocked.windows.first?.rolled == true)
        #expect(blocked.windows.first?.isActiveShortWindow == false)

        let failed = envelope.accounts[3]
        #expect(failed.state == .failed)
        #expect(failed.reason == .meterFailed)
        #expect(failed.windows.isEmpty)
        #expect(failed.ageSeconds == nil)
        #expect(failed.source == nil)
        #expect(failed.primaryUsedPercent == nil)
        #expect(failed.note == "codex app-server gave no rate limits")
        #expect(failed.badgeText == "failed")

        let shared = envelope.accounts[4]
        #expect(shared.seats == ["agy", "agy-worker"])
        #expect(shared.subtitle == "agy, agy-worker")
        #expect(shared.seatScores.map(\.score) == [8, 4])
        #expect(shared.differingSeatScores.map(\.seat) == ["agy", "agy-worker"])
        #expect(healthy.differingSeatScores.isEmpty)
    }

    @Test("Unknown vendors, states, and reasons decode instead of failing the whole envelope")
    func decodesOpenStrings() throws {
        let future = try #require(try decodeInline().accounts.last)
        #expect(future.vendor == "mistral")
        #expect(future.state == .unknown)
        #expect(future.reason == .other)
        #expect(future.seatScores.first?.state == .unknown)
        #expect(future.command == nil)
        #expect(future.badgeText == "no data")

        #expect(VendorDisplay.displayName("mistral") == "Mistral")
        #expect(VendorDisplay.displayName("anthropic") == "Claude")
        #expect(VendorDisplay.displayName("openai") == "Codex")
        #expect(VendorDisplay.displayName("google") == "Antigravity")
    }

    @Test("Extreme scores outside Int range clamp safely instead of trapping")
    @MainActor
    func clampsExtremeScoresWithoutOverflow() async throws {
        let huge = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "command:big", name: "big", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""score":1.7"#, with: #""score":1e300"#),
            accountJSON(id: "command:neg", name: "neg", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""score":1.7"#, with: #""score":-1e300"#),
        ]).replacingOccurrences(of: #""best":null"#, with: #""best":"command:big""#)
        let envelope = try HeadroomEnvelope.decode(from: Data(huge.utf8)).get()
        #expect(envelope.accounts[0].badgeText == "+999999%")
        #expect(envelope.accounts[1].badgeText == "-999999%")

        let model = HeadroomModel(
            client: ScriptedClient([QuotaFetch(result: .success(envelope))]),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual))
        )
        await model.refresh(forceLive: false).value
        #expect(model.subtitleLine.contains("999999%"))
        #expect(UsageFormatting.roundedInt(.infinity) == 0)
        #expect(UsageFormatting.roundedInt(.nan) == 0)
        #expect(UsageFormatting.countdown(until: 1e30, now: 1000) != "—")
        #expect(UsageFormatting.age(1e30) != "stale")
    }

    @Test("best and vendors[] are looked up by account id, exactly as thebees chose them")
    func snapshotUsesPythonPicks() throws {
        let snapshot = HeadroomSnapshot(envelope: try decodeInline())
        #expect(snapshot.bestAccount?.id == "claude:claude")
        #expect(snapshot.isBest(snapshot.accounts[0]))
        #expect(snapshot.vendorSummaries.map(\.vendor) == ["anthropic", "google", "mistral"])
        #expect(snapshot.vendorSummaries.map(\.account.id) == ["claude:claude", "agy:default:Gemini Models", "command:le-chat"])
        #expect(snapshot.readyCount == 2)
        #expect(snapshot.vendorRunCount == 4)
        #expect(snapshot.collectedAt == 1_000_000)
        #expect(snapshot.newestAgeSeconds == 5)
        #expect(snapshot.newestAgeSeconds(at: 1_000_000) == 5)
        #expect(UsageFormatting.age(snapshot.newestAgeSeconds(at: 1_000_120)) == "2m ago", "a kept snapshot keeps ageing")
        #expect(snapshot.newestAgeSeconds(at: 999_000) == 5, "a clock behind the report never makes a reading younger")
        #expect(snapshot.needsSetup == false)

        var rerouted = try decodeInline()
        rerouted.best = "claude:claude-old"
        rerouted.vendors = [VendorSummary(vendor: "anthropic", accountId: "claude:claude-team")]
        let obedient = HeadroomSnapshot(envelope: rerouted)
        #expect(obedient.bestAccount?.id == "claude:claude-old", "Swift does not second-guess the pick")
        #expect(obedient.vendorSummaries.map(\.account.id) == ["claude:claude-team"])

        rerouted.best = "claude:not-in-accounts"
        #expect(HeadroomSnapshot(envelope: rerouted).bestAccount == nil)
    }

    @Test("The additive config_path and refresh_failed keys decode when thebees sends them")
    func decodesAdditiveKeys() throws {
        let json = Self.inlineContract
            .replacingOccurrences(of: #"{"schema":1,"#, with: #"{"schema":1,"config_path":"/home/u/.config/thebees/config.yaml","#)
            .replacingOccurrences(of: #""note":"","command":"claude"}"#, with: #""note":"","command":"claude","refresh_failed":true}"#)
        let envelope = try HeadroomEnvelope.decode(from: Data(json.utf8)).get()
        #expect(envelope.configPath == "/home/u/.config/thebees/config.yaml")
        #expect(HeadroomSnapshot(envelope: envelope).configPath == "/home/u/.config/thebees/config.yaml")
        #expect(envelope.accounts.map(\.refreshFailed) == [true, false, false, false, false, false])
    }

    @Test("A failed account that still has windows is not a first run")
    func needsSetupRequiresNoWindowsAnywhere() throws {
        func snapshot(_ accounts: [String]) throws -> HeadroomSnapshot {
            HeadroomSnapshot(envelope: try HeadroomEnvelope.decode(from: Data(envelopeJSON(now: 1000, accounts: accounts).utf8)).get())
        }
        let failedWithCache = accountJSON(id: "claude:claude", name: "claude", readingAt: 940, now: 1000)
            .replacingOccurrences(of: #""state":"ok","reason":null,"score":1.7"#, with: #""state":"failed","reason":"meter_failed","score":null"#)
        #expect(try snapshot([failedWithCache]).needsSetup == false)
        #expect(try snapshot([]).needsSetup == false, "no accounts at all has its own message")
    }

    @Test("A polymorphic score inside accounts[] is refused, not coerced")
    func stringScoreInAccountsIsInvalid() {
        let bad = Self.inlineContract.replacingOccurrences(
            of: #""state":"ok","reason":null,"score":12.5,"reserve_pct":null,"blocked":false,"busy":false"#,
            with: #""state":"ok","reason":null,"score":"throttled","reserve_pct":null,"blocked":false,"busy":false"#
        )
        #expect(bad != Self.inlineContract)
        #expect(HeadroomEnvelope.decode(from: Data(bad.utf8)) == .failure(.invalidOutput("wrong type at accounts.Index 0.score")))
    }

    @Test("Schema is checked before anything else decodes")
    func schemaGate() {
        let missing = Self.inlineContract.replacingOccurrences(of: #""schema":1,"#, with: "")
        let newer = Self.inlineContract.replacingOccurrences(of: #""schema":1,"#, with: #""schema":2,"#)
        let older = Self.inlineContract.replacingOccurrences(of: #""schema":1,"#, with: #""schema":0,"#)
        #expect(HeadroomEnvelope.decode(from: Data(missing.utf8)) == .failure(.needsThebeesUpdate))
        #expect(HeadroomEnvelope.decode(from: Data(newer.utf8)) == .failure(.needsAppUpdate))
        #expect(HeadroomEnvelope.decode(from: Data(older.utf8)) == .failure(.needsThebeesUpdate))
        #expect(HeadroomEnvelope.decode(from: Data(#"{"schema":2}"#.utf8)) == .failure(.needsAppUpdate))
        #expect(HeadroomEnvelope.decode(from: Data(#"{"schema":1}"#.utf8)) == .failure(.invalidOutput("missing key now")))
        #expect(HeadroomEnvelope.decode(from: Data("[1]".utf8)) == .failure(.invalidOutput("output is not a JSON object")))
    }

    @Test("Row 9: defaults-only output decodes and points at thebees init")
    @MainActor
    func defaultsOnly() async throws {
        func bare(_ id: String, _ name: String, _ vendor: String) -> String {
            accountJSON(id: id, name: name, vendor: vendor, readingAt: nil, now: 1000)
        }
        let failedAgy = bare("agy:default:Gemini Models", "agy", "google").replacingOccurrences(
            of: #""state":"unknown","reason":"no_data""#,
            with: #""state":"failed","reason":"meter_failed""#
        )
        let json = envelopeJSON(now: 1000, accounts: [
            bare("claude:claude", "claude", "anthropic"),
            bare("codex:~/.codex", "codex", "openai"),
            failedAgy,
        ]).replacingOccurrences(
            of: #""configured":true,"#,
            with: #""configured":false,"#
        ).replacingOccurrences(
            of: #""vendors":[]"#,
            with: #""vendors":[{"vendor":"anthropic","account_id":"claude:claude"},"#
                + #"{"vendor":"openai","account_id":"codex:~/.codex"},"#
                + #"{"vendor":"google","account_id":"agy:default:Gemini Models"}]"#
        )
        let envelope = try HeadroomEnvelope.decode(from: Data(json.utf8)).get()
        #expect(envelope.accounts.map(\.name) == ["claude", "codex", "agy"])
        #expect(envelope.accounts.map(\.state) == [.unknown, .unknown, .failed], "what a first run really reports")
        #expect(envelope.accounts.map(\.reason) == [.noData, .noData, .meterFailed])
        #expect(envelope.accounts.allSatisfy { $0.windows.isEmpty })

        let model = HeadroomModel(
            client: ScriptedClient([QuotaFetch(result: .success(envelope))]),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual))
        )
        await model.refresh(forceLive: false).value
        #expect(model.snapshot.needsSetup == true)
        #expect(model.snapshot.bestAccount == nil)
        #expect(model.snapshot.vendorSummaries.map(\.vendor) == ["anthropic", "openai", "google"])
        #expect(model.snapshot.vendorSummaries.allSatisfy { $0.account.primaryUsedPercent == nil })
        #expect(model.subtitleLine == "No readings yet · run thebees init")
        #expect(model.lastError == nil)

        // A single configured failing meter must NOT be misdiagnosed as first run.
        let singleFailedJSON = envelopeJSON(now: 1000, accounts: [failedAgy])
        let singleFailedEnv = try HeadroomEnvelope.decode(from: Data(singleFailedJSON.utf8)).get()
        let failedModel = HeadroomModel(
            client: ScriptedClient([QuotaFetch(result: .success(singleFailedEnv))]),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual))
        )
        await failedModel.refresh(forceLive: false).value
        #expect(failedModel.snapshot.needsSetup == false)
        #expect(failedModel.subtitleLine == "All meters failed — check login or config")

        // Configured Claude (unknown, no cache) + configured Agy (failed) must NOT be misdiagnosed as first run.
        let mixedConfiguredJSON = envelopeJSON(now: 1000, accounts: [
            bare("claude:claude", "claude", "anthropic"),
            failedAgy,
        ])
        let mixedConfiguredEnv = try HeadroomEnvelope.decode(from: Data(mixedConfiguredJSON.utf8)).get()
        let mixedConfiguredModel = HeadroomModel(
            client: ScriptedClient([QuotaFetch(result: .success(mixedConfiguredEnv))]),
            speed: NoSpeedEnvironment(),
            store: InMemoryPreferencesStore(HeadroomPreferences(refreshCadence: .manual))
        )
        await mixedConfiguredModel.refresh(forceLive: false).value
        #expect(mixedConfiguredModel.snapshot.needsSetup == false)
        #expect(mixedConfiguredModel.subtitleLine == "Meter failed — check login or config")

        // An older CLI omitting `configured` fails closed with `.needsThebeesUpdate` instead of misdiagnosing setup.
        let omittedConfiguredJSON = json.replacingOccurrences(of: #""configured":false,"#, with: "")
        #expect(HeadroomEnvelope.decode(from: Data(omittedConfiguredJSON.utf8)) == .failure(.needsThebeesUpdate))
    }

    @Test("Rows 10, 12, 13, 14: the golden fixture thebees generates decodes and keeps its invariants")
    func decodesGoldenFixture() throws {
        let text = try String(contentsOf: Self.goldenFixtureURL, encoding: .utf8)
        let envelope = try HeadroomEnvelope.decode(from: Data(text.utf8)).get()
        let snapshot = HeadroomSnapshot(envelope: envelope)
        let accounts = envelope.accounts

        #expect(envelope.schema == 1)
        #expect(envelope.configPath.map { $0.hasPrefix("/") } ?? true, "config_path, when thebees sends it, is absolute")
        #expect(accounts.allSatisfy { !$0.refreshFailed || $0.state != .unknown }, "a failed refresh is never a no-data row")
        #expect(Set(accounts.map(\.id)).count == accounts.count)
        #expect(snapshot.vendorSummaries.count == envelope.vendors.count, "every vendors[].account_id is an account")
        #expect(snapshot.vendorRunCount == Set(accounts.map(\.vendor)).count, "accounts are contiguous by vendor")
        #expect((snapshot.bestAccount != nil) == (envelope.best != nil))
        #expect(snapshot.bestAccount.map(\.isReady) ?? true, "best is ok and not blocked")
        #expect(accounts.allSatisfy { $0.seatScores.map(\.seat) == $0.seats })
        #expect(accounts.allSatisfy { ($0.state == .ok) == ($0.score != nil) })
        #expect(accounts.allSatisfy { $0.rolled == $0.windows.contains(where: \.rolled) })

        let failed = try #require(accounts.first { $0.state == .failed }, "row 10: a failed account is listed")
        #expect(failed.windows.isEmpty)
        #expect(failed.reason == .meterFailed)
        #expect(!failed.note.isEmpty)
        let shared = try #require(accounts.first { $0.seats.count > 1 }, "row 12: seats sharing one account")
        #expect(shared.subtitle == shared.seats.joined(separator: ", "))
        #expect(accounts.contains { $0.rolled }, "row 13: a rolled window")
    }

    @Test("Legacy unsafe agy IDs and non-profile KEY=VAL commands are rejected, and unsafe pins are dropped")
    func rejectsLegacyUnsafePayloadAndSanitizesPins() throws {
        let legacyID = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "agy:env API_KEY=sk-x agy:Gemini Models", name: "agy", vendor: "google", readingAt: 990, now: 1000),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(legacyID.utf8)) == .failure(.needsThebeesUpdate))

        let secretCmd = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude""#, with: #""command":"API_KEY=sk-x claude""#),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(secretCmd.utf8)) == .failure(.needsThebeesUpdate))

        let legacyFlagCmd = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude""#, with: #""command":"claude --token DEMO""#),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(legacyFlagCmd.utf8)) == .failure(.needsThebeesUpdate))

        let oneWordSecretCmd = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude""#, with: #""command":"'/opt/bin/claude-work --token=DEMO'""#),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(oneWordSecretCmd.utf8)) == .failure(.needsThebeesUpdate))

        let tabSecretCmd = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude""#, with: #""command":"'/opt/bin/claude-work\t--token DEMO'""#),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(tabSecretCmd.utf8)) == .failure(.needsThebeesUpdate))

        let missingReadingAt = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:claude", name: "claude", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""reading_at":990.0,"#, with: ""),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(missingReadingAt.utf8)) == .failure(.needsThebeesUpdate))

        let spoofedCmdPrefixID = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "agy:cmd-quota --token DEMO:Gemini Models", name: "agy", vendor: "google", readingAt: 990, now: 1000),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(spoofedCmdPrefixID.utf8)) == .failure(.needsThebeesUpdate))

        let spoofedPoolPrefixID = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: #"agy:pool-quota\t--token DEMO:Gemini Models"#, name: "agy", vendor: "google", readingAt: 990, now: 1000),
        ])
        #expect(HeadroomEnvelope.decode(from: Data(spoofedPoolPrefixID.utf8)) == .failure(.needsThebeesUpdate))

        let allowedProfileCmds = envelopeJSON(now: 1000, accounts: [
            accountJSON(id: "claude:work", name: "claude-work", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude-work""#, with: #""command":"CLAUDE_CONFIG_DIR=~/.claude-work claude""#),
            accountJSON(id: "claude:dir-eq", name: "claude-dir-eq", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"claude-dir-eq""#, with: #""command":"/opt/k=v/claude-work""#),
            accountJSON(id: "codex:~/work team=dev", name: "codex-work", vendor: "openai", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"codex-work""#, with: #""command":"CODEX_HOME=~/'work team=dev' codex""#),
            accountJSON(id: "codex:~/.codex", name: "codex", vendor: "openai", readingAt: 990, now: 1000)
                .replacingOccurrences(of: #""command":"codex""#, with: #""command":"env -u CODEX_HOME codex""#),
            accountJSON(id: "agy:pool-0123456789ab:Gemini Models", name: "agy", vendor: "google", readingAt: 990, now: 1000),
        ])
        #expect(try HeadroomEnvelope.decode(from: Data(allowedProfileCmds.utf8)).get().accounts.count == 5)

        let suite = "com.strml.headroom.tests.sanitize.\(UUID().uuidString)"
        defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
        let defaults = try #require(UserDefaults(suiteName: suite))
        defaults.set(
            ["agy:pool-quota\t--token DEMO:Gemini Models", "codex:~/work=dev"],
            forKey: "headroom.dualSeatIDs"
        )
        defaults.set(["LEAKED", "CDX"], forKey: "headroom.dualSeatTitles")
        let loaded = UserDefaultsPreferencesStore(suiteName: suite).load()
        #expect(loaded.dualSeatIDs == ["", "codex:~/work=dev"])
        #expect(loaded.dualSeatTitles == ["", "CDX"], "dropping an unsafe pin clears its paired custom title")
        #expect(defaults.stringArray(forKey: "headroom.dualSeatIDs") == ["", "codex:~/work=dev"], "load() persists sanitized pins")
        #expect(defaults.stringArray(forKey: "headroom.dualSeatTitles") == ["", "CDX"])

        defaults.set(
            ["agy:cmd-0123456789ab:Gemini Models", "agy:raw-unhashed:Gemini Models"],
            forKey: "headroom.dualSeatIDs"
        )
        defaults.set(["CMD", "RAW"], forKey: "headroom.dualSeatTitles")
        let loadedSecond = UserDefaultsPreferencesStore(suiteName: suite).load()
        #expect(loadedSecond.dualSeatIDs == ["agy:cmd-0123456789ab:Gemini Models"])
        #expect(loadedSecond.dualSeatTitles == ["CMD"])

        // Legacy valid unhashed pool- and invalid- pins migrate deterministically to Python's SHA-1 digest and keep their titles.
        defaults.set(
            ["agy:pool-agy:Gemini Models", "agy:invalid-bad%3Aseat:Gemini Models"],
            forKey: "headroom.dualSeatIDs"
        )
        defaults.set(["AGY", "BAD"], forKey: "headroom.dualSeatTitles")
        let migrated = UserDefaultsPreferencesStore(suiteName: suite).load()
        #expect(migrated.dualSeatIDs == [
            "agy:pool-b382a57dddcb:Gemini Models",
            "agy:invalid-7c1d91077b3f:Gemini Models",
        ])
        #expect(migrated.dualSeatTitles == ["AGY", "BAD"])
        // Saving and reloading migrated pins is idempotent (already-hashed IDs are not re-hashed).
        UserDefaultsPreferencesStore(suiteName: suite).save(migrated)
        let reloaded = UserDefaultsPreferencesStore(suiteName: suite).load()
        #expect(reloaded.dualSeatIDs == migrated.dualSeatIDs)
        #expect(reloaded.dualSeatTitles == ["AGY", "BAD"])
    }
}
