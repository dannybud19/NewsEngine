// The engine's own page /ui/pill.html at the MacBook notch. Build and start: `make notch`.
//
// NEVER RUN ON A MAC. Written on Linux, type-checked there against stand-ins for AppKit.
//
// Ideas from MIT projects, no code copied:
// - github.com/zeapsu/FocusIsland (IslandWindowController.swift): clicks pass through unless the
//   pointer is on the drawn shape; a mouse monitor plus a timer; is there a menu bar?
// - github.com/wxtsky/CodeIsland (PanelWindowController.swift): `constrainFrameRect`, a second
//   look after a screen change, the full-screen check
// - github.com/MrKai77/DynamicNotchKit (DynamicNotchPanel.swift): the panel
// - github.com/AGIHunt/blurt (IslandLayout.swift): a notch or a small camera hole?
// - github.com/hazat/glimpse (glimpse.swift): a transparent web view, built with swiftc alone

import AppKit
import IOKit.pwr_mgt
import WebKit

final class NotchPanel: NSPanel {
    let quickMenu = NSMenu()

    // Never the keyboard: he keeps typing where he was.
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    // macOS would push the window below the menu bar after a wake or a screen change.
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect {
        frameRect
    }

    override func sendEvent(_ event: NSEvent) {
        let controlClick = event.type == .leftMouseDown && event.modifierFlags.contains(.control)
        if event.type == .rightMouseDown || controlClick {
            quickMenu.popUp(positioning: nil, at: NSEvent.mouseLocation, in: nil)
        } else {
            super.sendEvent(event)
        }
    }
}

final class PillWebView: WKWebView {
    // The first click counts, although this is never the active window.
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@MainActor
final class Notch: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let site: String  // http://127.0.0.1:8787, and nothing else is ever loaded
    let panel = NotchPanel(
        contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered,
        defer: false)
    let web = PillWebView(frame: .zero, configuration: WKWebViewConfiguration())
    var place = Layout()
    var shape = NSRect.zero  // what the page shows, in its own coordinates
    var ready = false  // the page is loaded
    var retryIn = 5.0
    var hiddenUntil = Date.distantPast
    var filmIsOn = false
    var inside = false  // the pointer is on the shape
    var lastPointer = NSPoint.zero
    var pointerTimer: Timer?
    var kept: [Any] = []  // the mouse monitors and the activity, for as long as the app runs

