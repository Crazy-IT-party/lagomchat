// The app's window in parts (the owner, #5227): the chat's page, and beside it what a phone that folds or an iPad has room for.
// - The list of chats: the page sends it (its handler `lagomChats`: each chat's address, name, colour, picture and unread count);
//   on an iPhone Duo and an iPad the app shows it as its own tabs - the system puts them into the Duo's navigation area at the
//   side, an iPad's sidebar - and the page leaves its rail out (window.__acNativeChats). A plain iPhone keeps the page's rail.
// - The hinge and the fold (iOS 27.1): told to the page (window.__acPose). Half open like a book, the fold down the middle, the
//   page is left of it and its side panel (?part=side, a second page of the same chat) right of it; across, like a laptop, the
//   page keeps its message box below the fold itself.
import SwiftUI
import WebKit

/// one chat of the list, as the page sends it
struct ChatItem: Equatable {
    let url: String, title: String, here: Bool, running: Bool, unread: Int, color: String, img: String

    init?(_ d: [String: Any]) {
        guard let u = d["url"] as? String, URL(string: u).map(Chat.isWeb) == true else { return nil }
        url = u
        title = String((d["title"] as? String ?? u).prefix(80))
        here = d["here"] as? Bool ?? false
        running = d["running"] as? Bool ?? true
        unread = max(0, d["unread"] as? Int ?? 0)
        color = d["color"] as? String ?? ""
        img = d["img"] as? String ?? ""
    }
}

/// what holds the web views: the chat's page, and the side panel's beside it while the fold is down the middle
final class Panes: UIView {
    unowned let chat: Chat
    private(set) var side: WKWebView?
    private var sideNav: SideNav?
    private var told = ""
    var hinge: (status: String, known: Bool) = ("", false) { didSet { setNeedsLayout() } }

    init(chat: Chat) {
        self.chat = chat
        super.init(frame: .zero)
        addSubview(chat.web)
        if #available(iOS 27.1, *) {
            addInteraction(UIHingeInteraction { [weak self] _, update in
                guard let self else { return }
                let h = update.hinge
                if h != nil { self.chat.hasHinge() }
                switch h?.status {
                case .closed?: self.hinge = ("closed", true)
                case .partiallyOpen?: self.hinge = ("half", true)
                case .fullyOpen?, .unknown?: self.hinge = ("open", true)
                default: self.hinge = ("", false)
                }
                #if DEBUG
                if ProcessInfo.processInfo.environment["LAGOM_TEST_POSE"] != nil, h != nil { self.hinge = ("half", true) }
                #endif
            })
        }
    }
    required init?(coder: NSCoder) { fatalError() }

    /// the fold, while the phone is half open: in this view's coordinates
    private var fold: CGRect? {
        #if DEBUG
        // a test without hands: simctl cannot fold the simulator, so LAGOM_TEST_POSE=book | laptop puts a fold 20 pt wide in the middle
        switch ProcessInfo.processInfo.environment["LAGOM_TEST_POSE"] {
        case "book"?: return CGRect(x: bounds.midX - 10, y: 0, width: 20, height: bounds.height)
        case "laptop"?: return CGRect(x: 0, y: bounds.midY - 10, width: bounds.width, height: 20)
        default: break
        }
        #endif
        if #available(iOS 27.1, *) {
            return reservedRegions(kind: .division).first(where: { $0.isActive && $0.frame.width > 0 && $0.frame.height > 0 })?.frame
        }
        return nil
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        let b = bounds, f = fold
        if let f, f.height > f.width, f.minX > 120, b.maxX - f.maxX > 120, chat.shown != nil {
            // a book: the chat left of the fold, its side panel right of it
            chat.web.frame = CGRect(x: 0, y: 0, width: f.minX, height: b.height)
            let s = sideView()
            s.frame = CGRect(x: f.maxX, y: 0, width: b.maxX - f.maxX, height: b.height)
        } else {
            chat.web.frame = b
            dropSide()
        }
        pose()
    }

    /// the hinge and the fold to the page, when they changed
    func pose(force: Bool = false) {
        guard hinge.known, Chat.isWeb(chat.web.url) else { return }
        var js = "{s:\(Chat.js(hinge.status)),fold:null}"
        if hinge.status == "half", let f = fold {
            let r = convert(f, to: chat.web).intersection(chat.web.bounds)
            if !r.isNull, r.width > 0, r.height > 0 {
                js = "{s:'half',fold:{x:\(Int(r.minX)),y:\(Int(r.minY)),w:\(Int(r.width)),h:\(Int(r.height))}}"
            }
        }
        if js == told && !force { return }
        told = js
        trace("pose \(js)")
        chat.web.evaluateJavaScript("window.__acPose && window.__acPose(\(js))")
    }

    /// the side panel's page: the chat that is shown, ?part=side; made when the fold asks for it, gone when it is flat again
    private func sideView() -> WKWebView {
        let want = Panes.sideURL(chat.web.url)
        if let s = side {
            if let w = want, s.url?.host != w.host { s.load(URLRequest(url: w)) }
            return s
        }
        let conf = WKWebViewConfiguration()
        conf.allowsInlineMediaPlayback = true
        let s = WKWebView(frame: .zero, configuration: conf)
        s.isOpaque = false
        s.backgroundColor = .clear
        let nav = SideNav(chat: chat)
        s.navigationDelegate = nav
        s.uiDelegate = nav
        sideNav = nav
        addSubview(s)
        side = s
        if let w = want { trace("side panel \(w.absoluteString)"); s.load(URLRequest(url: w)) }
        return s
    }

    private func dropSide() {
        guard let s = side else { return }
        trace("side panel closed")
        s.stopLoading()
        s.removeFromSuperview()
        side = nil
        sideNav = nil
    }

    /// the chat's page went to another chat: its side panel too
    func followed() {
        if let s = side, let w = Panes.sideURL(chat.web.url), s.url?.host != w.host { s.load(URLRequest(url: w)) }
        told = ""
        setNeedsLayout()
    }

    static func sideURL(_ u: URL?) -> URL? {
        guard let u, Chat.isWeb(u), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
        c.path = "/"
        c.query = "part=side"
        c.fragment = nil
        return c.url
    }
}

