import Foundation
import Darwin

struct Portfolio: Decodable {
    struct Asset: Decodable {
        let name, symbol: String
        let qty: Int
    }
    struct Usage: Decodable {
        let picks, reviews: Int
        var count: Int { picks + reviews }
    }
    let equity, seed, cash: Int
    let usage: [String: Usage]
    let asset: Asset?
    let updated: TimeInterval
    let mode, status: String
    let nextResearch: [String: String]?
    let activeBooks: Int?
    struct Protection: Decodable {
        let threshold: Int?
        let reason: String
        let retry: Int
    }
    let protection: Protection?
}

enum Phase: String {
    case loading = "확인 중"
    case starting = "준비 중"
    case running = "운용 중"
    case delayed = "응답 지연"
    case recovering = "복구 중"
    case stopping = "정지 중"
    case paused = "일시정지"
    case ended = "기간 종료"
    case error = "확인 필요"

    var canPause: Bool { self == .running || self == .delayed || self == .starting || self == .recovering }
    var canToggle: Bool { canPause || self == .paused || self == .error }
    var action: String { canPause || self == .stopping ? "일시정지" : (self == .error ? "다시 시도" : "모의 운용 재개") }
    var symbol: String {
        switch self {
        case .running: return "waveform.path.ecg"
        case .paused: return "pause.circle.fill"
        case .ended: return "checkmark.circle.fill"
        case .delayed, .error: return "exclamationmark.triangle.fill"
        default: return "clock"
        }
    }
}

// All state transitions are serialized on the main queue. Only the pipe reader blocks.
final class Engine {
    private let defaults: UserDefaults
    private let resources: URL
    private var child: Process?
    private var input: FileHandle?
    private var activity: NSObjectProtocol?
    private var quitting = false
    private var requestedRun = false
    private var pendingError: String?
    private var finalPhase: Phase?
    private var retry: DispatchWorkItem?
    private let backoff: [TimeInterval]
    private var restoring = false
    private(set) var phase: Phase = .loading
    private(set) var message = "저장된 모의 장부를 확인합니다."
    private(set) var portfolio: Portfolio?
    private(set) var payload: [String: Any]?
    var onChange: () -> Void = {}
    var onQuit: () -> Void = {}

    init(resources: URL, defaults: UserDefaults = .standard, backoff: [TimeInterval] = [5, 15, 60]) {
        self.resources = resources
        self.defaults = defaults
        self.backoff = backoff
    }

    func start(hostRecovered: Bool = false) {
        let resume = defaults.bool(forKey: "resumeOnLaunch")
        if hostRecovered && resume {
            requestedRun = true
            recover()
        } else {
            launch(run: resume, restore: resume)
        }
    }

    func toggle() {
        if phase.canPause {
            requestedRun = false
            defaults.set(false, forKey: "resumeOnLaunch")
            if phase == .recovering {
                retry?.cancel()
                retry = nil
                launch(run: false)
            } else {
                stop()
            }
        } else if phase == .error {
            defaults.removeObject(forKey: "paperRestarts")
            launch(run: requestedRun, restore: restoring)
        } else if phase == .paused {
            launch(run: true)
        }
    }

    // Preserve the user's last choice across ordinary quits, logout and reboot.
    func prepareToQuit() -> Bool {
        quitting = true
        retry?.cancel()
        guard child != nil else { return true }
        stop()
        return false
    }

    private func stop() {
        change(.stopping, "진행 중인 조사를 중단하고 장부를 닫습니다.")
        // Tell the worker this is a manual pause or normal exit, as opposed to a lost parent.
        try? input?.write(contentsOf: Data([1]))
        try? input?.close()
        input = nil
    }

    func refresh() {
        if phase == .running, let book = portfolio, Date().timeIntervalSince1970 - book.updated > 130 {
            change(.delayed, "최근 갱신이 지연되고 있습니다. 마지막 기록을 표시합니다.")
        } else if phase == .paused, let book = portfolio,
                  let korea = TimeZone(identifier: "Asia/Seoul") {
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = korea
            if !calendar.isDateInToday(Date(timeIntervalSince1970: book.updated)) {
                launch(run: false)
            }
        }
    }

