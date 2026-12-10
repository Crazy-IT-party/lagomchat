// The app's window in parts (the owner, #5227): the chat's page, and beside it what a phone that folds or an iPad has room for.
// - The list of chats: the page sends it (its handler `lagomChats`: each chat's address, name, colour, picture and unread count);
//   on an iPhone Duo and an iPad the app shows it in a rail of its own - on the Duo on the edge of the system's vertical bar, all
//   the chats, scrolled (a tab bar shows four, #5267) - and the page leaves its rail out (window.__acNativeChats). A plain iPhone
//   keeps the page's rail.
// - The hinge and the fold (iOS 27.1): told to the page (window.__acPose). Half open like a book, the fold down the middle, the
//   page is left of it and its side panel (?part=side, a second page of the same chat) right of it; across, like a laptop, the
//   page keeps its message box below the fold itself.
import SwiftUI
import WebKit

/// one chat of the list, as the page sends it
struct ChatItem: Equatable {
    let url: String, title: String, here: Bool, running: Bool, unread: Int, color: String, img: String
    let fold: String, fname: String, fopen: Bool          // the folder of the rail it is in (#5270), "" for none

    init?(_ d: [String: Any]) {
        guard let u = d["url"] as? String, URL(string: u).map(Chat.isWeb) == true else { return nil }
        url = u
        title = String((d["title"] as? String ?? u).prefix(80))
        here = d["here"] as? Bool ?? false
        running = d["running"] as? Bool ?? true
        unread = max(0, d["unread"] as? Int ?? 0)
        color = d["color"] as? String ?? ""
        img = d["img"] as? String ?? ""
        fold = String((d["fold"] as? String ?? "").prefix(80))
        fname = String((d["fname"] as? String ?? "").prefix(120))
        fopen = d["fopen"] as? Bool ?? false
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

/// the window: the chat's parts, and the app's own rail of chats beside them where it shows the list itself (the owner, #5267:
/// a system tab bar shows four and hides the rest under More). On the iPhone Duo the rail stands on the edge of the system's
/// vertical bar, under its status (a bar layout region, iOS 27.1); on an iPad on the left, as the page's rail
final class Shell: UIViewController {
    unowned let chat: Chat
    private let rail: Rail
    private var items: [ChatItem] = []
    private var went: (url: String, at: Date)?
    static let width: CGFloat = 60

    init(chat: Chat) {
        self.chat = chat
        rail = Rail()
        super.init(nibName: nil, bundle: nil)
        rail.tap = { [weak self] url in self?.picked(url) }
        rail.fold = { [weak self] id in self?.chat.fold(id) }
    }
    required init?(coder: NSCoder) { fatalError() }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .clear
        view.addSubview(chat.panes)
        view.addSubview(rail)
        rail.isHidden = true
        if #available(iOS 27.1, *) {
            registerForTraitChanges(UITraitCollection.systemTraitsAffectingVerticalBarEdge) { (s: Shell, _: UITraitCollection) in s.view.setNeedsLayout() }
        }
    }

    /// the edge the rail stands on: the one of the system's vertical bar, else the leading one
    private var trailing: Bool {
        if #available(iOS 27.1, *) {
            let e = traitCollection.verticalBarEdge
            if e != .unspecified { return (e == .trailing) == (view.effectiveUserInterfaceLayoutDirection == .leftToRight) }
        }
        return view.effectiveUserInterfaceLayoutDirection == .rightToLeft
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        let safe = view.bounds.inset(by: view.safeAreaInsets)
        guard chat.native, !items.isEmpty else {
            rail.isHidden = true
            chat.panes.frame = safe
            return
        }
        let right = trailing
        var r: CGRect
        if #available(iOS 27.1, *) {
            r = view.layoutGuide(for: .bar(onEdge: right ? NSDirectionalRectEdge.trailing : .leading, extent: Shell.width)).layoutFrame
            if r.width < 1 || r.height < 1 { r = .null }
        } else { r = .null }
        if r.isNull {
            r = CGRect(x: right ? safe.maxX - Shell.width : safe.minX, y: safe.minY, width: Shell.width, height: safe.height)
        }
        var p = safe
        if right { p.size.width = max(0, min(safe.maxX, r.minX) - safe.minX) }
        else { let x = max(safe.minX, r.maxX); p.size.width = max(0, safe.maxX - x); p.origin.x = x }
        rail.isHidden = false
        rail.frame = r
        chat.panes.frame = p
        let k = "\(Int(r.minX)),\(Int(r.minY)) \(Int(r.width))x\(Int(r.height)) | \(Int(p.minX)),\(Int(p.minY)) \(Int(p.width))x\(Int(p.height))"
        if k != laid { laid = k; trace("rail \(k), the parts beside it") }
    }
    private var laid = ""

    func show(_ list: [ChatItem]) {
        items = chat.native ? list : []
        rail.show(items)
        view.setNeedsLayout()
    }

    /// a chat of the rail tapped: the page goes there, once
    func picked(_ url: String) {
        guard items.contains(where: { $0.url == url && !$0.here }) else { return }
        if let w = went, w.url == url, Date().timeIntervalSince(w.at) < 3 { return }
        went = (url, Date())
        chat.go(url)
    }
}

