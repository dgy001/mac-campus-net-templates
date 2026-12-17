import Foundation
import Darwin

let PROXY_PORT: UInt16 = 3133
let RELAY_URL = "https://your-relay.example.com"
let MAX_CONN = 24
let IDLE_LIMIT: Double = 15
let LISTEN_HOST = "127.0.0.1"

func log(_ s: String) {
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
}

final class Relay {
    let base = URL(string: RELAY_URL)!
    let sess: URLSession
    init() {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.httpMaximumConnectionsPerHost = 32
        cfg.timeoutIntervalForRequest = 20
        cfg.connectionProxyDictionary = [:]
        cfg.connectionProxyDictionary = [:]
        sess = URLSession(configuration: cfg)
    }
    private func url(_ path: String, _ items: [URLQueryItem]) -> URL {
        var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        c.queryItems = items
        return c.url!
    }
    func open(_ host: String, _ port: Int) -> String? {
        var r = URLRequest(url: url("t/open", [URLQueryItem(name: "target", value: "\(host):\(port)")]))
        r.httpMethod = "POST"
        var sid: String?
        let sem = DispatchSemaphore(value: 0)
        sess.dataTask(with: r) { d, resp, _ in
            if let d = d, (resp as? HTTPURLResponse)?.statusCode == 200,
               let j = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any],
               let s = j["sid"] as? String { sid = s }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 20)
        return sid
    }
    func write(_ sid: String, _ data: Data) -> Bool {
        var r = URLRequest(url: url("t/write", [URLQueryItem(name: "sid", value: sid)]))
        r.httpMethod = "POST"
        r.httpBody = data
        var ok = false
        let sem = DispatchSemaphore(value: 0)
        sess.dataTask(with: r) { _, resp, e in
            ok = e == nil && ((resp as? HTTPURLResponse)?.statusCode ?? 0) == 200
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 20)
        return ok
    }
    func poll(_ sid: String) -> (Data, Bool) {
        var r = URLRequest(url: url("t/poll", [URLQueryItem(name: "sid", value: sid)]))
        r.timeoutInterval = 20
        var data = Data()
        var closed = false
        let sem = DispatchSemaphore(value: 0)
        sess.dataTask(with: r) { d, _, e in
            if e != nil { closed = true }
            else if let d = d, let j = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] {
                if let b = j["data"] as? String, let raw = Data(base64Encoded: b) { data = raw }
                closed = (j["closed"] as? Bool) ?? false
            } else { closed = true }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 25)
        return (data, closed)
    }
}

final class Session {
    let sid: String
    let fd: Int32
    var lastActive = Date()
    var closed = false
    init(_ sid: String, _ fd: Int32) { self.sid = sid; self.fd = fd }
}

let lock = NSLock()
var live: [String: Session] = [:]
let gate = DispatchSemaphore(value: MAX_CONN)

func writeAll(_ fd: Int32, _ data: Data) -> Bool {
    var off = 0
    let n = data.count
    return data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) -> Bool in
        guard let base = raw.baseAddress else { return false }
        while off < n {
            let w = send(fd, base.advanced(by: off), n - off, 0)
            if w <= 0 { return false }
            off += w
        }
        return true
    }
}

func readSome(_ fd: Int32, _ max: Int = 32768) -> Data? {
    var buf = [UInt8](repeating: 0, count: max)
    let n = recv(fd, &buf, max, 0)
    if n <= 0 { return nil }
    return Data(buf[0..<n])
}

func handle(_ client: Int32, _ relay: Relay) {
    defer { close(client) }
    var head = Data()
    while head.count < 16384 {
        guard let chunk = readSome(client) else { return }
        head.append(chunk)
        if head.range(of: Data("\r\n\r\n".utf8)) != nil { break }
    }
    guard let text = String(data: head, encoding: .utf8),
          let firstLine = text.components(separatedBy: "\r\n").first else { return }
    let parts = firstLine.split(separator: " ")
    guard parts.count >= 2 else { return }
    let method = String(parts[0])
    let target = String(parts[1])

    var host = ""
    var port = 443
    var isConnect = false

    if method == "CONNECT" {
        isConnect = true
        let hp = target.split(separator: ":")
        host = String(hp[0])
        if hp.count > 1 { port = Int(hp[1]) ?? 443 }
    } else if let u = URL(string: target), let h = u.host {
        host = h
        port = u.port ?? (u.scheme == "http" ? 80 : 443)
    } else {
        let sp = target.split(separator: ":")
        host = sp.first.map(String.init) ?? ""
        if sp.count > 1 { port = Int(sp.last!) ?? 443 }
    }
    guard !host.isEmpty else { return }

    guard let sid = relay.open(host, port) else {
        _ = writeAll(client, Data("HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n".utf8))
        log("open failed \(host):\(port)")
        return
    }
    let s = Session(sid, client)
    lock.lock(); live[sid] = s; lock.unlock()
    log("open \(host):\(port) sid=\(sid.prefix(6))")

    if isConnect {
        guard writeAll(client, Data("HTTP/1.1 200 Connection Established\r\n\r\n".utf8)) else { return }
    } else if !relay.write(sid, head) { return }

    let done = DispatchSemaphore(value: 0)
    Thread.detachNewThread {
        defer { done.signal() }
        while !s.closed {
            let (d, closed) = relay.poll(sid)
            if !d.isEmpty {
                s.lastActive = Date()
                if !writeAll(client, d) { break }
            }
            if closed { break }
        }
        s.closed = true
        shutdown(client, SHUT_RDWR)
    }

    while !s.closed {
        guard let d = readSome(client) else { break }
        s.lastActive = Date()
        if !relay.write(sid, d) { break }
    }
    s.closed = true
    lock.lock(); live.removeValue(forKey: sid); lock.unlock()
    _ = done.wait(timeout: .now() + 1)
}

func startReaper() {
    Thread.detachNewThread {
        while true {
            Thread.sleep(forTimeInterval: 5)
            let now = Date()
            lock.lock()
            let stale = live.values.filter { now.timeIntervalSince($0.lastActive) > IDLE_LIMIT }
            for s in stale { live.removeValue(forKey: s.sid) }
            lock.unlock()
            for s in stale {
                s.closed = true
                shutdown(s.fd, SHUT_RDWR)
                log("reap idle sid=\(s.sid.prefix(6))")
            }
        }
    }
}

func main() {
    signal(SIGPIPE, SIG_IGN)
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    guard fd >= 0 else { log("socket failed"); exit(1) }
    var yes: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = PROXY_PORT.bigEndian
    addr.sin_addr.s_addr = inet_addr(LISTEN_HOST)
    let br = withUnsafePointer(to: &addr) { p -> Int32 in
        p.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
    }
    guard br == 0 else { log("bind failed \(errno)"); exit(1) }
    guard listen(fd, 128) == 0 else { log("listen failed"); exit(1) }
    let relay = Relay()
    startReaper()
    log("qwclient listening \(LISTEN_HOST):\(PROXY_PORT) max=\(MAX_CONN) idle=\(Int(IDLE_LIMIT))s")
    while true {
        var ca = sockaddr_in()
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        let c = withUnsafeMutablePointer(to: &ca) { p -> Int32 in
            p.withMemoryRebound(to: sockaddr.self, capacity: 1) { accept(fd, $0, &len) }
        }
        if c < 0 { continue }
        var nd: Int32 = 1
        setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &nd, socklen_t(MemoryLayout<Int32>.size))
        gate.wait()
        Thread.detachNewThread {
            defer { gate.signal() }
            handle(c, relay)
        }
    }
}

main()
