// LagomChat for iPhone and iPad: the chat's page in the system's web view (the owner, #3684), the way the Mac app shows it.
// The app's own part is small: the start page where the chat's address is entered (the Mac app's, desktop/dist/index.html),
// the address remembered, the count of unread messages on the icon, the page's notices as notifications, the camera and the
// microphone given to the chat's page, links to other windows opened in the browser, downloads handed to the share sheet.
// From the page to the app come only the title - "(3) Name" is the badge, " [notify]{...}" after it is a notice - and, from the
// chat's own site, its list of chats (the handler lagomChats, Panes.swift).
import SwiftUI
import UserNotifications
import WebKit

@main
struct LagomChatApp: App {
    @StateObject private var chat = Chat()

    var body: some Scene {
        WindowGroup {
            ShellBox(chat: chat)                                  // the page and the parts around it: Panes.swift
                .ignoresSafeArea(.container)                          // the bars keep their room in UIKit, the keyboard's is SwiftUI's
                .background(Color(chat.under).ignoresSafeArea())      // around the page: the page's own colour, not a white strip
                .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in chat.back() }
        }
        .commands {
            // an iPad with a keyboard or a menu bar; an iPhone changes the address in Settings - LagomChat
            CommandGroup(after: .appSettings) {
                Button("Change Chat Address…") { chat.start() }.keyboardShortcut("l", modifiers: .command)
            }
        }
    }
}

/// what the app does, on the console of a debug build only
func trace(_ s: @autoclosure () -> String) {
    #if DEBUG
    print("[app] " + s()); fflush(stdout)
    #endif
}

/// the page's messages to the app, held weakly: the web view's controller keeps its handlers
final class Relay: NSObject, WKScriptMessageHandler {
    weak var to: Chat?
    init(_ c: Chat) { to = c }
    func userContentController(_ u: WKUserContentController, didReceive m: WKScriptMessage) { to?.message(m) }
}

final class Chat: NSObject, ObservableObject {
    static let key = "chat_url"                    // the name the start page keeps the address under, and Settings.bundle
    let web: WKWebView
    @Published var under = UIColor.systemBackground
    private var watch: [NSKeyValueObservation] = []
    private(set) var shown: String?                // the address the web view was last sent to
    private var onStart: String?                   // what the start page is told once it is loaded
    private var lastNotice: (at: Date, key: String)?
    private var asked = false
    private var lastBadge = 0
    private var typed = false
    private var saved: [ObjectIdentifier: URL] = [:]   // downloads on their way to the share sheet, each by its own
    /// the app shows the list of chats itself (the owner, #5227): an iPad from the start, an iPhone once it has a hinge (the Duo)
    private(set) var native = false
    private var chats: [ChatItem] = []              // the list as the page sent it last
    lazy var panes = Panes(chat: self)
    lazy var shell = Shell(chat: self)

    private var address: URL? {
        guard let s = UserDefaults.standard.string(forKey: Chat.key)?.trimmingCharacters(in: .whitespaces), !s.isEmpty,
              let u = URL(string: s.contains("://") ? s : "https://" + s), Chat.isWeb(u), u.host != nil else { return nil }
        return u
    }

    static func isWeb(_ u: URL?) -> Bool { ["http", "https"].contains(u?.scheme?.lowercased() ?? "") }

    /// a host of the remembered chat's site: its own, or another chat under the same domain (lab.lagom.game: any *.lagom.game)
    func ofChat(_ host: String?) -> Bool {
        guard let h = host?.lowercased(), let a = address?.host?.lowercased() else { return false }
        let n = a.split(separator: ".")
        let site = n.count > 2 && Int(n.last ?? "") == nil ? n.dropFirst().joined(separator: ".") : a
        return h == a || h == site || h.hasSuffix("." + site)
    }

