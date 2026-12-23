import AppKit
import Security

/// Opt-in, fixed Telegram endpoint. Never put bot secrets into WebKit, defaults, process arguments or logs.
final class Telegram: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    struct Destination: Codable {
        let token: String
        let chat: String
        var valid: Bool {
            token.range(of: #"^[0-9]{5,16}:[A-Za-z0-9_-]{25,95}$"#, options: .regularExpression) != nil &&
            chat.range(of: #"^[1-9][0-9]{3,15}$"#, options: .regularExpression) != nil
        }
    }
    private let item = NSMenuItem()
    private let preference = "telegramPaperEnabled"
    private var enabled: Bool {
        get { UserDefaults.standard.bool(forKey: preference) }
        set { UserDefaults.standard.set(newValue, forKey: preference) }
    }
    private var query: [String:Any] {
        [kSecClass as String:kSecClassGenericPassword,
         kSecAttrService as String:"kr.minutewatch.paper.telegram", kSecAttrAccount as String:"paper-alerts"]
    }
    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.timeoutIntervalForResource = 12
        return URLSession(configuration: config, delegate: self, delegateQueue: nil)
    }()
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }

    private func save(_ destination: Destination) -> Bool {
        guard let bytes = try? JSONEncoder().encode(destination) else { return false }
        let values = [kSecValueData as String:bytes as Any,
                      kSecAttrAccessible as String:kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly as Any]
        let status = SecItemUpdate(query as CFDictionary, values as CFDictionary)
        if status == errSecItemNotFound {
            return SecItemAdd(query.merging(values) { _, b in b } as CFDictionary,nil) == errSecSuccess
        }
        return status == errSecSuccess
    }

    private func load() -> Destination? {
        var request = query
        request[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(request as CFDictionary,&result) == errSecSuccess,
              let bytes = result as? Data else { return nil }
        return try? JSONDecoder().decode(Destination.self,from:bytes)
    }
    func install(_ menu: NSMenu) {
        item.target = self
        item.action = #selector(configure)
        menu.addItem(item)
        refresh()
    }
    private func refresh(_ problem: Bool = false) {
        item.state = enabled ? .on : .off
        item.title = problem ? "텔레그램 전송 확인 필요…" : "텔레그램 알림…"
    }
    private func deliver(_ destination: Destination, text: String, completion: @escaping (Bool)->Void) {
        guard destination.valid,
              let endpoint = URL(string:"https://api.telegram.org/bot\(destination.token)/sendMessage") else {
            completion(false)
            return
        }
        var request = URLRequest(url:endpoint)
        request.httpMethod = "POST"
        request.setValue("application/json",forHTTPHeaderField:"Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject:[
            "chat_id":destination.chat, "text":text, "protect_content":true])
        session.dataTask(with:request) { data,response,_ in
            let json = data.flatMap { try? JSONSerialization.jsonObject(with:$0) as? [String:Any] }
            let success = (response as? HTTPURLResponse)?.statusCode == 200 && json?["ok"] as? Bool == true
            DispatchQueue.main.async { completion(success) }
        }.resume()
    }
    func notify(_ title: String, _ body: String = "") {
        guard enabled else { return }
        guard let destination = load() else { refresh(true); return }
        // Only virtual fill details are sent. Error messages omit account data and raw text.
        let detail = title.hasSuffix("체결") ? "\n"+body : ""
        deliver(destination,text:"MinuteWatch · 모의투자\n"+title+detail) { [weak self] ok in
            self?.refresh(!ok)
        }
    }
    @objc private func configure() {
        NSApp.activate(ignoringOtherApps:true)
        let alert = NSAlert()
        alert.messageText = "텔레그램으로 모의투자 알림 받기"
        alert.informativeText = "BotFather에서 만든 봇과 개인 채팅을 시작하세요. 모의 체결 내역, 조사 실패, 장애와 운용 중단 알림을 이 채팅으로 보냅니다. 토큰과 채팅 ID는 이 Mac의 키체인에 저장합니다."
        let token = NSSecureTextField(frame:NSRect(x:0,y:38,width:344,height:26))
        token.placeholderString = "봇 토큰"
        let chat = NSTextField(frame:NSRect(x:0,y:3,width:344,height:26))
        chat.placeholderString = "내 개인 채팅 ID (양의 정수)"
        let form = NSView(frame:NSRect(x:0,y:0,width:344,height:70))
        form.addSubview(token)
        form.addSubview(chat)
        alert.accessoryView = form
        alert.addButton(withTitle:"테스트 발송 후 켜기")
        alert.addButton(withTitle:"취소")
        alert.addButton(withTitle:"끄고 연결 정보 삭제")
        let action = alert.runModal()
        if action == .alertThirdButtonReturn {
            enabled = false
            let status = SecItemDelete(query as CFDictionary)
            refresh()
            if status != errSecSuccess && status != errSecItemNotFound {
                inform("알림을 껐습니다. 키체인 항목을 삭제하지 못했습니다.")
            }
            return
        }
        guard action == .alertFirstButtonReturn else { return }
        let user = Destination(token:token.stringValue.trimmingCharacters(in:.whitespacesAndNewlines),
                               chat:chat.stringValue.trimmingCharacters(in:.whitespacesAndNewlines))
        item.isEnabled = false
        deliver(user,text:"MinuteWatch 모의투자 알림 연결 테스트입니다.") { [self] ok in
            item.isEnabled = true
            guard ok else { inform("테스트 실패 · 봇 토큰과 개인 채팅 ID를 확인하세요."); return }
            guard save(user) else { inform("키체인에 저장하지 못했습니다. 기존 설정을 유지합니다."); return }
            enabled = true
            refresh()
            inform("텔레그램 모의투자 알림을 켰습니다.")
        }
    }
    private func inform(_ text: String) {
        let alert = NSAlert()
        alert.messageText = text
        alert.runModal()
    }
}