    override init() {
        let port = Bundle.main.object(forInfoDictionaryKey: "NewsEnginePort") as? Int ?? 8787
        site = "http://127.0.0.1:\(port)"
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let file = Bundle.main.url(forResource: "bridge", withExtension: "js"),
            let bridge = try? String(contentsOf: file, encoding: .utf8),
            web.responds(to: Selector(("_setDrawsBackground:")))
        else {
            // Without that setting the window would be a white sheet over the screen.
            log("cannot start: bridge.js is missing, or this macOS has no transparent web view")
            exit(0)  // 0: macOS does not start it again
        }
        let scripts = web.configuration.userContentController
        scripts.add(self, name: "ne")
        scripts.addUserScript(
            WKUserScript(source: bridge, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")

        panel.contentView = web
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.hidesOnDeactivate = false
        panel.ignoresMouseEvents = true
        panel.level = .statusBar  // above the menu bar
        panel.collectionBehavior = [
            .canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle,
        ]
        // Keeps it out of older screen recorders only. Newer ones are reported to show it anyway,
        // and we found no public call that tells when the screen is shared: "Hide for 1 hour".
        panel.sharingType = .none

        for (title, action) in [
            ("Open NewsEngine", #selector(openTerminal)),
            ("Hide for 1 hour", #selector(hideForAnHour)),
            ("Quit until next login", #selector(quit)),
        ] {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            panel.quickMenu.addItem(item)
        }
        watch()
        screensChanged()
    }

    /// Everything that can move, show or hide the pill. No timer runs while nothing happens.
    func watch() {
        NotificationCenter.default.addObserver(
            self, selector: #selector(screensChanged),
            name: NSApplication.didChangeScreenParametersNotification, object: nil)
        for (name, action) in [
            (NSWorkspace.didWakeNotification, #selector(woke)),
            (NSWorkspace.activeSpaceDidChangeNotification, #selector(appChanged)),
            (NSWorkspace.didActivateApplicationNotification, #selector(appChanged)),
        ] {
            NSWorkspace.shared.notificationCenter.addObserver(
                self, selector: action, name: name, object: nil)
        }
        // These need no permission. They see what goes to other apps: all but the shape itself.
        let moved = NSEvent.addGlobalMonitorForEvents(matching: [.mouseMoved]) { [weak self] _ in
            self?.followPointer()
        }
        let clicked = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown]) { [weak self] _ in
            self?.run("neNotch.outside()")
        }
        // macOS may slow down a program without an active window (App Nap), and then an alert
        // would come late. The Mac still goes to sleep as usual.
        let awake = ProcessInfo.processInfo.beginActivity(
            options: .userInitiatedAllowingIdleSystemSleep, reason: "Shows alerts as they come")
        kept = [moved as Any, clicked as Any, awake]
    }

    // MARK: place

    /// The built-in screen when it is on, else the one with the menu bar.
    var screen: NSScreen? {
        let all = NSScreen.screens
        let key = NSDeviceDescriptionKey("NSScreenNumber")
        let builtIn = all.first { screen in
            guard let id = screen.deviceDescription[key] as? NSNumber else { return false }
            return CGDisplayIsBuiltin(id.uint32Value) != 0
        }
        return builtIn ?? all.first
    }

    @objc func screensChanged() {
        measure()
        perform(#selector(measure), with: nil, afterDelay: 0.6)  // macOS may not be done yet
    }

    @objc func measure() {
        guard let screen = screen else { return }  // every screen is off
        var gap: CGFloat = 0
        if let left = screen.auxiliaryTopLeftArea, let right = screen.auxiliaryTopRightArea {
            gap = right.minX - left.maxX
        }
        let new = layout(
            screen: screen.frame, visible: screen.visibleFrame,
            unsafeTop: screen.safeAreaInsets.top, gap: gap)
        if panel.frame != new.window { panel.setFrame(new.window, display: true) }
        guard new != place else { return }
        let otherPage = place == Layout() || (new.camera == .zero) != (place.camera == .zero)
        place = new
        log("screen \(screen.frame.size), camera area \(new.camera), window \(new.window)")
        if otherPage { loadPage() } else { sendSize() }
        followPointer()
    }

    func sendSize() {
        guard place.camera != .zero else { return }
        run("neNotch.size(\(place.camera.width), \(place.camera.height))")
    }

    // MARK: page

    @objc func loadPage() {
        NSObject.cancelPreviousPerformRequests(
            withTarget: self, selector: #selector(loadPage), object: nil)
        let query = place.camera == .zero ? "?notch=0" : ""
        guard let url = URL(string: "\(site)/ui/pill.html\(query)") else { return }
        ready = false
        shape = .zero
        show()
        web.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    /// The engine is not there (yet): stay invisible and ask again, at most once a minute.
    func tryLater(_ reason: String) {
        if retryIn == 5 { log("no page: \(reason)") }  // once, not every minute
        ready = false
        show()
        perform(#selector(loadPage), with: nil, afterDelay: retryIn)
        retryIn = min(retryIn * 2, 60)
    }

    func run(_ script: String) {
        if ready { web.evaluateJavaScript(script, completionHandler: nil) }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        ready = true
        retryIn = 5
        log("page loaded")
        sendSize()
        show()
    }

    func webView(
        _ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        let code = (error as NSError).code  // -1004: no engine, -1022: macOS blocks plain http
        if code != NSURLErrorCancelled { tryLater("error \(code)") }  // else a newer load runs
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        tryLater("it crashed")
    }

    // The names in @objc keep these two working if Apple changes the Swift form of the handler.
    @objc(webView:decidePolicyForNavigationAction:decisionHandler:)
    func webView(
        _ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        let isPill = url.absoluteString.hasPrefix("\(site)/ui/pill.html")
        let ours = isPill && action.targetFrame?.isMainFrame == true
        decisionHandler(ours ? .allow : .cancel)
        // A news link in the digest goes to his browser.
        if !ours, action.navigationType == .linkActivated, ["http", "https"].contains(url.scheme) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc(webView:decidePolicyForNavigationResponse:decisionHandler:)
    func webView(
        _ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        // Never show an error page. A cancelled answer counts as a failed load.
        let status = (response.response as? HTTPURLResponse)?.statusCode
        decisionHandler(status == 200 ? .allow : .cancel)
    }

    func userContentController(
        _ userContentController: WKUserContentController, didReceive message: WKScriptMessage
    ) {
        guard let body = message.body as? [String: Any] else { return }
        if let r = body["rect"] as? [Double], r.count == 4 {
            shape = NSRect(x: r[0], y: r[1], width: r[2], height: r[3])
            followPointer()
        }
        if let path = body["open"] as? String, path.hasPrefix("/ui/") { open(path) }
    }

    func open(_ path: String) {
        if let url = URL(string: site + path) { NSWorkspace.shared.open(url) }
    }

    // MARK: pointer

    /// Clicks reach the page only while the pointer is on the shape. The page also learns about
    /// the pointer from here, because WebKit follows it by itself in the active window only.
    @objc func followPointer() {
        let now = NSEvent.mouseLocation
        let on = panel.isVisible && NSMouseInRect(now, onScreen(shape, in: panel.frame), false)
        if on != inside || (on && now != lastPointer) {
            lastPointer = now
            let spot = NSPoint(x: now.x - panel.frame.minX, y: now.y - panel.frame.minY)
            if let move = NSEvent.mouseEvent(
                with: .mouseMoved, location: spot, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: panel.windowNumber,
                context: nil, eventNumber: 0, clickCount: 0, pressure: 0)
            {
                web.mouseMoved(with: move)
            }
        }
        guard on != inside else { return }
        inside = on
        panel.ignoresMouseEvents = !on
        // On the shape the monitor can miss the way out, so look 10 times a second until then.
        pointerTimer?.invalidate()
        pointerTimer = nil
        if on {
            pointerTimer = Timer.scheduledTimer(
                timeInterval: 0.1, target: self, selector: #selector(followPointer), userInfo: nil,
                repeats: true)
        }
    }

    // MARK: shown or hidden

    @objc func show() {
        if ready && !filmIsOn && Date() >= hiddenUntil {
            if !panel.isVisible { panel.orderFrontRegardless() }
        } else {
            panel.orderOut(nil)
        }
        followPointer()
    }

    @objc func woke() {
        screensChanged()
        appChanged()
        if !ready { loadPage() }
    }

    @objc func appChanged() {
        checkFullScreen()
        perform(#selector(checkFullScreen), with: nil, afterDelay: 1)  // after the slide to a Space
    }

    /// Hidden over a film, a game or a presentation: an app is full screen and something keeps the
    /// display awake. No alert is lost, its mark is there afterwards. Other full-screen apps get
    /// the pill as usual.
    @objc func checkFullScreen() {
        NSObject.cancelPreviousPerformRequests(
            withTarget: self, selector: #selector(checkFullScreen), object: nil)
        let full = frontAppIsFullScreen()
        filmIsOn = full && displayIsKeptAwake()
        show()
        // A film can start or stop without leaving full screen. Outside it there is no timer.
        if full { perform(#selector(checkFullScreen), with: nil, afterDelay: 5) }
    }

    func frontAppIsFullScreen() -> Bool {
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let screen = screen, let primary = NSScreen.screens.first,
            let app = NSWorkspace.shared.frontmostApplication,
            let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]]
        else { return false }
        func frames(_ key: CFString, _ value: Int) -> [CGRect] {
            list.filter { $0[key as String] as? Int == value }.compactMap {
                guard let bounds = $0[kCGWindowBounds as String] as? [String: Any] else { return nil }
                return CGRect(dictionaryRepresentation: bounds as CFDictionary)
            }
        }
        return isFullScreen(
            screen.frame, primaryTop: primary.frame.maxY,
            menuBars: frames(kCGWindowLayer, Int(CGWindowLevelForKey(.mainMenuWindow))),
            front: frames(kCGWindowOwnerPID, Int(app.processIdentifier)))
    }

    func displayIsKeptAwake() -> Bool {
        var found: Unmanaged<CFDictionary>?
        guard IOPMCopyAssertionsStatus(&found) == kIOReturnSuccess,
            let all = found?.takeRetainedValue() as? [String: Int]
        else { return false }
        return (all["PreventUserIdleDisplaySleep"] ?? 0) > 0
    }

    // MARK: menu

    @objc func openTerminal() { open("/ui/") }

    @objc func hideForAnHour() {
        hiddenUntil = Date().addingTimeInterval(3600)
        show()
        perform(#selector(show), with: nil, afterDelay: 3601)  // or at the first wake after that
    }

    @objc func quit() { NSApplication.shared.terminate(nil) }

    func log(_ text: String) {
        FileHandle.standardError.write(Data("\(Date()) \(text)\n".utf8))
    }
}

@main
struct Main {
    @MainActor static func main() {
        let app = NSApplication.shared
        let notch = Notch()
        app.delegate = notch  // does not keep it alive, this function does
        app.setActivationPolicy(.accessory)
        app.run()
        withExtendedLifetime(notch) {}
    }
}