/// the column of the chats: a circle each (its picture, else its colour and letters), the unread count on it, a ring round the
/// chat shown; it scrolls when they do not fit
final class Rail: UIView {
    var tap: ((String) -> Void)?
    private let scroll = UIScrollView()
    private let stack = UIStackView()
    private var shown: [ChatItem] = []
    static let side: CGFloat = 44

    override init(frame: CGRect) {
        super.init(frame: frame)
        scroll.showsVerticalScrollIndicator = false
        scroll.alwaysBounceVertical = true
        addSubview(scroll)
        stack.axis = .vertical
        stack.alignment = .center
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        scroll.addSubview(stack)
        let c = scroll.contentLayoutGuide, f = scroll.frameLayoutGuide
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: c.topAnchor, constant: 10), stack.bottomAnchor.constraint(equalTo: c.bottomAnchor, constant: -10),
            stack.leadingAnchor.constraint(equalTo: c.leadingAnchor), stack.trailingAnchor.constraint(equalTo: c.trailingAnchor),
            stack.widthAnchor.constraint(equalTo: f.widthAnchor),
        ])
    }
    required init?(coder: NSCoder) { fatalError() }

    override func layoutSubviews() {
        super.layoutSubviews()
        scroll.frame = bounds
    }

    func show(_ list: [ChatItem]) {
        // what the column is made of: a chat, a closed folder, or an open folder's head and its chats (#5270)
        let shape = list.map { "\($0.url) \($0.fold) \($0.fopen)" }
        if shape != shownShape {
            stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
            dots = [:]; folders = [:]
            var i = 0
            while i < list.count {
                let c = list[i]
                guard !c.fold.isEmpty else { stack.addArrangedSubview(dot(c.url)); i += 1; continue }
                var j = i
                while j < list.count && list[j].fold == c.fold { j += 1 }
                let id = c.fold
                if c.fopen {
                    let head = UIButton(type: .system)
                    head.setImage(UIImage(systemName: "folder", withConfiguration: UIImage.SymbolConfiguration(pointSize: 17)), for: .normal)
                    head.tintColor = .secondaryLabel
                    head.accessibilityLabel = c.fname
                    head.addAction(UIAction { [weak self] _ in self?.fold?(id) }, for: .touchUpInside)
                    let g = Group(head: head, dots: (i..<j).map { dot(list[$0].url) })
                    stack.addArrangedSubview(g)
                } else {
                    let f = Folder(id) { [weak self] id in self?.fold?(id) }
                    folders[id] = f
                    stack.addArrangedSubview(f)
                }
                i = j
            }
        }
        for c in list {
            guard let d = dots[c.url] else { continue }
            let was = shown.first(where: { $0.url == c.url })
            if shape != shownShape || was?.img != c.img || was?.color != c.color || was?.running != c.running || was?.title != c.title {
                d.setImage(Rail.icon(c, side: Rail.side), for: .normal)
                d.accessibilityLabel = c.title
            }
            d.here = c.here
            d.count = c.here ? 0 : c.unread
        }
        for (id, f) in folders {
            let cs = list.filter { $0.fold == id }
            f.show(cs)
        }
        let first = shown.isEmpty
        shown = list
        shownShape = shape
        // the chat shown in sight (or its closed folder), once the column has its size
        if let h = list.first(where: { $0.here }), let v: UIView = dots[h.url] ?? folders[h.fold] {
            DispatchQueue.main.async { [weak self] in
                guard let self, v.window != nil else { return }
                self.layoutIfNeeded()
                let r = v.convert(v.bounds, to: self.scroll)
                if first || !self.scroll.bounds.contains(r) { self.scroll.scrollRectToVisible(r.insetBy(dx: 0, dy: -12), animated: !first) }
            }
        }
    }
    var fold: ((String) -> Void)?
    private var dots: [String: Dot] = [:]
    private var folders: [String: Folder] = [:]
    private var shownShape: [String] = []

    private func dot(_ url: String) -> Dot {
        let d = Dot(url) { [weak self] u in self?.tap?(u) }
        dots[url] = d
        return d
    }

    /// an open folder: its head (a tap closes it) and its chats one under another, on a rounded strip
    final class Group: UIView {
        private let head: UIButton, dots: [UIView]
        init(head: UIButton, dots: [UIView]) {
            self.head = head; self.dots = dots
            super.init(frame: .zero)
            backgroundColor = UIColor.gray.withAlphaComponent(0.16)
            layer.cornerRadius = 20
            addSubview(head)
            for d in dots { d.translatesAutoresizingMaskIntoConstraints = true; d.removeConstraints(d.constraints); addSubview(d) }
            translatesAutoresizingMaskIntoConstraints = false
            let s = intrinsicContentSize
            NSLayoutConstraint.activate([widthAnchor.constraint(equalToConstant: s.width), heightAnchor.constraint(equalToConstant: s.height)])
        }
        required init?(coder: NSCoder) { fatalError() }
        override var intrinsicContentSize: CGSize { CGSize(width: Rail.side + 10, height: 36 + CGFloat(dots.count) * (Rail.side + 10)) }
        override func layoutSubviews() {
            super.layoutSubviews()
            let x = (bounds.width - Rail.side) / 2
            head.frame = CGRect(x: x, y: 2, width: Rail.side, height: 34)
            for (k, d) in dots.enumerated() { d.frame = CGRect(x: x, y: 36 + CGFloat(k) * (Rail.side + 10), width: Rail.side, height: Rail.side) }
        }
    }

    /// a closed folder: a rounded square with its first four chats small in it, their unread counts together, a ring when the chat
    /// shown is in it; a tap opens it
    final class Folder: UIButton {
        let id: String
        private let ring = CAShapeLayer()
        private let badge = UILabel()

        init(_ id: String, tap: @escaping (String) -> Void) {
            self.id = id
            super.init(frame: .zero)
            translatesAutoresizingMaskIntoConstraints = false
            NSLayoutConstraint.activate([widthAnchor.constraint(equalToConstant: Rail.side), heightAnchor.constraint(equalToConstant: Rail.side)])
            ring.fillColor = nil; ring.lineWidth = 2; ring.isHidden = true; ring.strokeColor = UIColor.tintColor.cgColor
            layer.addSublayer(ring)
            badge.font = .systemFont(ofSize: 12, weight: .semibold); badge.textColor = .white; badge.textAlignment = .center
            badge.backgroundColor = UIColor(red: 0.9, green: 0.25, blue: 0.23, alpha: 1)
            badge.layer.masksToBounds = true; badge.layer.cornerRadius = 10; badge.isHidden = true
            addSubview(badge)
            addAction(UIAction { [unowned self] _ in tap(self.id) }, for: .touchUpInside)
        }
        required init?(coder: NSCoder) { fatalError() }

        func show(_ cs: [ChatItem]) {
            accessibilityLabel = cs.first?.fname
            let side = Rail.side, mini: CGFloat = 16, gap: CGFloat = 3
            setImage(UIGraphicsImageRenderer(size: CGSize(width: side, height: side)).image { _ in
                UIColor.gray.withAlphaComponent(0.24).setFill()
                UIBezierPath(roundedRect: CGRect(x: 0, y: 0, width: side, height: side), cornerRadius: 15).fill()
                let o = (side - 2 * mini - gap) / 2
                for (k, c) in cs.prefix(4).enumerated() {
                    Rail.icon(c, side: mini).draw(in: CGRect(x: o + CGFloat(k % 2) * (mini + gap), y: o + CGFloat(k / 2) * (mini + gap), width: mini, height: mini))
                }
            }.withRenderingMode(.alwaysOriginal), for: .normal)
            ring.isHidden = !cs.contains(where: { $0.here })
            let n = cs.filter { !$0.here }.reduce(0) { $0 + $1.unread }
            badge.isHidden = n == 0
            badge.text = n > 99 ? "99+" : String(n)
            setNeedsLayout()
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            ring.path = UIBezierPath(roundedRect: bounds.insetBy(dx: -4, dy: -4), cornerRadius: 19).cgPath
            let w = max(20, (badge.text as NSString? ?? "").size(withAttributes: [.font: badge.font!]).width + 10)
            badge.frame = CGRect(x: bounds.maxX - w + 5, y: -5, width: w, height: 20)
        }
        override func tintColorDidChange() { super.tintColorDidChange(); ring.strokeColor = tintColor.cgColor }
    }

    /// one chat's circle
    final class Dot: UIButton {
        let url: String
        private let ring = CAShapeLayer()
        private let badge = UILabel()
        var here = false { didSet { ring.isHidden = !here } }
        var count = 0 {
            didSet {
                badge.isHidden = count == 0
                badge.text = count > 99 ? "99+" : String(count)
                setNeedsLayout()
            }
        }

        init(_ url: String, tap: @escaping (String) -> Void) {
            self.url = url
            super.init(frame: .zero)
            translatesAutoresizingMaskIntoConstraints = false
            NSLayoutConstraint.activate([widthAnchor.constraint(equalToConstant: Rail.side), heightAnchor.constraint(equalToConstant: Rail.side)])
            ring.fillColor = nil
            ring.strokeColor = UIColor.tintColor.cgColor
            ring.lineWidth = 2
            ring.isHidden = true
            layer.addSublayer(ring)
            badge.font = .systemFont(ofSize: 12, weight: .semibold)
            badge.textColor = .white
            badge.textAlignment = .center
            badge.backgroundColor = UIColor(red: 0.9, green: 0.25, blue: 0.23, alpha: 1)
            badge.layer.masksToBounds = true
            badge.layer.cornerRadius = 10
            badge.isHidden = true
            addSubview(badge)
            addAction(UIAction { [unowned self] _ in tap(self.url) }, for: .touchUpInside)
        }
        required init?(coder: NSCoder) { fatalError() }

        override func layoutSubviews() {
            super.layoutSubviews()
            ring.path = UIBezierPath(ovalIn: bounds.insetBy(dx: -4, dy: -4)).cgPath
            let w = max(20, (badge.text as NSString? ?? "").size(withAttributes: [.font: badge.font!]).width + 10)
            badge.frame = CGRect(x: bounds.maxX - w + 5, y: -5, width: w, height: 20)
        }

        override func tintColorDidChange() { super.tintColorDidChange(); ring.strokeColor = tintColor.cgColor }
    }

    /// a chat's circle: its picture, else its colour and the first letters of its name, as the page's rail draws it
    static func icon(_ c: ChatItem, side: CGFloat) -> UIImage {
        let r = UIGraphicsImageRenderer(size: CGSize(width: side, height: side))
        let img = r.image { ctx in
            let box = CGRect(x: 0, y: 0, width: side, height: side)
            UIBezierPath(ovalIn: box).addClip()
            if let pic = Rail.picture(c.img) {
                let s = max(side / pic.size.width, side / pic.size.height)
                let w = pic.size.width * s, h = pic.size.height * s
                pic.draw(in: CGRect(x: (side - w) / 2, y: (side - h) / 2, width: w, height: h))
            } else {
                (Rail.colour(c.color) ?? .systemGray).setFill()
                ctx.fill(box)
                let words = c.title.split(whereSeparator: { $0.isWhitespace || $0 == "-" || $0 == "." }).prefix(2)
                let t = words.compactMap { $0.first.map(String.init) }.joined().uppercased()
                let a: [NSAttributedString.Key: Any] = [.font: UIFont.systemFont(ofSize: side * (t.count > 1 ? 0.36 : 0.44), weight: .semibold), .foregroundColor: UIColor.white]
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