    override init() {
        let conf = WKWebViewConfiguration()
        conf.allowsInlineMediaPlayback = true
        conf.mediaTypesRequiringUserActionForPlayback = []
        // the page knows by this mark that it is in the app: only then it puts the unread count and its notices into the title
        let ver = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? ""
        conf.userContentController.addUserScript(WKUserScript(source: "window.__acApp = 1; window.__acAppVer = \(Chat.js(ver));",
                                                              injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: conf)
        super.init()
        conf.userContentController.add(Relay(self), name: "lagomChats")
        if UIDevice.current.userInterfaceIdiom == .pad { nativeOn() }
        web.navigationDelegate = self
        web.uiDelegate = self
        web.isOpaque = false
        web.backgroundColor = .clear
        watch = [
            web.observe(\.title) { [weak self] w, _ in self?.titled(w.title ?? "") },
            web.observe(\.underPageBackgroundColor, options: [.initial]) { [weak self] w, _ in self?.under = w.underPageBackgroundColor ?? .systemBackground },
            web.observe(\.url) { [weak self] _, _ in self?.panes.followed() },
        ]
        UNUserNotificationCenter.current().delegate = self
        open()
    }

    // MARK: the list of chats and the hinge (the owner, #5227)

    /// the page's list of chats: kept, and shown where the app shows it itself
    func message(_ m: WKScriptMessage) {
        guard m.name == "lagomChats", m.frameInfo.isMainFrame, m.webView === web, ofChat(m.frameInfo.securityOrigin.host),
              let a = m.body as? [[String: Any]] else { return }
        chats = a.prefix(200).compactMap(ChatItem.init)
        trace("chats \(chats.count)")
        shell.show(chats)
    }

    /// the phone has a hinge: an iPhone Duo. Its navigation area takes the list
    func hasHinge() {
        guard !native else { return }
        nativeOn()
        web.evaluateJavaScript("window.__acNativeChats = 1; document.documentElement.classList.add('nativechats')")
        shell.show(chats)
    }

    private func nativeOn() {
        native = true
        trace("the list of chats is the app's")
        // every page after this one knows it before it paints: no rail of its own
        web.configuration.userContentController.addUserScript(WKUserScript(source: "window.__acNativeChats = 1;", injectionTime: .atDocumentStart, forMainFrameOnly: true))
    }

    /// a folder of the rail opened or closed: the page keeps that in the rail's order, shared with the web (#5270)
    func fold(_ id: String) {
        guard onChat else { return }
        trace("fold \(id)")
        web.evaluateJavaScript("window.__acFold && window.__acFold(\(Chat.js(id)))")
    }

    /// a chat of the list tapped: the page goes there, as by its own rail
    func go(_ url: String) {
        guard let u = URL(string: url), Chat.isWeb(u), ofChat(u.host) || chats.contains(where: { $0.url == url }) else { return }
        trace("go \(url)")
        if onChat { web.evaluateJavaScript("window.__acGo ? window.__acGo(\(Chat.js(url))) : (location.href = \(Chat.js(url)))") }
        else { web.load(URLRequest(url: u)) }
    }

    /// the main view shows a page of the chat's own site: only such a page is told what the app's rail does (the release
    /// audit, 2026-12-10: a page of another site the view went to got the address of the chat tapped)
    var onChat: Bool { Chat.isWeb(web.url) && ofChat(web.url?.host) }

    static func js(_ s: String) -> String {       // a string as a JavaScript literal
        let d = (try? JSONSerialization.data(withJSONObject: [s])) ?? Data("[\"\"]".utf8)
        return String(String(decoding: d, as: UTF8.self).dropFirst().dropLast())
    }

    /// the remembered chat, or the start page when there is none
    func open() {
        guard let u = address else { return start() }
        shown = u.absoluteString
        trace("open \(u.absoluteString)")
        web.load(URLRequest(url: u))
    }

    /// the start page, with the address that is remembered and, after a failure, what went wrong
    func start(error: String = "") {
        guard let page = Bundle.main.url(forResource: "index", withExtension: "html") else { return }
        shown = nil
        trace("start page\(error.isEmpty ? "" : ": " + error)")
        badge(0)
        let was = UserDefaults.standard.string(forKey: Chat.key) ?? ""
        onStart = "(u => { if (u && \(Chat.js(was))) u.value = \(Chat.js(was)); const e = document.getElementById('err'); if (e) e.textContent = \(Chat.js(error)); })(document.getElementById('u'))"
        web.loadFileURL(page, allowingReadAccessTo: page.deletingLastPathComponent())
    }

    /// the app is in front again: an address changed in Settings meanwhile is opened
    func back() {
        trace("in front; the address in Settings: \(address?.absoluteString ?? "-")")
        if let u = address, shown != nil, u.absoluteString != shown { open() }
    }

    // MARK: the title: the badge and the notices

    private func titled(_ full: String) {
        guard Chat.isWeb(web.url) else { return }
        var title = full
        if let r = title.range(of: " [notify]") {
            let json = Data(title[r.upperBound...].utf8)
            title = String(title[..<r.lowerBound])
            if let v = try? JSONSerialization.jsonObject(with: json) as? [String: Any] {
                notice(String((v["t"] as? String ?? "").prefix(240)), String((v["b"] as? String ?? "").prefix(240)))
            }
        }
        var n = 0
        if title.hasPrefix("("), let end = title.range(of: ") ") {
            let digits = title[title.index(after: title.startIndex)..<end.lowerBound]
            if (1...4).contains(digits.count), digits.allSatisfy({ $0.isASCII && $0.isNumber }) { n = Int(digits) ?? 0 }
        }
        badge(n)
    }

    private func badge(_ n: Int) {
        if n != lastBadge { lastBadge = n; trace("badge \(n)") }
        UNUserNotificationCenter.current().setBadgeCount(n) { _ in }
    }

    private func notice(_ title: String, _ body: String) {
        guard !title.isEmpty || !body.isEmpty else { return }
        // the title is set anew while the notice is in it (the badge repaints): the same notice within 2 s is that one, not another
        let key = title + "\n" + body, now = Date()
        if let l = lastNotice, now.timeIntervalSince(l.at) < 0.25 || (l.key == key && now.timeIntervalSince(l.at) < 2) { return }
        lastNotice = (now, key)
        trace("notice \(title) | \(body)")
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.sound = .default
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: c, trigger: nil))
    }

    /// asked once a chat's page is shown, not at the first start: then it is clear what the notifications are of
    private func askNotifications() {
        guard !asked else { return }
        asked = true
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .badge, .sound]) { ok, _ in trace("notifications allowed: \(ok)") }
    }

    private var top: UIViewController? {
        var c = web.window?.rootViewController
        while let p = c?.presentedViewController { c = p }
        return c
    }
}