/// the side panel's page stays on its chat: a link elsewhere goes to the browser
final class SideNav: NSObject, WKNavigationDelegate, WKUIDelegate {
    unowned let chat: Chat
    init(chat: Chat) { self.chat = chat }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if action.targetFrame?.isMainFrame != false, !(["about", "blob", "data"].contains(url.scheme ?? "")),
           !(Chat.isWeb(url) && chat.ofChat(url.host)) {
            if action.targetFrame != nil || Chat.isWeb(url) { UIApplication.shared.open(url) }
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, Chat.isWeb(url) { UIApplication.shared.open(url) }
        return nil
    }
}

/// a tab's page: the parts are moved into the one that is shown
final class Holder: UIViewController {
    let panes: Panes
    let url: String?                                   // the chat of its tab
    init(_ p: Panes, url: String? = nil) { panes = p; self.url = url; super.init(nibName: nil, bundle: nil) }
    required init?(coder: NSCoder) { fatalError() }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .clear
    }

    // a tab shown by a tap - also one picked from the bar's More list, which tells the tab bar's delegate nothing (the owner, #5260):
    // the page goes to its chat
    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        if #available(iOS 18.0, *), let u = url { (panes.chat.shell as? Tabs)?.picked(u) }
    }

    override func viewWillAppear(_ animated: Bool) {
        super.viewWillAppear(animated)
        guard panes.superview !== view else { return }
        panes.removeFromSuperview()
        panes.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(panes)
        let g = view.safeAreaLayoutGuide          // the bars, the vertical one of the Duo too, keep their room
        NSLayoutConstraint.activate([
            panes.leadingAnchor.constraint(equalTo: g.leadingAnchor), panes.trailingAnchor.constraint(equalTo: g.trailingAnchor),
            panes.topAnchor.constraint(equalTo: g.topAnchor), panes.bottomAnchor.constraint(equalTo: g.bottomAnchor),
        ])
    }
}

/// the window: tabs of the chats where the app shows the list itself (iOS 18 and later), else the page alone
@available(iOS 18.0, *)
final class Tabs: UITabBarController, UITabBarControllerDelegate {
    unowned let chat: Chat
    private var items: [ChatItem] = []
    private var quiet = false                          // a tab chosen by the app, not by a tap

    init(chat: Chat) {
        self.chat = chat
        super.init(nibName: nil, bundle: nil)
        delegate = self
        mode = .tabSidebar
        view.backgroundColor = .clear
        one()
    }
    required init?(coder: NSCoder) { fatalError() }

    /// the page alone, no bar: a plain iPhone, or before the list came
    private func one() {
        let p = chat.panes
        tabs = [UITab(title: "LagomChat", image: nil, identifier: "one") { _ in Holder(p) }]
        setTabBarHidden(true, animated: false)
    }

    func show(_ list: [ChatItem]) {
        guard chat.native, !list.isEmpty else {
            if !items.isEmpty { items = []; one() }
            return
        }
        let same = list.map { $0.url + "\n" + $0.title } == items.map { $0.url + "\n" + $0.title }
        if !same {
            let p = chat.panes
            quiet = true
            tabs = list.map { c in
                UITab(title: c.title, image: Tabs.icon(c), identifier: c.url) { _ in Holder(p, url: c.url) }
            }
            // the chat shown chosen at once, in the same turn: the first tab, which the new list selects by itself, never appears
            if let h = list.first(where: { $0.here }), let t = tabs.first(where: { $0.identifier == h.url }) { selectedTab = t }
            quiet = false
        }
        for c in list {
            guard let t = tabs.first(where: { $0.identifier == c.url }) else { continue }
            let was = items.first(where: { $0.url == c.url })
            if !same || was?.img != c.img || was?.color != c.color || was?.running != c.running { t.image = Tabs.icon(c) }
            t.badgeValue = c.unread > 0 && !c.here ? (c.unread > 99 ? "99+" : String(c.unread)) : nil
        }
        items = list
        if isTabBarHidden { setTabBarHidden(false, animated: false) }
        if let h = list.first(where: { $0.here }), let t = tabs.first(where: { $0.identifier == h.url }), selectedTab !== t {
            quiet = true
            selectedTab = t
            quiet = false
        }
    }

