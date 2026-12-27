import AppKit
import WebKit

final class Desktop: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let window = NSWindow(
        contentRect: NSRect(x: 0, y: 0, width: 1180, height: 780),
        styleMask: [.closable, .miniaturizable, .resizable, .titled],
        backing: .buffered,
        defer: false
    )
    let web = WKWebView()
    var origin: URL?

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Saarang"
        window.minSize = NSSize(width: 800, height: 540)
        window.isReleasedWhenClosed = false
        window.center()
        window.contentView = web
        web.navigationDelegate = self
        web.configuration.userContentController.add(self, name: "status")
        web.configuration.userContentController.add(self, name: "savePatch")
        status.button?.title = "Saarang"
        let main = NSMenu()
        let application = NSMenuItem()
        main.addItem(application)
        application.submenu = NSMenu(title: "Saarang")
        application.submenu?.addItem(withTitle: "Quit Saarang", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        NSApp.mainMenu = main

        let menu = NSMenu()
        menu.addItem(withTitle: "Open Saarang", action: #selector(showWindow), keyEquivalent: "")
        menu.addItem(withTitle: "Connect to factory…", action: #selector(connect), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "On", action: #selector(turnOn), keyEquivalent: "")
        menu.addItem(withTitle: "Pause intake", action: #selector(pause), keyEquivalent: "")
        menu.addItem(withTitle: "Off", action: #selector(turnOff), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Saarang", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        for item in menu.items where item.action != #selector(NSApplication.terminate(_:)) {
            item.target = self
        }
        status.menu = menu
        let configured = ProcessInfo.processInfo.environment["SAARANG_URL"]
            ?? UserDefaults.standard.string(forKey: "factoryURL")
        if let configured, let url = factoryURL(configured) {
            load(url)
        } else {
            connect()
        }
    }

    func factoryURL(_ value: String) -> URL? {
        guard let components = URLComponents(string: value.trimmingCharacters(in: .whitespacesAndNewlines)),
              let host = components.host, !host.isEmpty,
              components.scheme == "https" || (components.scheme == "http" && host == "127.0.0.1"),
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil,
              components.path.isEmpty || components.path == "/",
              (1...65535).contains(components.port ?? 443) else { return nil }
        return components.url
    }

    @objc func connect() {
        let prompt = NSAlert()
        prompt.messageText = "Connect to Saarang"
        prompt.informativeText = "Enter the factory’s HTTPS address or a local GKE port-forward."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 360, height: 24))
        field.placeholderString = "https://factory.example.com"
        field.stringValue = origin?.absoluteString ?? ""
        prompt.accessoryView = field
        prompt.addButton(withTitle: "Connect")
        prompt.addButton(withTitle: "Cancel")
        prompt.window.initialFirstResponder = field
        NSApp.activate(ignoringOtherApps: true)
        guard prompt.runModal() == .alertFirstButtonReturn else { return }
        guard let url = factoryURL(field.stringValue) else {
            showError("Use an HTTPS origin or http://127.0.0.1 with a forwarded port.")
            return
        }
        UserDefaults.standard.set(url.absoluteString, forKey: "factoryURL")
        load(url)
    }

    func load(_ url: URL) {
        web.stopLoading()
        web.isHidden = true
        origin = url
        status.button?.title = "Saarang · connecting"
        web.load(URLRequest(url: url))
        showWindow()
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        web.isHidden = !isFactory(web.url)
    }

    func isFactory(_ url: URL?) -> Bool {
        guard let origin, let url else { return false }
        let defaultPort = origin.scheme == "https" ? 443 : 80
        return url.scheme == origin.scheme && url.host?.lowercased() == origin.host?.lowercased()
            && (url.port ?? defaultPort) == (origin.port ?? defaultPort)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(isFactory(action.request.url) ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        status.button?.title = "Saarang · disconnected"
        showError("The factory is unreachable. Check the address and connection.")
    }

    @objc func showWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc func turnOn() { power("on") }
    @objc func pause() { power("pause") }
    @objc func turnOff() { power("off") }

    func power(_ mode: String) {
        guard isFactory(web.url), !web.isHidden else {
            showError("Connect to the factory before sending power commands.")
            return
        }
        web.evaluateJavaScript("request('/power', {mode: '\(mode)'})") { [weak self] _, error in
            if error != nil { self?.status.button?.title = "Saarang · Check status" }
        }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, isFactory(message.frameInfo.request.url) else { return }
        if message.name == "savePatch" {
            guard let payload = message.body as? [String: String],
                  let name = payload["name"], let patch = payload["patch"],
                  name.range(of: #"^saarang-[0-9]+-[0-9a-f]{12}\.patch$"#, options: .regularExpression) != nil,
                  patch.hasPrefix("--- a/"), patch.utf8.count <= 1024 * 1024 else {
                showError("The factory returned an invalid patch. Refresh the story and try again.")
                return
            }
            let panel = NSSavePanel()
            panel.nameFieldStringValue = name
            panel.beginSheetModal(for: window) { [weak self] response in
                guard response == .OK, let url = panel.url else { return }
                do {
                    try Data(patch.utf8).write(to: url, options: .atomic)
                } catch {
                    self?.showError("The patch could not be saved. Choose a writable folder.")
                }
            }
            return
        }
        guard message.name == "status", let mode = message.body as? String,
              ["on", "off", "pause", "disconnected", "stopping"].contains(mode) else { return }
        status.button?.title = "Saarang · " + mode
    }

    func showError(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "Saarang"
        alert.informativeText = message
        alert.runModal()
    }
}

let app = NSApplication.shared
let desktop = Desktop()
app.setActivationPolicy(.regular)
app.delegate = desktop
app.run()
