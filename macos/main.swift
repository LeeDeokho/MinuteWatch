import AppKit
import ServiceManagement
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let engine = Engine(resources: Bundle.main.resourceURL!)
    private let login = SMAppService.mainApp
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let header = NSMenuItem()
    private let toggleItem = NSMenuItem()
    private let loginItem = NSMenuItem()
    private let alerts = Alerts()
    private let limitItem = NSMenuItem()
    private let reserveItem = NSMenuItem()
    private var dashboard: Dashboard?
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        menu.delegate = self
        menu.autoenablesItems = false
        menu.addItem(header)
        menu.addItem(.separator())
        add(NSMenuItem(), "대시보드 열기", "macwindow", #selector(showDashboard), key: "o")
        add(NSMenuItem(), "일일 보고서 폴더 열기", "folder", #selector(openReports))
        add(toggleItem, "", "play", #selector(toggle))
        menu.addItem(.separator())
        limitItem.title = "하루 GPT 조사 한도"
        menu.addItem(limitItem)
        menu.addItem(reserveItem)
        updateLimits()
        alerts.install(menu)
        add(loginItem, "로그인 시 자동 실행", nil, #selector(toggleLogin))
        add(NSMenuItem(), "ChatGPT 사용량 보기…", "arrow.up.right.square", #selector(openUsage))
        menu.addItem(.separator())
        add(NSMenuItem(), "MinuteWatch 종료", "power", #selector(quit), key: "q")
        item.menu = menu
        item.button?.imagePosition = .imageLeading
        item.button?.font = .menuBarFont(ofSize: 12)
        item.button?.setAccessibilityLabel("MinuteWatch 모의 운용")
        installMainMenu()
        let firstLaunch = !UserDefaults.standard.bool(forKey: "configuredLogin")
        if firstLaunch {
            UserDefaults.standard.set(true, forKey: "configuredLogin")
            if login.status == .notRegistered || login.status == .notFound { toggleLogin() }
        }
        updateLogin()
        engine.onChange = { [weak self] in self?.update() }
        engine.onQuit = { NSApp.reply(toApplicationShouldTerminate: true) }
        engine.start(hostRecovered: CommandLine.arguments.contains("--recovered-host"))
        timer = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in
            self?.engine.refresh()
        }
        if CommandLine.arguments.contains("--show-dashboard") { showDashboard() }
    }

    private func installMainMenu() {
        let main = NSMenu()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "창 닫기", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        appMenu.addItem(withTitle: "MinuteWatch 종료", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let appItem = NSMenuItem()
        appItem.submenu = appMenu
        main.addItem(appItem)
        let edit = NSMenu(title: "편집")
        edit.addItem(withTitle: "복사", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "오려두기", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "붙여넣기", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "전체 선택", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let editItem = NSMenuItem()
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }

    private func add(_ row: NSMenuItem, _ title: String, _ image: String?, _ action: Selector, key: String = "") {
        row.title = title
        row.target = self
        row.action = action
        row.keyEquivalent = key
        row.image = image.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: nil) }
        menu.addItem(row)
    }

    private func update() {
        let phase = engine.phase
        item.button?.title = " " + phase.rawValue
        item.button?.image = NSImage(systemSymbolName: phase.symbol, accessibilityDescription: nil)
        item.button?.toolTip = "MinuteWatch · \(phase.rawValue)\n\(engine.message)"
        let summary = NSHostingView(rootView: MenuSummary(phase: phase, detail: engine.message, book: engine.portfolio,
                                                        limits: PaperSettings.read() ?? [:]))
        summary.frame.size = summary.fittingSize
        header.view = summary
        toggleItem.title = phase.action
        toggleItem.isHidden = phase == .ended
        toggleItem.isEnabled = phase.canToggle
        toggleItem.image = NSImage(systemSymbolName: phase.canPause ? "pause.fill" : "play.fill", accessibilityDescription: nil)
        toggleItem.toolTip = phase.canPause ? "시세 확인과 GPT 조사를 중단합니다." :
            "운용 중 GPT 조사는 ChatGPT 구독 사용량을 씁니다. 한국·미국 각 하루 최대 6회"
        alerts.update(engine)
        dashboard?.update()
    }

    func menuWillOpen(_ menu: NSMenu) {
        updateLogin()
        updateLimits()
        alerts.refresh()
        engine.refresh()
    }

    private func updateLimits() {
        let limits = PaperSettings.read()
        let options = NSMenu()
        for (market, name) in [("KR", "한국"), ("US", "미국")] {
            let value = limits?[market].map { "\($0)회" } ?? "설정 확인 필요"
            let header = options.addItem(withTitle: name + " · " + value, action: nil, keyEquivalent: "")
            let choices = NSMenu()
            for n in 0...6 {
                let option = choices.addItem(withTitle: n == 0 ? "0회 · GPT 조사 끄기" : "\(n)회",
                                             action: #selector(changeLimit(_:)), keyEquivalent: "")
                option.tag = n
                option.target = self
                option.representedObject = market
                option.state = limits?[market] == n ? .on : .off
            }
            header.submenu = choices
        }
        limitItem.submenu = options
        let reserve = PaperSettings.reserve()
        reserveItem.title = "구독 잔여량 보호 · " + (reserve.map { "\($0)%" } ?? "설정 확인 필요")
        let values = NSMenu()
        let description = values.addItem(withTitle: "잔여량이 기준 이하면 새 GPT 조사 보류", action: nil, keyEquivalent: "")
        description.isEnabled = false
        values.addItem(.separator())
        for n in [5, 10, 15, 20, 25, 30, 40, 50, 75] {
            let option = values.addItem(withTitle: n == 10 ? "10% (기본)" : "\(n)%",
                                        action: #selector(changeReserve(_:)), keyEquivalent: "")
            option.tag = n
            option.target = self
            option.state = reserve == n ? .on : .off
        }
        let custom = values.addItem(withTitle: "직접 입력…", action: #selector(changeReserve(_:)), keyEquivalent: "")
        custom.tag = -1
        custom.target = self
        reserveItem.submenu = values
    }

    @objc private func changeReserve(_ sender: NSMenuItem) {
        var n = sender.tag
        if n < 0 {
            let prompt = NSAlert()
            prompt.messageText = "구독 잔여량 보호 기준 (%)"
            prompt.informativeText = "0~100 사이의 정수를 입력하세요. 기준 이하에서는 새 조사만 보류하고 시세 감시는 계속합니다."
            let field = NSTextField(string: String(PaperSettings.reserve() ?? 10))
            field.frame = NSRect(x: 0, y: 0, width: 225, height: 24)
            prompt.accessoryView = field
            prompt.addButton(withTitle: "적용")
            prompt.addButton(withTitle: "취소")
            prompt.window.initialFirstResponder = field
            guard prompt.runModal() == .alertFirstButtonReturn else { return }
            guard let percent = Int(field.stringValue), (0...100).contains(percent) else {
                let alert = NSAlert()
                alert.messageText = "0~100 사이의 정수만 지정할 수 있습니다. 기존 기준을 유지합니다."
                alert.runModal()
                return
            }
            n = percent
        }
        do {
            try PaperSettings.setReserve(n)
            updateLimits()
            update()
        } catch { NSAlert(error: error).runModal() }
    }

    @objc private func changeLimit(_ sender: NSMenuItem) {
        guard let market = sender.representedObject as? String else { return }
        do {
            try PaperSettings.write(market, limit: sender.tag)
            update()
        } catch { NSAlert(error: error).runModal() }
    }

    @objc private func openReports() {
        let folder = PaperSettings.root.appendingPathComponent("Reports")
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                                   attributes: [.posixPermissions: 0o700])
            NSWorkspace.shared.open(folder)
        } catch { NSAlert(error: error).runModal() }
    }

    private func updateLogin() {
        let status = login.status
        loginItem.state = status == .enabled ? .on : .off
        loginItem.title = status == .requiresApproval ? "로그인 항목 승인 필요…" : "로그인 시 자동 실행"
    }

    @objc private func toggleLogin() {
        do {
            switch login.status {
            case .enabled: try login.unregister()
            case .requiresApproval: SMAppService.openSystemSettingsLoginItems()
            default: try login.register()
            }
        } catch {
            let alert = NSAlert()
            alert.messageText = "로그인 시 자동 실행을 변경하지 못했습니다."
            alert.informativeText = error.localizedDescription
            alert.addButton(withTitle: "로그인 항목 열기")
            alert.addButton(withTitle: "닫기")
            if alert.runModal() == .alertFirstButtonReturn { SMAppService.openSystemSettingsLoginItems() }
        }
        updateLogin()
    }

    @objc private func toggle() { engine.toggle() }
    @objc private func showDashboard() {
        if dashboard == nil { dashboard = Dashboard(engine: engine, menu: menu) }
        dashboard?.show()
    }
    @objc private func openUsage() {
        NSWorkspace.shared.open(URL(string: "https://chatgpt.com/codex/settings/usage")!)
    }
    @objc private func quit() { NSApp.terminate(nil) }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showDashboard()
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        engine.prepareToQuit() ? .terminateNow : .terminateLater
    }
}

if CommandLine.arguments.contains("--login-status") {
    let status = SMAppService.mainApp.status
    print(status == .enabled ? "enabled" : "inactive (\(status.rawValue))")
    exit(status == .enabled ? 0 : 1)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.setActivationPolicy(.accessory)
app.delegate = delegate
app.run()