    func tabBarController(_ tabBarController: UITabBarController, didSelectTab selectedTab: UITab, previousTab: UITab?) {
        picked(selectedTab.identifier)
    }

    private var went: (url: String, at: Date)?
    /// a chat's tab tapped, in the bar or in its More list: the page goes there, once (the delegate and the tab's page both tell it)
    func picked(_ url: String) {
        guard !quiet, items.contains(where: { $0.url == url && !$0.here }) else { return }
        if let w = went, w.url == url, Date().timeIntervalSince(w.at) < 3 { return }
        went = (url, Date())
        chat.go(url)
    }

    /// a chat's circle: its picture, else its colour and the first letters of its name, as the page's rail draws it
    static func icon(_ c: ChatItem) -> UIImage {
        let side: CGFloat = 28
        let r = UIGraphicsImageRenderer(size: CGSize(width: side, height: side))
        let img = r.image { ctx in
            let box = CGRect(x: 0, y: 0, width: side, height: side)
            UIBezierPath(ovalIn: box).addClip()
            if let pic = Tabs.picture(c.img) {
                let s = max(side / pic.size.width, side / pic.size.height)
                let w = pic.size.width * s, h = pic.size.height * s
                pic.draw(in: CGRect(x: (side - w) / 2, y: (side - h) / 2, width: w, height: h))
            } else {
                (Tabs.colour(c.color) ?? .systemGray).setFill()
                ctx.fill(box)
                let words = c.title.split(whereSeparator: { $0.isWhitespace || $0 == "-" || $0 == "." }).prefix(2)
                let t = words.compactMap { $0.first.map(String.init) }.joined().uppercased()
                let a: [NSAttributedString.Key: Any] = [.font: UIFont.systemFont(ofSize: t.count > 1 ? 11 : 13, weight: .semibold), .foregroundColor: UIColor.white]
                let sz = (t as NSString).size(withAttributes: a)
                (t as NSString).draw(at: CGPoint(x: (side - sz.width) / 2, y: (side - sz.height) / 2), withAttributes: a)
            }
        }
        return (c.running ? img : img.withAlpha(0.45)).withRenderingMode(.alwaysOriginal)
    }

    static func picture(_ data: String) -> UIImage? {
        guard data.hasPrefix("data:image/"), let comma = data.firstIndex(of: ","), data[..<comma].hasSuffix(";base64"),
              let d = Data(base64Encoded: String(data[data.index(after: comma)...])) else { return nil }
        return UIImage(data: d)
    }

    /// #rgb, #rrggbb or hsl(h s% l%), the forms the page gives
    static func colour(_ s: String) -> UIColor? {
        let t = s.trimmingCharacters(in: .whitespaces).lowercased()
        if t.hasPrefix("#") {
            var h = String(t.dropFirst())
            if h.count == 3 { h = h.map { "\($0)\($0)" }.joined() }
            guard h.count == 6, let v = UInt32(h, radix: 16) else { return nil }
            return UIColor(red: CGFloat(v >> 16 & 255) / 255, green: CGFloat(v >> 8 & 255) / 255, blue: CGFloat(v & 255) / 255, alpha: 1)
        }
        if t.hasPrefix("hsl(") {
            let n = t.dropFirst(4).split(whereSeparator: { " ,%)".contains($0) }).compactMap { Double($0) }
            guard n.count >= 3 else { return nil }
            let h = n[0] / 360, s = n[1] / 100, l = n[2] / 100
            let v = l + s * min(l, 1 - l), sv = v == 0 ? 0 : 2 * (1 - l / v)        // HSL to HSB
            return UIColor(hue: CGFloat(h.truncatingRemainder(dividingBy: 1)), saturation: CGFloat(sv), brightness: CGFloat(v), alpha: 1)
        }
        return nil
    }
}

extension UIImage {
    func withAlpha(_ a: CGFloat) -> UIImage {
        UIGraphicsImageRenderer(size: size, format: imageRendererFormat).image { _ in draw(at: .zero, blendMode: .normal, alpha: a) }
    }
}

/// the window's content for SwiftUI
struct ShellBox: UIViewControllerRepresentable {
    let chat: Chat
    func makeUIViewController(context: Context) -> UIViewController { chat.shell }
    func updateUIViewController(_ c: UIViewController, context: Context) {}
}
