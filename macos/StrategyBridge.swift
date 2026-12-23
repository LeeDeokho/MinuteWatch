import Foundation
import WebKit

/// The local page may edit strategies or run an isolated historical simulation.
/// Neither helper receives the worker pipe or broker credentials.
final class StrategyBridge: NSObject, WKScriptMessageHandlerWithReply {
    private let resources: URL
    private let home: URL
    private let simulation = DispatchQueue(label: "kr.minutewatch.paper.backtest", qos: .userInitiated)
    private let queue = DispatchQueue(label: "kr.minutewatch.paper.strategies", qos: .userInitiated)

    init(resources: URL, home: URL = FileManager.default.homeDirectoryForCurrentUser) {
        self.resources = resources
        self.home = home
    }

    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.frameInfo.isMainFrame, message.webView?.url?.absoluteString == "about:blank",
              let request = message.body as? [String: Any],
              let bytes = try? JSONSerialization.data(withJSONObject: request),
              bytes.count <= 32768 else {
            replyHandler(nil, "잘못된 전략 요청입니다.")
            return
        }
        let testing = request["action"] as? String == "backtest"
        (testing ? simulation : queue).async { [self] in
            let result = execute(bytes, script: testing ? "paper_backtest.py" : "paper_strategy.py")
            DispatchQueue.main.async {
                if let result { replyHandler(result, nil) }
                else { replyHandler(nil, "전략 저장소에 연결하지 못했습니다.") }
            }
        }
    }

    private func execute(_ request: Data, script: String) -> [String: Any]? {
        let task = Process()
        task.executableURL = resources.appendingPathComponent("runtime/bin/python3")
        task.arguments = ["-I","-B",resources.appendingPathComponent(script).path]
        task.environment = ["HOME":home.path, "LANG":"en_US.UTF-8", "PATH":"/usr/bin:/bin"]
        let input = Pipe(), output = Pipe()
        task.standardInput = input
        task.standardOutput = output
        task.standardError = FileHandle.nullDevice
        do {
            try task.run()
            let writer = input.fileHandleForWriting
            _ = fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1)
            try writer.write(contentsOf: request)
            try writer.close()
            let reply = output.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            guard task.terminationStatus == 0 else { return nil }
            return try JSONSerialization.jsonObject(with: reply) as? [String: Any]
        } catch {
            try? input.fileHandleForWriting.close()
            return nil
        }
    }
}
