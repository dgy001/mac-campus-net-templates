import AppKit
import Darwin
import Foundation

let SUPPORT = NSHomeDirectory() + "/Library/Application Support/QWCampusHelper"
let BIN = SUPPORT + "/bin"
let CFG = SUPPORT + "/edge.yaml"
let LOGF = SUPPORT + "/app.log"
let MIXED = 7897
let TUNPORT = 3133

func logToFile(_ s: String) {
    let f = DateFormatter(); f.dateFormat = "HH:mm:ss"
    let line = "[\(f.string(from: Date()))] \(s)\n"
    if let h = FileHandle(forWritingAtPath: LOGF) {
        h.seekToEndOfFile(); h.write(line.data(using: .utf8)!); h.closeFile()
    } else {
        try? line.write(toFile: LOGF, atomically: true, encoding: .utf8)
    }
}

func portOpen(_ p: Int) -> Bool {
    let s = socket(AF_INET, SOCK_STREAM, 0)
    if s < 0 { return false }
    defer { close(s) }
    var a = sockaddr_in()
    a.sin_family = sa_family_t(AF_INET)
    a.sin_port = UInt16(p).bigEndian
    a.sin_addr.s_addr = inet_addr("127.0.0.1")
    let r = withUnsafePointer(to: &a) { ptr -> Int32 in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sp in
            connect(s, sp, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    return r == 0
}

func admin(_ body: String) {
    let src = "do shell script \"\(body)\" with administrator privileges"
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    p.arguments = ["-e", src]
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    try? p.run()
    p.waitUntilExit()
}

final class Core {
    var tunnel: Process?
    var edge: Process?

    func stage() {
        try? FileManager.default.createDirectory(atPath: BIN, withIntermediateDirectories: true)
        let res = Bundle.main.resourcePath ?? ""
        for name in ["qwtunnel", "mihomo"] {
            let src = res + "/" + name
            let dst = BIN + "/" + name
            if FileManager.default.fileExists(atPath: src) {
                try? FileManager.default.removeItem(atPath: dst)
                try? FileManager.default.copyItem(atPath: src, toPath: dst)
            }
            chmod(dst, 0o755)
        }
    }

    func writeConfig(_ sub: String) {
        var y = """
        mixed-port: \(MIXED)
        allow-lan: false
        mode: rule
        log-level: warning
        external-controller: 127.0.0.1:9099
        dns:
          enable: true
          listen: 127.0.0.1:7874
          enhanced-mode: fake-ip
          fake-ip-range: 198.18.0.1/16
          fake-ip-filter:
            - "*.relay.example.com"
            - "*.campus.example.edu"
            - "*.local"
          nameserver:
            - 223.5.5.5
            - 119.29.29.29
        proxies:
          - name: "QW-TUNNEL"
            type: http
            server: 127.0.0.1
            port: \(TUNPORT)
        """
        let s = sub.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.hasPrefix("http") {
            y += """

            proxy-providers:
              sub:
                type: http
                url: "\(s)"
                interval: 3600
                path: ./sub.yaml
                health-check:
                  enable: true
                  url: "https://www.gstatic.com/generate_204"
                  interval: 300
                override:
                  dialer-proxy: "QW-TUNNEL"
            proxy-groups:
              - name: AUTO
                type: url-test
                use: [sub]
                url: "https://www.gstatic.com/generate_204"
                interval: 60
                tolerance: 50
              - name: PROXY
                type: select
                proxies: [AUTO, DIRECT]
                use: [sub]
            """
        } else {
            y += """

            proxy-groups:
              - name: AUTO
                type: select
                proxies: [QW-TUNNEL, DIRECT]
              - name: PROXY
                type: select
                proxies: [AUTO, QW-TUNNEL, DIRECT]
            """
        }
        y += """

        rules:
          - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
          - DOMAIN-SUFFIX,relay.example.com,DIRECT
          - DOMAIN-SUFFIX,campus.example.edu,DIRECT
          - GEOIP,CN,DIRECT
          - MATCH,PROXY
        """
        try? y.write(toFile: CFG, atomically: true, encoding: .utf8)
    }

    func launch(_ path: String, _ args: [String], tag: String) -> Process? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        if let fh = FileHandle(forWritingAtPath: SUPPORT + "/" + tag + ".log") {
            fh.seekToEndOfFile()
            p.standardOutput = fh
            p.standardError = fh
        }
        do { try p.run() } catch { logToFile("start \(tag) failed \(error)"); return nil }
        logToFile("started \(tag) pid \(p.processIdentifier)")
        return p
    }

    func up(_ sub: String) {
        stage()
        writeConfig(sub)
        if !portOpen(TUNPORT) || tunnel?.isRunning != true {
            tunnel = launch(BIN + "/qwtunnel", [], tag: "tunnel")
        }
        Thread.sleep(forTimeInterval: 1.0)
        if !portOpen(MIXED) || edge?.isRunning != true {
            edge = launch(BIN + "/mihomo", ["-d", SUPPORT, "-f", CFG], tag: "edge")
        }
        Thread.sleep(forTimeInterval: 2.0)
        admin("networksetup -setwebproxy Wi-Fi 127.0.0.1 \(MIXED); networksetup -setsecurewebproxy Wi-Fi 127.0.0.1 \(MIXED); networksetup -setwebproxystate Wi-Fi on; networksetup -setsecurewebproxystate Wi-Fi on")
    }

    func down() {
        tunnel?.terminate(); edge?.terminate()
        tunnel = nil; edge = nil
        admin("networksetup -setwebproxystate Wi-Fi off; networksetup -setsecurewebproxystate Wi-Fi off")
    }

    func heal(_ sub: String) {
        if !portOpen(TUNPORT) {
            logToFile("tunnel down, restart")
            tunnel = launch(BIN + "/qwtunnel", [], tag: "tunnel")
        }
        if !portOpen(MIXED) {
            logToFile("edge down, restart")
            edge = launch(BIN + "/mihomo", ["-d", SUPPORT, "-f", CFG], tag: "edge")
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var win: NSWindow!
    var status: NSTextField!
    var btn: NSButton!
    var subField: NSTextField!
    let core = Core()
    var timer: Timer?
    var running = false

    func applicationDidFinishLaunching(_ n: Notification) {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 220),
                         styleMask: [.titled, .closable], backing: .buffered, defer: false)
        w.title = "校园网络助手"
        w.center()
        w.isReleasedWhenClosed = false
        w.level = .floating
        win = w

        let v = NSView(frame: w.contentView!.bounds)
        status = NSTextField(labelWithString: "未连接")
        status.frame = NSRect(x: 20, y: 165, width: 340, height: 24)
        status.font = NSFont.systemFont(ofSize: 15)

        subField = NSTextField(frame: NSRect(x: 20, y: 125, width: 340, height: 24))
        subField.placeholderString = "机场订阅链接（可留空）"
        if let saved = UserDefaults.standard.string(forKey: "sub") { subField.stringValue = saved }

        btn = NSButton(title: "连接", target: self, action: #selector(toggle))
        btn.frame = NSRect(x: 20, y: 75, width: 160, height: 32)
        btn.bezelStyle = .rounded

        let quit = NSButton(title: "退出", target: self, action: #selector(bye))
        quit.frame = NSRect(x: 200, y: 75, width: 160, height: 32)
        quit.bezelStyle = .rounded

        v.addSubview(status); v.addSubview(subField); v.addSubview(btn); v.addSubview(quit)
        w.contentView = v
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { _ in
            guard self.running else { return }
            DispatchQueue.global().async {
                let sub = UserDefaults.standard.string(forKey: "sub") ?? ""
                self.core.heal(sub)
                let ok = portOpen(MIXED)
                DispatchQueue.main.async {
                    self.status.stringValue = ok ? "🟢 正常上网中" : "🟡 正在恢复…"
                }
            }
        }
    }

    @objc func toggle() {
        if running {
            running = false
            btn.title = "连接"
            status.stringValue = "已断开"
            DispatchQueue.global().async { self.core.down() }
            return
        }
        running = true
        btn.title = "断开"
        status.stringValue = "🟡 正在连接…"
        let sub = subField.stringValue
        UserDefaults.standard.set(sub, forKey: "sub")
        DispatchQueue.global().async {
            self.core.up(sub)
            let ok = portOpen(MIXED)
            DispatchQueue.main.async {
                self.status.stringValue = ok ? "🟢 正常上网中" : "🔴 没连上"
                logToFile("connect result port\(MIXED)=\(ok)")
            }
        }
    }

    @objc func bye() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let del = AppDelegate()
app.delegate = del
app.setActivationPolicy(.regular)
app.run()
