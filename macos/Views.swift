import AppKit
import SwiftUI
import WebKit

extension Phase {
    var color: Color {
        switch self {
        case .running: return Color(nsColor: .systemGreen)
        case .error, .delayed, .recovering: return .orange
        case .paused: return .secondary
        default: return .teal
        }
    }
}

struct MenuSummary: View {
    let phase: Phase
    let detail: String
    let book: Portfolio?
    let limits: [String: Int]

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text("MinuteWatch").font(.system(size: 15, weight: .bold))
                Spacer()
                HStack(spacing: 5) {
                    Circle().fill(phase.color).frame(width: 7, height: 7)
                    Text(phase.rawValue).font(.system(size: 12, weight: .semibold))
                }
                .padding(.horizontal, 9).padding(.vertical, 4)
                .background(phase.color.opacity(0.13), in: Capsule())
            }
            if let book {
                VStack(alignment: .leading, spacing: 5) {
                    Text((book.activeBooks ?? 1)>1 ? "주 장부 평가자산 · 총 \(book.activeBooks ?? 1)개 장부" : "모의 평가자산")
                        .font(.caption).foregroundStyle(.secondary)
                    HStack(alignment: .firstTextBaseline, spacing: 7) {
                        Text("\(book.equity.formatted())원")
                            .font(.system(size: 24, weight: .bold, design: .rounded))
                        let net = book.equity - book.seed
                        Text("\(net > 0 ? "+" : "")\(net.formatted())원")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundColor(net > 0 ? .red : net < 0 ? .blue : .secondary)
                    }
                    if let asset = book.asset {
                        Text("\(asset.name) · \(asset.qty == 0 ? "매수 대기" : "\(asset.qty)주")")
                            .lineLimit(1).truncationMode(.middle)
                    } else {
                        Text("현금 보유").foregroundStyle(.secondary)
                    }
                }.monospacedDigit()
                Divider()
                HStack {
                    Text("오늘 전체 GPT 조사").foregroundStyle(.secondary)
                    Spacer()
                    Text("한국 \(book.usage["KR"]?.count ?? 0)/\(limits["KR"] ?? 0)    미국 \(book.usage["US"]?.count ?? 0)/\(limits["US"] ?? 0)")
                        .monospacedDigit()
                }
                if phase == .running, let next = book.nextResearch {
                    Divider()
                    Text("주 장부 다음 조사 · 한국 시각").font(.caption).foregroundStyle(.secondary)
                    ForEach(["KR", "US"], id: \.self) { market in
                        HStack(alignment: .firstTextBaseline) {
                            Text(market == "KR" ? "한국" : "미국").foregroundStyle(.secondary)
                            Spacer()
                            Text(next[market] ?? "확인 중").font(.system(size: 12)).monospacedDigit()
                        }
                    }
                    if let guardState = book.protection, !guardState.reason.isEmpty {
                        Text(guardState.reason).font(.caption).foregroundColor(.orange)
                    }
                }
            }
            Text(detail).foregroundColor(phase == .error ? .orange : .secondary)
                .font(.system(size: 12)).lineLimit(4).fixedSize(horizontal: false, vertical: true)
        }
        .font(.system(size: 13))
        .padding(.horizontal, 17).padding(.top, 9).padding(.bottom, 6)
        .frame(width: 304, alignment: .leading)
    }
}

final class Dashboard: NSObject, WKNavigationDelegate, NSWindowDelegate {
    private let engine: Engine
    private let menu: NSMenu
    private let window: NSWindow
    private let web: WKWebView
    private let action = NSButton()
    private let note = NSTextField(labelWithString: "")
    private var ready = false

