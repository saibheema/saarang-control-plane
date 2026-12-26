import AppKit
import WebKit

final class Desktop: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let runner = Process()
    let output = Pipe()
    let lifetime = Pipe()
    let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let window = NSWindow(
        contentRect: NSRect(x: 0, y: 0, width: 1180, height: 780),
        styleMask: [.closable, .miniaturizable, .resizable, .titled],
        backing: .buffered,
        defer: false
    )
    let web = WKWebView()
    var origin: URL?
    var token = ""
    var pending = Data()
    var quitting = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Saarang"
        window.minSize = NSSize(width: 800, height: 540)
        window.isReleasedWhenClosed = false
        window.center()
        window.contentView = web
        web.navigationDelegate = self
        web.configuration.userContentController.add(self, name: "status")
        status.button?.title = "Saarang"
        let main = NSMenu()
        let application = NSMenuItem()
        main.addItem(application)
        application.submenu = NSMenu(title: "Saarang")
        application.submenu?.addItem(withTitle: "Quit Saarang", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        NSApp.mainMenu = main
        let menu = NSMenu()
        menu.addItem(withTitle: "Open Saarang", action: #selector(showWindow), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "On", action: #selector(turnOn), keyEquivalent: "")
        menu.addItem(withTitle: "Pause intake", action: #selector(pause), keyEquivalent: "")
        menu.addItem(withTitle: "Off", action: #selector(turnOff), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Saarang", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        for item in menu.items where item.action != #selector(NSApplication.terminate(_:)) {
            item.target = self
        }
        status.menu = menu
        runner.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        if let resources = Bundle.main.resourceURL,
           FileManager.default.fileExists(atPath: resources.appendingPathComponent("saarang").path) {
            runner.currentDirectoryURL = resources
        }
        runner.arguments = ["python3", "-B", "-m", "saarang", "serve", "--desktop"]
        if CommandLine.arguments.contains("--cloud") {
            runner.arguments?.append("--cloud")
        }
        runner.standardOutput = output
        runner.standardInput = lifetime
        runner.terminationHandler = { [weak self] process in
            let code = process.terminationStatus
            DispatchQueue.main.async {
                guard let self else { return }
                if self.quitting {
                    if code != 0 {
                        let alert = NSAlert()
                        alert.messageText = "Shutdown unconfirmed"
                        alert.informativeText = "Check GitHub Actions for outstanding work. Reopen Saarang in cloud mode to reconcile the saved dispatch."
                        alert.runModal()
                    }
                    NSApp.reply(toApplicationShouldTerminate: true)
                } else {
                    self.fail("The local runner stopped.")
                }
            }
        }
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let bytes = handle.availableData
            DispatchQueue.main.async { self?.receive(bytes) }
        }
        do {
            try runner.run()
        } catch {
            fail(error.localizedDescription)
        }
    }

    func receive(_ bytes: Data) {
        guard origin == nil else { return }
        pending.append(bytes)
        guard let end = pending.firstIndex(of: 10) else { return }
        let line = String(decoding: pending[..<end], as: UTF8.self)
        guard let url = URL(string: line), url.scheme == "http", url.host == "127.0.0.1",
              let port = url.port, let secret = url.fragment else {
            fail("Invalid runner response.")
            return
        }
        origin = URL(string: "http://127.0.0.1:\(port)")
        token = secret
        web.load(URLRequest(url: url))
        showWindow()
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        let local = url?.scheme == "http" && url?.host == origin?.host && url?.port == origin?.port
        decisionHandler(local ? .allow : .cancel)
    }

    @objc func showWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc func turnOn() { power("on") }
    @objc func pause() { power("pause") }
    @objc func turnOff() { power("off") }

    func power(_ mode: String) {
        if mode == "off", let origin {
            var request = URLRequest(url: origin.appendingPathComponent("power"))
            request.httpMethod = "POST"
            request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = Data("{\"mode\":\"off\"}".utf8)
            URLSession.shared.dataTask(with: request) { [weak self] _, _, _ in
                DispatchQueue.main.async {
                    self?.web.evaluateJavaScript("request('/snapshot')")
                }
            }.resume()
            return
        }
        web.evaluateJavaScript("request('/power', {mode: '\(mode)'})") { [weak self] _, error in
            if error != nil { self?.status.button?.title = "Saarang · Check status" }
        }
    }


    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, let mode = message.body as? String,
              ["on", "off", "pause", "disconnected", "stopping"].contains(mode) else { return }
        status.button?.title = "Saarang · " + mode
    }

    func fail(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "Saarang"
        alert.informativeText = message
        alert.runModal()
        NSApp.terminate(nil)
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard runner.isRunning else { return .terminateNow }
        quitting = true
        lifetime.fileHandleForWriting.closeFile()
        return .terminateLater
    }
}

let app = NSApplication.shared
let desktop = Desktop()
app.setActivationPolicy(.regular)
app.delegate = desktop
app.run()