    private func change(_ new: Phase, _ detail: String) {
        phase = new
        message = detail
        if new == .running && activity == nil {
            activity = ProcessInfo.processInfo.beginActivity(
                options: [.userInitiated, .idleSystemSleepDisabled], reason: "MinuteWatch 모의 운용")
        } else if let token = activity, child == nil {
            ProcessInfo.processInfo.endActivity(token)
            activity = nil
        }
        onChange()
    }

    private func recover() {
        guard !quitting, requestedRun, child == nil, retry == nil else { return }
        let now = Date().timeIntervalSince1970
        var recent = (defaults.array(forKey: "paperRestarts") as? [Double] ?? []).filter { now - $0 < 600 }
        restoring = true
        guard recent.count < backoff.count else {
            change(.error, "10분 내 자동 복구 한도에 도달했습니다. 장부와 실행 환경을 확인하세요.")
            return
        }
        let seconds = backoff[recent.count]
        recent.append(now)
        defaults.set(recent, forKey: "paperRestarts")
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.phase == .recovering, !self.quitting, self.requestedRun else { return }
            self.retry = nil
            self.launch(run: true, restore: true)
        }
        retry = work
        change(.recovering, "운용 중단 감지 · \(Int(seconds))초 후 기존 장부를 확인하고 복구합니다 (\(recent.count)/\(backoff.count)).")
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
    }

    private func launch(run: Bool, restore: Bool = false) {
        guard child == nil, !quitting else { return }
        requestedRun = run
        restoring = restore
        finalPhase = nil
        pendingError = nil
        let process = Process()
        let commands = Pipe()
        let output = Pipe()
        process.executableURL = resources.appendingPathComponent("runtime/bin/python3")
        let script = resources.appendingPathComponent("paper_service.py")
        let mode = run ? ["--run", "--supervised"] + (restore ? ["--restore"] : []) : ["--snapshot"]
        process.arguments = ["-I", "-B", "-u", script.path] + mode
        process.currentDirectoryURL = resources
        process.environment = ProcessInfo.processInfo.environment.filter {
            ["HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "__CF_USER_TEXT_ENCODING"].contains($0.key)
        }.merging(["PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8"]) { old, _ in old }
        process.standardInput = commands
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            change(.error, "모의 운용 프로그램을 열지 못했습니다. 앱을 다시 설치하세요.")
            return
        }
        child = process
        input = commands.fileHandleForWriting
        _ = fcntl(commands.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
        if run { change(.starting, "ChatGPT 로그인과 장부를 확인합니다.") }
        else { change(.loading, "저장된 모의 장부를 확인합니다.") }

        DispatchQueue.global(qos: .utility).async { [weak self] in
            let reader = output.fileHandleForReading
            var buffer = Data()
            while true {
                let block = reader.availableData
                if block.isEmpty { break }
                buffer.append(block)
                while let end = buffer.firstIndex(of: 10) {
                    let row = Data(buffer[..<end])
                    buffer.removeSubrange(...end)
                    DispatchQueue.main.async { self?.receive(row) }
                }
            }
            process.waitUntilExit()
            DispatchQueue.main.async { self?.finished(success: process.terminationStatus == 0) }
        }
    }

    private func receive(_ row: Data) {
        guard let json = try? JSONSerialization.jsonObject(with: row) as? [String: Any] else { return }
        if json["mode"] as? String == "error" {
            pendingError = json["status"] as? String
            return
        }
        guard let book = try? JSONDecoder().decode(Portfolio.self, from: row) else { return }
        payload = json
        portfolio = book
        if book.mode == "run" {
            guard phase != .stopping else { return }
            if !defaults.bool(forKey: "resumeOnLaunch") {
                defaults.set(true, forKey: "resumeOnLaunch")
            }
            restoring = true
            change(.running, book.status)
        } else {
            finalPhase = book.mode == "ended" ? .ended : .paused
        }
    }

    private func finished(success: Bool) {
        child = nil
        try? input?.close()
        input = nil
        if requestedRun && !quitting && phase != .stopping && pendingError == nil && finalPhase != .ended {
            recover()
        } else if success, let finalPhase, let book = portfolio {
            if finalPhase == .ended { defaults.set(false, forKey: "resumeOnLaunch") }
            change(finalPhase, book.status)
        } else {
            change(.error, pendingError ?? "모의 운용이 중단됐습니다. 장부와 앱 설치 상태를 확인하세요.")
        }
        if quitting { onQuit() }
    }
}