    init(engine: Engine, menu: NSMenu) {
        self.engine = engine
        self.menu = menu
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.addScriptMessageHandler(
            StrategyBridge(resources: Bundle.main.resourceURL!), contentWorld: .page, name: "strategies")
        config.userContentController.addUserScript(WKUserScript(
            source: "window.minuteWatchDesktop = true", injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: config)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 790),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        super.init()
        window.title = "MinuteWatch · 모의 포트폴리오"
        window.isReleasedWhenClosed = false
        window.minSize = NSSize(width: 640, height: 460)
        window.delegate = self
        let visible = NSScreen.main?.visibleFrame ?? window.frame
        window.setFrame(window.frame.intersection(NSRect(origin: .zero, size: visible.size)), display: false)
        window.center()
        window.setFrameAutosaveName("MinuteWatchPaper")
        web.navigationDelegate = self
        web.allowsLinkPreview = false
        action.bezelStyle = .rounded
        action.controlSize = .large
        action.target = self
        action.action = #selector(toggle)
        action.imagePosition = .imageLeading
        action.contentTintColor = .controlAccentColor
        action.setContentCompressionResistancePriority(.required, for: .horizontal)
        note.font = .systemFont(ofSize: 12)
        note.textColor = .secondaryLabelColor
        note.lineBreakMode = .byTruncatingTail
        let more = NSButton(image: NSImage(systemSymbolName: "ellipsis.circle", accessibilityDescription: "MinuteWatch 메뉴")!,
                            target: self, action: #selector(showMenu(_:)))
        more.bezelStyle = .rounded
        more.controlSize = .large
        more.toolTip = "MinuteWatch 메뉴"
        more.setAccessibilityLabel("MinuteWatch 메뉴")
        let root = window.contentView!
        for view in [web, action, note, more] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(view)
        }
        NSLayoutConstraint.activate([
            web.topAnchor.constraint(equalTo: root.topAnchor),
            web.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            web.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -56),
            more.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            more.centerYAnchor.constraint(equalTo: action.centerYAnchor),
            note.leadingAnchor.constraint(equalTo: more.trailingAnchor, constant: 10),
            note.trailingAnchor.constraint(lessThanOrEqualTo: action.leadingAnchor, constant: -14),
            note.centerYAnchor.constraint(equalTo: action.centerYAnchor),
            action.centerYAnchor.constraint(equalTo: root.bottomAnchor, constant: -28),
            action.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -16)
        ])
        loadPage()
    }

    private func loadPage() {
        ready = false
        guard let page = Bundle.main.url(forResource: "paper", withExtension: "html"),
              let html = try? String(contentsOf: page, encoding: .utf8) else { return }
        let editor = Bundle.main.url(forResource: "StrategyEditor", withExtension: "html")
            .flatMap { try? String(contentsOf: $0, encoding: .utf8) } ?? ""
        web.loadHTMLString(html.replacingOccurrences(of: "<!-- desktop-strategies -->", with: editor), baseURL: nil)
    }

    @objc private func toggle() { engine.toggle() }

    @objc private func showMenu(_ sender: NSButton) {
        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: sender.bounds.maxY), in: sender)
    }

    func show() {
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        update()
    }

    func update() {
        let phase = engine.phase
        action.title = phase == .ended ? "기간 종료" : phase.action
        action.image = NSImage(systemSymbolName: phase.canPause ? "pause.fill" : "play.fill", accessibilityDescription: nil)
        action.isEnabled = phase.canToggle
        let limits = PaperSettings.read()
        note.stringValue = phase == .error ? engine.message : phase == .ended ? "모의 운용이 종료되었습니다." :
            "GPT 조사는 구독 사용량을 씁니다.  하루 한도  ·  한국 \(limits?["KR"] ?? 0)회   미국 \(limits?["US"] ?? 0)회"
        note.toolTip = note.stringValue
        guard ready, window.isVisible else { return }
        var data = engine.payload ?? [:]
        data["limits"] = (limits as Any?) ?? NSNull()
        data["status"] = engine.message
        if phase != .running && phase != .paused && phase != .ended {
            data["mode"] = "error"
            data["nextResearch"] = NSNull()
        }
        web.callAsyncJavaScript("""
            if (book.events) render(book)
            else text('state', book.status)
            $('status').className = warning ? 'lost' : ''
            """, arguments: ["book": data, "warning": [.error, .delayed, .recovering].contains(phase)],
            in: nil, in: .page, completionHandler: nil)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        ready = true
        update()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { loadPage() }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if action.navigationType == .linkActivated, url.scheme == "https" {
            NSWorkspace.shared.open(url)
        }
        decisionHandler(url.absoluteString == "about:blank" ? .allow : .cancel)
    }
}