extension Chat: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, preferences: WKWebpagePreferences,
                 decisionHandler: @escaping (WKNavigationActionPolicy, WKWebpagePreferences) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel, preferences) }
        if action.shouldPerformDownload { return decisionHandler(.download, preferences) }
        if action.targetFrame == nil {              // a link to a new window: the browser, the web view has no tabs
            trace("to the browser: \(url.absoluteString)")
            if Chat.isWeb(url) { UIApplication.shared.open(url) }
            return decisionHandler(.cancel, preferences)
        }
        if action.targetFrame?.isMainFrame == true {
            if !Chat.isWeb(url) && !url.isFileURL && !["about", "blob", "data"].contains(url.scheme ?? "") {
                UIApplication.shared.open(url)      // mailto:, tel: and the like
                return decisionHandler(.cancel, preferences)
            }
            // the start page sends the web view to the address entered: that one is remembered
            if Chat.isWeb(url), webView.url?.isFileURL == true {
                UserDefaults.standard.set(url.absoluteString, forKey: Chat.key)
                shown = url.absoluteString
                trace("remembered \(url.absoluteString)")
            }
        }
        decisionHandler(.allow, preferences)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let attached = ((response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? "").lowercased().hasPrefix("attachment")
        decisionHandler(response.isForMainFrame && (attached || !response.canShowMIMEType) ? .download : .allow)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        trace("loaded \(webView.url?.isFileURL == true ? "the start page" : webView.url?.absoluteString ?? "-")")
        if webView.url?.isFileURL == true {
            if let js = onStart { onStart = nil; webView.evaluateJavaScript(js) }
            #if DEBUG
            // a test without hands: the address is typed into the start page and its form is sent
            if let t = ProcessInfo.processInfo.environment["LAGOM_TEST_ADDRESS"], typed == false {
                typed = true
                webView.evaluateJavaScript("document.getElementById('u').value = \(Chat.js(t)); document.getElementById('f').requestSubmit()")
            }
            #endif
        } else {
            panes.pose(force: true)
            #if DEBUG
            // a test without hands: a script run in the page once it is loaded (e.g. a dialog of the first visit closed), no question
            if let js = ProcessInfo.processInfo.environment["LAGOM_TEST_JS"] { webView.evaluateJavaScript(js); return }
            #endif
            askNotifications()
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let e = error as NSError
        // a navigation that became a download, or one cut short by the next one, is not a failure
        if e.code == NSURLErrorCancelled || (e.domain == "WebKitErrorDomain" && e.code == 102) { return }
        if webView.url == nil || Chat.isWeb(webView.url) || shown != nil { start(error: e.localizedDescription) }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { open() }   // the system took the page's memory: shown again

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) { download.delegate = self }
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) { download.delegate = self }
}

extension Chat: WKUIDelegate {
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, Chat.isWeb(url) { UIApplication.shared.open(url) }
        return nil
    }

    // the camera and the microphone: the chat's own page has them once the system's question was answered; a frame of
    // another site inside it, or a site a link took the web view to, is asked about every time (audit: not whatever is shown)
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo,
                 type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        trace("camera / microphone asked by \(origin.host), main frame: \(frame.isMainFrame)")
        decisionHandler(frame.isMainFrame && origin.host == webView.url?.host && ofChat(origin.host) ? .grant : .prompt)
    }
}

extension Chat: WKDownloadDelegate {
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let name = (suggestedFilename as NSString).lastPathComponent
        let file = dir.appendingPathComponent(name.isEmpty || name == "/" ? "download" : name)
        saved[ObjectIdentifier(download)] = file
        trace("download \(file.lastPathComponent)")
        completionHandler(file)
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let file = saved.removeValue(forKey: ObjectIdentifier(download)), let from = top else { return }
        let sheet = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        sheet.popoverPresentationController?.sourceView = web                                  // an iPad shows it as a popover
        sheet.popoverPresentationController?.sourceRect = CGRect(x: web.bounds.midX, y: web.bounds.midY, width: 1, height: 1)
        sheet.completionWithItemsHandler = { _, _, _, _ in try? FileManager.default.removeItem(at: file.deletingLastPathComponent()) }
        from.present(sheet, animated: true)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        if let file = saved.removeValue(forKey: ObjectIdentifier(download)) { try? FileManager.default.removeItem(at: file.deletingLastPathComponent()) }
    }
}

extension Chat: UNUserNotificationCenterDelegate {
    // the page asks for a notice only while it is not being read; shown also when the app is in front on another screen
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }
}
