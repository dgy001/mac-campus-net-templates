import AppKit
import Network
import SystemConfiguration

struct NetworkStatus {
    let path: NWPath
    let proxy: [String: Any]

    var connected: Bool { path.status == .satisfied }

    var title: String {
        if !connected { return "当前没有可用的网络连接" }
        if path.usesInterfaceType(.wiredEthernet) { return "已连接有线网络" }
        if path.usesInterfaceType(.wifi) { return "已连接 Wi-Fi" }
        return "本机网络已连接"
    }

    var proxyTitle: String {
        let keys: [(String, String)] = [
            ("ProxyAutoConfigEnable", "PAC"), ("ProxyAutoDiscoveryEnable", "自动发现"),
            ("HTTPEnable", "HTTP"), ("HTTPSEnable", "HTTPS"), ("SOCKSEnable", "SOCKS")
        ]
        let enabled = keys.compactMap { key, label in
            (proxy[key] as? NSNumber)?.boolValue == true ? label : nil
        }
        return enabled.isEmpty ? "系统网页代理未开启" : "系统网页代理已开启（" + enabled.joined(separator: "、") + "）"
    }
}

final class MenuController: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let monitor = NWPathMonitor()
    private let queue = DispatchQueue(label: "campusnet.network-status")
    private var item: NSStatusItem!
    private var path: NWPath?
    private let connection = NSMenuItem(title: "正在读取连接状态…", action: nil, keyEquivalent: "")
    private let proxies = NSMenuItem(title: "正在读取系统代理…", action: nil, keyEquivalent: "")
    private let checkingBuild = CommandLine.arguments.contains("--check-menu")

    func applicationDidFinishLaunching(_ notification: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "网络"
        let menu = NSMenu()
        menu.delegate = self
        menu.addItem(connection)
        menu.addItem(proxies)
        menu.addItem(.separator())
        let settings = menu.addItem(withTitle: "打开网络设置…", action: #selector(openNetworkSettings), keyEquivalent: "")
        settings.target = self
        let quit = menu.addItem(withTitle: "退出网络助手", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        quit.target = NSApp
        item.menu = menu
        monitor.pathUpdateHandler = { [weak self] path in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.path = path
                self.refresh()
                if self.checkingBuild {
                    print(self.connection.title, self.proxies.title)
                    NSApp.terminate(nil)
                }
            }
        }
        monitor.start(queue: queue)
    }

    func menuWillOpen(_ menu: NSMenu) { refresh() }

    private func refresh() {
        guard let path = path else { return }
        let proxy = SCDynamicStoreCopyProxies(nil) as? [String: Any]
        let status = NetworkStatus(path: path, proxy: proxy ?? [:])
        connection.title = status.title
        proxies.title = proxy == nil ? "暂时无法读取系统代理设置" : status.proxyTitle
        let symbol = status.connected ? "network" : "exclamationmark.circle"
        item.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: status.title)
        item.button?.image?.isTemplate = true
        item.button?.toolTip = status.title
    }

    @objc private func openNetworkSettings() {
        guard let url = URL(string: "x-apple.systempreferences:com.apple.Network-Settings.extension"),
              NSWorkspace.shared.open(url) else {
            let alert = NSAlert()
            alert.messageText = "请从苹果菜单打开「系统设置」，然后选择「网络」。"
            alert.runModal()
            return
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        monitor.cancel()
    }
}

let application = NSApplication.shared
let controller = MenuController()
application.setActivationPolicy(.accessory)
application.delegate = controller
application.run()
