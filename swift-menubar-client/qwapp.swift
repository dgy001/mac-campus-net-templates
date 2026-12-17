import Cocoa

let LABEL = "local.qwcampus.helper"
let PH = "127.0.0.1"
let PP = 3133
let DIR = NSHomeDirectory() + "/Library/Application Support/QWCampusHelper"

func sh(_ cmd: String) -> String {
    let p = Process()
    p.launchPath = "/bin/sh"
    p.arguments = ["-c", cmd]
    let pipe = Pipe()
    p.standardOutput = pipe
    p.standardError = pipe
    do { try p.run() } catch { return "" }
    p.waitUntilExit()
    return String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
}

func bg(_ work: @escaping () -> Void) { DispatchQueue.global(qos: .userInitiated).async(execute: work) }
func ui(_ work: @escaping () -> Void) { DispatchQueue.main.async(execute: work) }

@discardableResult
func sudo(_ lines: [String]) -> Bool {
    let path = NSTemporaryDirectory() + "qw-admin.sh"
    do { try lines.joined(separator: "\n").write(toFile: path, atomically: true, encoding: .utf8) } catch { return false }
    chmod(path, 0o755)
    guard let s = NSAppleScript(source: "do shell script \"/bin/sh '\(path)'\" with administrator privileges") else { return false }
    var err: NSDictionary?
    s.executeAndReturnError(&err)
    return err == nil
}

