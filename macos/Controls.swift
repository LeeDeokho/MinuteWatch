import AppKit
import UserNotifications

enum PaperSettings {
    static let root = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/MinuteWatch/Paper", isDirectory: true)
    static let file = root.appendingPathComponent("limits.json")
    static let standard = ["KR": 6, "US": 6]
    static let reserveFile = root.appendingPathComponent("reserve-percent")

    static func reserve() -> Int? {
        guard FileManager.default.fileExists(atPath: reserveFile.path) else { return 10 }
        guard let raw = try? String(contentsOf: reserveFile, encoding: .ascii).trimmingCharacters(in: .whitespacesAndNewlines),
              let n = Int(raw), (0...100).contains(n), String(n) == raw else { return nil }
        return n
    }

    static func setReserve(_ percent: Int) throws {
        guard (0...100).contains(percent) else { return }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        try String(percent).write(to: reserveFile, atomically: true, encoding: .ascii)
    }

    static func read() -> [String: Int]? {
        if !FileManager.default.fileExists(atPath: file.path) { return standard }
        guard let raw = try? Data(contentsOf: file),
              let values = try? JSONDecoder().decode([String: Int].self, from: raw),
              Set(values.keys) == Set(standard.keys),
              values.values.allSatisfy({ (0...6).contains($0) }) else { return nil }
        return values
    }

    static func write(_ market: String, limit: Int) throws {
        var values = read() ?? ["KR": 0, "US": 0]
        values[market] = limit
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true,
                                               attributes: [.posixPermissions: 0o700])
        try JSONEncoder().encode(values).write(to: file, options: .atomic)
    }
}

// A fresh app launch sets a cursor without replaying historical notifications.
final class Alerts: NSObject, UNUserNotificationCenterDelegate {
    let telegram = Telegram()
    private var wasRunning = false
    private let center = UNUserNotificationCenter.current()
    private var cursors: [String:Int] = [:]
    private var warned = Set<String>()
    private var enabled = false
    private var blocked = false
    private let item = NSMenuItem()
    private let preference = "mutePaperNotifications"

    func install(_ menu: NSMenu) {
        item.target = self
        item.action = #selector(toggle)
        item.title = "체결 · 오류 알림"
        menu.addItem(item)
        telegram.install(menu)
        center.delegate = self
        refresh(ask: true)
    }

    func refresh(ask: Bool = false) {
        let muted = UserDefaults.standard.bool(forKey: preference)
        center.getNotificationSettings { [weak self] settings in
            guard let self else { return }
            if ask && !muted && settings.authorizationStatus == .notDetermined {
                self.center.requestAuthorization(options: [.alert]) { _, _ in self.refresh() }
                return
            }
            DispatchQueue.main.async {
                self.enabled = !muted && [.authorized, .provisional].contains(settings.authorizationStatus)
                self.blocked = settings.authorizationStatus == .denied
                self.item.state = self.enabled ? .on : .off
                self.item.title = self.blocked ? "체결 · 오류 알림 허용 필요…" : "체결 · 오류 알림"
            }
        }
    }

    @objc private func toggle() {
        if blocked {
            NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension")!)
            return
        }
        UserDefaults.standard.set(enabled, forKey: preference)
        refresh(ask: true)
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list])
    }

    private func post(_ title: String, _ body: String) {
        telegram.notify(title,body)
        guard enabled else { return }
        let content = UNMutableNotificationContent()
        content.title = "MinuteWatch · " + title
        content.body = body
        center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
    }

    func update(_ engine: Engine) {
        if engine.phase == .running { wasRunning = true }
        if wasRunning && [.paused,.ended,.error].contains(engine.phase) {
            wasRunning = false
            telegram.notify("모의 운용 "+engine.phase.rawValue)
        }
        let payload = engine.payload ?? [:]
        let others = payload["comparisons"] as? [[String:Any]] ?? []
        var failureSent = false
        for book in [payload] + others {
            guard let events = book["events"] as? [[String:Any]] else { continue }
            let key = book["id"] as? String ?? "main"
            if let cursor = cursors[key], cursor <= events.count {
                for e in events.dropFirst(cursor) {
                    guard let kind = e["kind"] as? String else { continue }
                    let reason = e["reason"] as? String ?? ""
                    if kind == "조사 실패" && !failureSent {
                        failureSent = true
                        post("GPT 조사 실패", reason)
                    } else if ["매수", "매도"].contains(kind), let symbol = e["symbol"] as? String,
                              let quantity = e["qty"] as? Int, let px = e["px"] as? String {
                        let unit = (e["market"] as? String) == "US" ? "달러" : "원"
                        let profit = (e["net"] as? Int).map { " · 순손익 \($0.formatted())원" } ?? ""
                        let label = e["strategyLabel"] as? String ?? "기본 전략 v1.0"
                        post("모의 \(kind) 체결", "\(label) · \(symbol) \(quantity)주 · 주당 \(px)\(unit)\(profit)")
                    }
                }
            }
            cursors[key] = events.count
        }
        var issues = Set<String>()
        if [.error, .delayed, .recovering].contains(engine.phase) { issues.insert(engine.message) }
        if engine.phase == .running {
            if let guardState = engine.portfolio?.protection, !guardState.reason.isEmpty,
               guardState.retry > 0 || guardState.reason.contains("이하") || guardState.threshold == nil {
                issues.insert("GPT 조사 보류 · " + guardState.reason)
            }
            for text in ["시세·환율 확인 실패", "시장 개장 여부 미확인", "주식 분할 감지",
                         "환율 지연", "한도 설정 오류", "조회 실패 HTTP", "종목 유형·거래소·통화 불일치"]
                where engine.message.contains(text) { issues.insert(text) }
            if payload["reportError"] as? Bool == true { issues.insert("일일 보고서 저장 실패") }
            if payload["trackingWarning"] as? Bool == true { issues.insert("시장 비교 기록 저장 실패") }
            if let errors = payload["comparisonErrors"] as? [String:String], !errors.isEmpty {
                issues.insert("비교 장부 확인 필요 · GPT 조사 보류")
            }
        }
        for issue in issues.subtracting(warned) { post("모의 운용 확인 필요", issue) }
        warned = issues
    }
}