final class Panel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    var item: NSStatusItem!
    var menuLine: NSMenuItem!
    var timer: Timer?
    var win: Panel!
    var title: NSTextField!
    var sub: NSTextField!
    var proxyBtn: NSButton!
    var busy = false
    var proxyOn = true

    func applicationDidFinishLaunching(_ n: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "网络"
        let menu = NSMenu()
        menu.autoenablesItems = false
        menuLine = menu.addItem(withTitle: "检测中…", action: nil, keyEquivalent: "")
        menu.addItem(.separator())
        madd(menu, "打开窗口", #selector(showWin))
        madd(menu, "重新连接", #selector(reconnect))
        menu.addItem(.separator())
        let q = menu.addItem(withTitle: "退出", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        q.target = NSApp
        item.menu = menu

        buildWindow()
        bg { self.bootstrap() }
        timer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { _ in self.check() }
    }

    func madd(_ m: NSMenu, _ t: String, _ a: Selector) {
        m.addItem(withTitle: t, action: a, keyEquivalent: "").target = self
    }

    func buildWindow() {
        let w = Panel(contentRect: NSRect(x: 0, y: 0, width: 340, height: 226),
                      styleMask: [.titled, .closable, .utilityWindow], backing: .buffered, defer: false)
        w.title = "校园网络助手"
        w.isFloatingPanel = true
        w.level = .floating
        w.hidesOnDeactivate = false
        w.delegate = self
        let cv = w.contentView!
        title = NSTextField(labelWithString: "◌ 正在启动…")
        title.font = NSFont.systemFont(ofSize: 16, weight: .bold)
        title.frame = NSRect(x: 16, y: 176, width: 308, height: 26)
        cv.addSubview(title)
        sub = NSTextField(wrappingLabelWithString: "几秒就好，别关窗口")
        sub.font = NSFont.systemFont(ofSize: 12)
        sub.textColor = .secondaryLabelColor
        sub.frame = NSRect(x: 16, y: 128, width: 308, height: 44)
        cv.addSubview(sub)
        _ = mk("重新连接", #selector(reconnect), NSRect(x: 16, y: 86, width: 308, height: 32), cv)
        proxyBtn = mk("暂时关闭加速", #selector(toggleProxy), NSRect(x: 16, y: 46, width: 200, height: 30), cv)
        _ = mk("退出", #selector(NSApplication.terminate(_:)), NSRect(x: 228, y: 46, width: 96, height: 30), cv)
        let note = NSTextField(labelWithString: "上网打不开页面时，点「重新连接」")
        note.font = NSFont.systemFont(ofSize: 11)
        note.textColor = .tertiaryLabelColor
        note.frame = NSRect(x: 16, y: 18, width: 308, height: 18)
        cv.addSubview(note)
        if let scr = NSScreen.main {
            w.setFrameTopLeftPoint(NSPoint(x: scr.frame.maxX - 364, y: scr.frame.maxY - 44))
        }
        win = w
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func mk(_ t: String, _ a: Selector, _ f: NSRect, _ p: NSView) -> NSButton {
        let b = NSButton(frame: f)
        b.title = t
        b.bezelStyle = .rounded
        b.target = (a == #selector(NSApplication.terminate(_:))) ? NSApp : self
        b.action = a
        p.addSubview(b)
        return b
    }

    @objc func showWin() {
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func windowShouldClose(_ s: NSWindow) -> Bool { s.orderOut(nil); return false }

    // MARK: 后台流程

    func bootstrap() {
        stage()
        if !up() { installAgent(); usleep(3_000_000) }
        if !up() { installAgent(); usleep(3_000_000) }
        pinHostsIfNeeded()
        let on = sh("scutil --proxy").contains("HTTPEnable : 1")
        ui {
            self.proxyOn = on
            self.proxyBtn.title = on ? "暂时关闭加速" : "重新开启加速"
        }
        check()
    }

    func stage() {
        let fm = FileManager.default
        try? fm.createDirectory(atPath: DIR, withIntermediateDirectories: true)
        let dst = DIR + "/qwapp"
        if let src = Bundle.main.path(forResource: "qwapp", ofType: nil) {
            let a = (try? fm.attributesOfItem(atPath: src))?[.size] as? Int
            let b = (try? fm.attributesOfItem(atPath: dst))?[.size] as? Int
            if a != b {
                try? fm.removeItem(atPath: dst)
                try? fm.copyItem(atPath: src, toPath: dst)
                chmod(dst, 0o755)
            }
        }
    }

    func up() -> Bool { sh("lsof -nP -iTCP:3133 -sTCP:LISTEN | head -1").contains("3133") }

    func installAgent() {
        let bin = DIR + "/qwapp"
        let plist = """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0"><dict>
        <key>Label</key><string>\(LABEL)</string>
        <key>ProgramArguments</key><array><string>\(bin)</string></array>
        <key>RunAtLoad</key><true/>
        <key>KeepAlive</key><true/>
        <key>StandardOutPath</key><string>\(DIR)/out.log</string>
        <key>StandardErrorPath</key><string>\(DIR)/out.log</string>
        </dict></plist>
        """
        let p = NSHomeDirectory() + "/Library/LaunchAgents/\(LABEL).plist"
        try? FileManager.default.createDirectory(atPath: NSHomeDirectory() + "/Library/LaunchAgents", withIntermediateDirectories: true)
        try? plist.write(toFile: p, atomically: true, encoding: .utf8)
        _ = sh("launchctl bootout gui/$(id -u)/\(LABEL) >/dev/null 2>&1; launchctl bootstrap gui/$(id -u) '\(p)'; launchctl kickstart -k gui/$(id -u)/\(LABEL)")
    }

    func pinHostsIfNeeded() {
        if sh("cat /etc/hosts").contains("relay.example.com") { return }
        ui { self.sub.stringValue = "首次运行需要写一条 DNS 记录，请在弹窗里输开机密码" }
        _ = sudo( [
            "cp /etc/hosts /etc/hosts.qwbak 2>/dev/null",
            "printf '198.51.100.10 your-relay.example.com\\n198.51.100.10 your-backup-relay.example.com\\n' >> /etc/hosts"
        ])
    }

    // MARK: 操作

    @objc func reconnect() {
        if busy { return }
        busy = true
        ui { self.title.stringValue = "◌ 正在重连…"; self.sub.stringValue = "马上就好" ; self.item.button?.title = "◌ 网络" }
        bg {
            _ = sh("launchctl kickstart -k gui/$(id -u)/\(LABEL) 2>/dev/null")
            usleep(2_000_000)
            if !self.up() { self.installAgent(); usleep(3_000_000) }
            self.busy = false
            self.check()
        }
    }

    @objc func toggleProxy() {
        let want = !proxyOn
        ui { self.sub.stringValue = "如果弹窗，请输开机密码" }
        bg {
            let ok = sudo( [
                "networksetup -setwebproxy Wi-Fi \(PH) \(PP)",
                "networksetup -setsecurewebproxy Wi-Fi \(PH) \(PP)",
                "networksetup -setwebproxystate Wi-Fi \(want ? "on" : "off")",
                "networksetup -setsecurewebproxystate Wi-Fi \(want ? "on" : "off")"
            ])
            ui {
                if ok {
                    self.proxyOn = want
                    self.proxyBtn.title = want ? "暂时关闭加速" : "重新开启加速"
                    self.sub.stringValue = want ? "浏览器和 App 都已走加速" : "已暂停：只有命令行能通，浏览器会直连"
                } else {
                    self.sub.stringValue = "没输密码，设置没变"
                }
            }
        }
    }

    // MARK: 检测

    func check() {
        bg {
            guard let url = URL(string: "https://www.gstatic.com/generate_204") else { return }
            let cfg = URLSessionConfiguration.ephemeral
            cfg.connectionProxyDictionary = [
                "HTTPEnable": 1, "HTTPProxy": PH, "HTTPPort": PP,
                "HTTPSEnable": 1, "HTTPSProxy": PH, "HTTPSPort": PP
            ]
            cfg.timeoutIntervalForRequest = 10
            var result = "🔴 没连上"
            var detail = "点「重新连接」试试"
            var ok = false
            let sem = DispatchSemaphore(value: 0)
            URLSession(configuration: cfg).dataTask(with: url) { _, resp, err in
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                ok = (err == nil) && code > 0 && code < 500
                if ok {
                    result = "🟢 正常上网中"
                    detail = "已加速（HTTP \(code)）· 出口在境外"
                } else {
                    let e = err as NSError?
                    detail = e != nil ? "连不上（\(e!.code)）· 先点「重新连接」" : "连不上（HTTP \(code)）· 先点「重新连接」"
                }
                sem.signal()
            }.resume()
            _ = sem.wait(timeout: .now() + 14)
            ui {
                self.title.stringValue = result + " 校园网络助手"
                self.sub.stringValue = detail
                self.menuLine.title = result + " · " + detail
                self.item.button?.title = ok ? "🟢 网络" : "🔴 网络"
            }
        }
    }

    func setBusy(_ t: String) { ui { self.sub.stringValue = t } }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
