package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type RelayStatus struct {
	Name           string `json:"name"`
	URL            string `json:"url"`
	HasKey         bool   `json:"has_key"`
	Rev            int    `json:"rev"`
	CooldownSec    int    `json:"cooldown_sec"`
	CooldownReason string `json:"cooldown_reason,omitempty"`
	ResolvedIP     string `json:"resolved_ip,omitempty"`
}

type relayRuntime struct {
	entry          RelayEntry
	hostname       string
	port           string
	isHTTPS        bool
	basePath       string
	mu             sync.Mutex
	cookies        map[string]string
	rev            int
	lastDetectAt   time.Time
	cooldownUntil  time.Time
	cooldownReason string
	resolvedIP     string
	resolvedAt     time.Time
	transport      *http.Transport
	client         *http.Client
}

type RelayPool struct {
	mu              sync.RWMutex
	relays          []*relayRuntime
	campusDNS       []string
	publicDNS       []string
	blockedPrefixes []string
	noBypass        bool
	logf            func(string, ...any)
}

func NewRelayPool(entries []RelayEntry, campusDNS, publicDNS, blockedPrefixes []string, noBypass bool, logf func(string, ...any)) *RelayPool {
	if logf == nil {
		logf = func(string, ...any) {}
	}
	p := &RelayPool{
		campusDNS:       append([]string(nil), campusDNS...),
		publicDNS:       append([]string(nil), publicDNS...),
		blockedPrefixes: append([]string(nil), blockedPrefixes...),
		noBypass:        noBypass,
		logf:            logf,
	}
	p.SetRelays(entries, campusDNS, publicDNS, blockedPrefixes)
	return p
}

func (p *RelayPool) SetRelays(entries []RelayEntry, campusDNS, publicDNS, blockedPrefixes []string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(campusDNS) > 0 {
		p.campusDNS = append([]string(nil), campusDNS...)
	}
	if len(publicDNS) > 0 {
		p.publicDNS = append([]string(nil), publicDNS...)
	}
	if len(blockedPrefixes) > 0 {
		p.blockedPrefixes = append([]string(nil), blockedPrefixes...)
	}

	list := make([]*relayRuntime, 0, len(entries))
	for i, e := range entries {
		u, err := url.Parse(strings.TrimRight(strings.TrimSpace(e.URL), "/"))
		if err != nil || u.Host == "" {
			continue
		}
		isHTTPS := u.Scheme == "https"
		host := u.Hostname()
		port := u.Port()
		if port == "" {
			if isHTTPS {
				port = "443"
			} else {
				port = "80"
			}
		}
		name := e.Name
		if name == "" {
			name = fmt.Sprintf("relay-%d", i+1)
		}
		rr := &relayRuntime{
			entry: RelayEntry{
				Name: name,
				URL:  strings.TrimRight(u.String(), "/"),
				Key:  strings.TrimSpace(e.Key),
			},
			hostname: host,
			port:     port,
			isHTTPS:  isHTTPS,
			basePath: strings.TrimRight(u.Path, "/"),
			cookies:  make(map[string]string),
		}
		if net.ParseIP(host) != nil {
			rr.resolvedIP = host
			rr.resolvedAt = time.Now()
		}
		rr.transport = p.buildTransport(rr)
		rr.client = &http.Client{Transport: rr.transport}
		list = append(list, rr)
	}
	p.relays = list
}

func (p *RelayPool) Count() int {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return len(p.relays)
}

func (p *RelayPool) StatusList() []RelayStatus {
	p.mu.RLock()
	relays := append([]*relayRuntime(nil), p.relays...)
	p.mu.RUnlock()

	now := time.Now()
	out := make([]RelayStatus, 0, len(relays))
	for _, r := range relays {
		r.mu.Lock()
		cd := 0
		if r.cooldownUntil.After(now) {
			cd = int(r.cooldownUntil.Sub(now).Seconds()) + 1
		}
		out = append(out, RelayStatus{
			Name:           r.entry.Name,
			URL:            r.entry.URL,
			HasKey:         r.entry.Key != "",
			Rev:            r.rev,
			CooldownSec:    cd,
			CooldownReason: r.cooldownReason,
			ResolvedIP:     r.resolvedIP,
		})
		r.mu.Unlock()
	}
	return out
}

func (p *RelayPool) buildTransport(r *relayRuntime) *http.Transport {
	tr := &http.Transport{
		MaxIdleConns:        64,
		MaxIdleConnsPerHost: 32,
		IdleConnTimeout:     60 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			ip, err := p.resolveRelayIP(ctx, r)
			if err != nil {
				return nil, err
			}
			dialer := &net.Dialer{Timeout: 8 * time.Second, KeepAlive: 30 * time.Second}
			return dialer.DialContext(ctx, "tcp", net.JoinHostPort(ip, r.port))
		},
	}
	if r.isHTTPS {
		tr.TLSClientConfig = &tls.Config{
			ServerName: r.hostname,
			MinVersion: tls.VersionTLS12,
		}
	}
	return tr
}

func (p *RelayPool) isBlockedIP(ip string) bool {
	p.mu.RLock()
	prefixes := p.blockedPrefixes
	p.mu.RUnlock()
	for _, pref := range prefixes {
		if pref != "" && strings.HasPrefix(ip, pref) {
			return true
		}
	}
	return false
}

func resolveWithDNSServer(ctx context.Context, hostname, dnsIP string, timeout time.Duration) []string {
	dCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	resolver := &net.Resolver{
		PreferGo: true,
		Dial: func(ctx context.Context, network, address string) (net.Conn, error) {
			d := net.Dialer{Timeout: timeout}
			return d.DialContext(ctx, "udp", net.JoinHostPort(dnsIP, "53"))
		},
	}
	ips, err := resolver.LookupIP(dCtx, "ip4", hostname)
	if err != nil {
		return nil
	}
	out := make([]string, 0, len(ips))
	for _, ip := range ips {
		out = append(out, ip.String())
	}
	return out
}

func (p *RelayPool) resolveRelayIP(ctx context.Context, r *relayRuntime) (string, error) {
	if net.ParseIP(r.hostname) != nil {
		return r.hostname, nil
	}
	r.mu.Lock()
	if r.resolvedIP != "" && time.Since(r.resolvedAt) < 5*time.Minute {
		ip := r.resolvedIP
		r.mu.Unlock()
		return ip, nil
	}
	r.mu.Unlock()

	p.mu.RLock()
	campusDNS := append([]string(nil), p.campusDNS...)
	publicDNS := append([]string(nil), p.publicDNS...)
	p.mu.RUnlock()

	var chosen, source string
	var anyCampus, anyPublic string

	for _, srv := range campusDNS {
		addrs := resolveWithDNSServer(ctx, r.hostname, srv, 1*time.Second)
		for _, a := range addrs {
			if anyCampus == "" {
				anyCampus = a
			}
			if !p.isBlockedIP(a) {
				chosen = a
				source = "campus-dns@" + srv
				break
			}
		}
		if chosen != "" {
			break
		}
	}
	if chosen == "" {
		for _, srv := range publicDNS {
			addrs := resolveWithDNSServer(ctx, r.hostname, srv, 1500*time.Millisecond)
			for _, a := range addrs {
				if anyPublic == "" {
					anyPublic = a
				}
				if !p.isBlockedIP(a) {
					chosen = a
					source = "public-dns@" + srv
					break
				}
			}
			if chosen != "" {
				break
			}
		}
	}
	if chosen == "" && anyCampus != "" {
		chosen = anyCampus
		source = "campus-dns-any"
	} else if chosen == "" && anyPublic != "" {
		chosen = anyPublic
		source = "public-dns-any"
	} else if chosen == "" {
		ips, err := net.DefaultResolver.LookupIP(ctx, "ip4", r.hostname)
		if err != nil || len(ips) == 0 {
			return "", fmt.Errorf("DNS lookup failed for %s: %v", r.hostname, err)
		}
		chosen = ips[0].String()
		source = "system-dns"
	}

	r.mu.Lock()
	r.resolvedIP = chosen
	r.resolvedAt = time.Now()
	r.mu.Unlock()
	p.logf("[tunnel] resolved %s -> %s (via %s)", r.hostname, chosen, source)
	return chosen, nil
}

func (p *RelayPool) activeRelay() *relayRuntime {
	p.mu.RLock()
	relays := append([]*relayRuntime(nil), p.relays...)
	p.mu.RUnlock()
	if len(relays) == 0 {
		return nil
	}
	now := time.Now()
	for _, r := range relays {
		r.mu.Lock()
		ok := !r.cooldownUntil.After(now)
		r.mu.Unlock()
		if ok {
			return r
		}
	}
	sort.Slice(relays, func(i, j int) bool {
		relays[i].mu.Lock()
		ti := relays[i].cooldownUntil
		relays[i].mu.Unlock()
		relays[j].mu.Lock()
		tj := relays[j].cooldownUntil
		relays[j].mu.Unlock()
		return ti.Before(tj)
	})
	return relays[0]
}

func (p *RelayPool) markCooldown(r *relayRuntime, dur time.Duration, reason string) {
	r.mu.Lock()
	already := r.cooldownUntil.After(time.Now())
	r.cooldownUntil = time.Now().Add(dur)
	r.cooldownReason = reason
	if net.ParseIP(r.hostname) == nil {
		r.resolvedIP = ""
		r.resolvedAt = time.Time{}
	}
	tr := r.transport
	r.mu.Unlock()
	if tr != nil {
		tr.CloseIdleConnections()
	}
	if !already {
		p.logf("[tunnel] relay %s (%s) cooldown %ds: %s", r.entry.Name, r.hostname, int(dur.Seconds()), reason)
	}
}

func (p *RelayPool) doRelayReq(ctx context.Context, r *relayRuntime, method, reqPath string, body []byte, contentType string, timeout time.Duration) (*http.Response, error) {
	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	var bodyReader io.Reader
	if body != nil {
		bodyReader = bytes.NewReader(body)
	}
	fullURL := r.entry.URL + reqPath
	req, err := http.NewRequestWithContext(reqCtx, method, fullURL, bodyReader)
	if err != nil {
		return nil, err
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}

	r.mu.Lock()
	if r.entry.Key != "" && strings.HasPrefix(reqPath, "/t/") {
		req.Header.Set("x-tunnel-key", r.entry.Key)
	}
	if len(r.cookies) > 0 {
		parts := make([]string, 0, len(r.cookies))
		for k, v := range r.cookies {
			parts = append(parts, k+"="+v)
		}
		req.Header.Set("Cookie", strings.Join(parts, "; "))
	}
	client := r.client
	r.mu.Unlock()

	resp, err := client.Do(req)
	if err != nil {
		r.mu.Lock()
		if net.ParseIP(r.hostname) == nil {
			r.resolvedIP = ""
			r.resolvedAt = time.Time{}
		}
		r.mu.Unlock()
		return nil, err
	}

	if setCookies := resp.Cookies(); len(setCookies) > 0 {
		r.mu.Lock()
		for _, c := range setCookies {
			if c.Name != "" {
				r.cookies[c.Name] = c.Value
			}
		}
		r.mu.Unlock()
	}

	if resp.StatusCode == 429 {
		p.markCooldown(r, 30*time.Minute, "HTTP 429 quota exhausted")
	} else if resp.StatusCode == 403 && strings.HasPrefix(reqPath, "/t/") {
		p.markCooldown(r, 10*time.Minute, "HTTP 403 unauthorized")
	}
	return resp, nil
}

func (p *RelayPool) doStreamReq(ctx context.Context, r *relayRuntime, reqPath string, timeout time.Duration) (*http.Response, context.CancelFunc, error) {
	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, r.entry.URL+reqPath, nil)
	if err != nil {
		cancel()
		return nil, nil, err
	}
	r.mu.Lock()
	if r.entry.Key != "" && strings.HasPrefix(reqPath, "/t/") {
		req.Header.Set("x-tunnel-key", r.entry.Key)
	}
	if len(r.cookies) > 0 {
		parts := make([]string, 0, len(r.cookies))
		for k, v := range r.cookies {
			parts = append(parts, k+"="+v)
		}
		req.Header.Set("Cookie", strings.Join(parts, "; "))
	}
	client := r.client
	r.mu.Unlock()

	resp, err := client.Do(req)
	if err != nil {
		cancel()
		r.mu.Lock()
		if net.ParseIP(r.hostname) == nil {
			r.resolvedIP = ""
			r.resolvedAt = time.Time{}
		}
		r.mu.Unlock()
		return nil, nil, err
	}
	if setCookies := resp.Cookies(); len(setCookies) > 0 {
		r.mu.Lock()
		for _, c := range setCookies {
			if c.Name != "" {
				r.cookies[c.Name] = c.Value
			}
		}
		r.mu.Unlock()
	}
	if resp.StatusCode == 429 {
		p.markCooldown(r, 30*time.Minute, "HTTP 429 quota exhausted")
	} else if resp.StatusCode == 403 && strings.HasPrefix(reqPath, "/t/") {
		p.markCooldown(r, 10*time.Minute, "HTTP 403 unauthorized")
	}
	return resp, cancel, nil
}

func (p *RelayPool) detectRelay(ctx context.Context, target *relayRuntime) *relayRuntime {
	p.mu.RLock()
	candidates := append([]*relayRuntime(nil), p.relays...)
	p.mu.RUnlock()
	if target != nil {
		candidates = []*relayRuntime{target}
	}
	now := time.Now()
	for _, r := range candidates {
		r.mu.Lock()
		cd := r.cooldownUntil.After(now)
		r.lastDetectAt = now
		r.mu.Unlock()
		if target == nil && cd {
			continue
		}
		resp, err := p.doRelayReq(ctx, r, http.MethodGet, "/t/info", nil, "", 8*time.Second)
		if err != nil {
			r.mu.Lock()
			r.rev = 0
			r.mu.Unlock()
			p.logf("[tunnel] detectRelay %s failed: %v", r.entry.Name, err)
			continue
		}
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
		resp.Body.Close()
		if resp.StatusCode == 429 || resp.StatusCode == 403 {
			continue
		}
		var info struct {
			OK       bool   `json:"ok"`
			Rev      int    `json:"rev"`
			Instance string `json:"instance"`
		}
		if err := json.Unmarshal(raw, &info); err != nil {
			p.logf("[tunnel] detectRelay %s invalid JSON (HTTP %d)", r.entry.Name, resp.StatusCode)
			continue
		}
		r.mu.Lock()
		r.rev = info.Rev
		r.mu.Unlock()
		p.logf("[tunnel] relay %s (%s) ok: rev=%d instance=%s", r.entry.Name, r.hostname, info.Rev, info.Instance)
		if target == nil {
			return r
		}
	}
	return p.activeRelay()
}

type relayHTTPError struct {
	status int
	msg    string
}

func (e *relayHTTPError) Error() string { return e.msg }

func (p *RelayPool) openSession(ctx context.Context, r *relayRuntime, target string, first []byte) (string, bool, error) {
	r.mu.Lock()
	rev := r.rev
	r.mu.Unlock()
	merged := len(first) > 0 && rev >= 26
	method := http.MethodGet
	var body []byte
	if merged {
		method = http.MethodPost
		body = first
	}
	resp, err := p.doRelayReq(ctx, r, method, "/t/open?target="+url.QueryEscape(target), body, "application/octet-stream", 15*time.Second)
	if err != nil {
		return "", false, err
	}
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	resp.Body.Close()

	if resp.StatusCode == 429 || resp.StatusCode == 403 {
		return "", false, &relayHTTPError{status: resp.StatusCode, msg: fmt.Sprintf("relay %s HTTP %d", r.entry.Name, resp.StatusCode)}
	}
	var j struct {
		SID   string `json:"sid"`
		Error string `json:"error"`
	}
	if err := json.Unmarshal(raw, &j); err != nil {
		return "", false, &relayHTTPError{status: resp.StatusCode, msg: fmt.Sprintf("relay returned HTTP %d HTML/error for %s", resp.StatusCode, target)}
	}
	if j.SID == "" {
		return "", false, fmt.Errorf("open failed: %s", string(raw))
	}
	return j.SID, merged, nil
}

func (p *RelayPool) TestRelays(ctx context.Context) []RelayStatus {
	p.mu.RLock()
	relays := append([]*relayRuntime(nil), p.relays...)
	p.mu.RUnlock()
	for _, r := range relays {
		p.detectRelay(ctx, r)
	}
	return p.StatusList()
}

func (p *RelayPool) ServeHTTPProxy(ctx context.Context, listenAddr string) (*http.Server, error) {
	p.detectRelay(ctx, nil)
	ln, err := net.Listen("tcp", listenAddr)
	if err != nil {
		return nil, err
	}

	srv := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
			if req.Method == http.MethodConnect {
				p.handleConnect(ctx, w, req)
				return
			}
			p.handleHTTP(ctx, w, req)
		}),
	}
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			p.logf("[tunnel] HTTP proxy stopped: %v", err)
		}
	}()
	p.logf("[tunnel] HTTP proxy listening on %s", listenAddr)
	return srv, nil
}

func (p *RelayPool) handleConnect(ctx context.Context, w http.ResponseWriter, req *http.Request) {
	target := req.Host
	if target == "" {
		target = req.URL.Host
	}
	host, _, err := net.SplitHostPort(target)
	if err != nil {
		http.Error(w, "bad CONNECT target", http.StatusBadRequest)
		return
	}
	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "hijack unsupported", http.StatusInternalServerError)
		return
	}
	clientConn, bufRW, err := hj.Hijack()
	if err != nil {
		return
	}

	if !p.noBypass && isDirectHost(host) {
		up, derr := net.DialTimeout("tcp", target, 3*time.Second)
		if derr != nil {
			_, _ = clientConn.Write([]byte("HTTP/1.1 502 Bad Gateway\r\n\r\n"))
			clientConn.Close()
			return
		}
		_, _ = clientConn.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
		spliceConns(clientConn, bufRW, up)
		return
	}

	_, _ = clientConn.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
	var initial []byte
	if bufRW.Reader.Buffered() > 0 {
		initial = make([]byte, bufRW.Reader.Buffered())
		_, _ = io.ReadFull(bufRW, initial)
	} else {
		_ = clientConn.SetReadDeadline(time.Now().Add(12 * time.Millisecond))
		tmp := make([]byte, 4096)
		n, _ := clientConn.Read(tmp)
		_ = clientConn.SetReadDeadline(time.Time{})
		if n > 0 {
			initial = tmp[:n]
		}
	}
	p.relayConn(ctx, clientConn, target, initial, "CONNECT "+target)
}

func (p *RelayPool) handleHTTP(ctx context.Context, w http.ResponseWriter, req *http.Request) {
	u := req.URL
	if u == nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		http.Error(w, "proxy expects an absolute http/https URL", http.StatusBadRequest)
		return
	}
	port := u.Port()
	if port == "" {
		if u.Scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	target := net.JoinHostPort(u.Hostname(), port)
	bodyBytes, _ := io.ReadAll(io.LimitReader(req.Body, 4*1024*1024))
	req.Body.Close()

	var headBuf bytes.Buffer
	pathPart := u.RequestURI()
	if pathPart == "" {
		pathPart = "/"
	}
	fmt.Fprintf(&headBuf, "%s %s HTTP/1.1\r\n", req.Method, pathPart)
	for k, vals := range req.Header {
		lk := strings.ToLower(k)
		if lk == "host" || lk == "connection" || lk == "proxy-connection" {
			continue
		}
		for _, v := range vals {
			fmt.Fprintf(&headBuf, "%s: %s\r\n", k, v)
		}
	}
	fmt.Fprintf(&headBuf, "Host: %s\r\nConnection: close\r\n\r\n", u.Host)
	if len(bodyBytes) > 0 {
		headBuf.Write(bodyBytes)
	}

	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "hijack unsupported", http.StatusInternalServerError)
		return
	}
	clientConn, bufRW, err := hj.Hijack()
	if err != nil {
		return
	}

	if !p.noBypass && isDirectHost(u.Hostname()) {
		up, derr := net.DialTimeout("tcp", target, 3*time.Second)
		if derr != nil {
			_, _ = clientConn.Write([]byte("HTTP/1.1 502 Bad Gateway\r\n\r\nbypass route failed\n"))
			clientConn.Close()
			return
		}
		_, _ = up.Write(headBuf.Bytes())
		spliceConns(clientConn, bufRW, up)
		return
	}

	p.relayConn(ctx, clientConn, target, headBuf.Bytes(), req.Method+" "+u.String())
}

func (p *RelayPool) relayConn(ctx context.Context, local net.Conn, target string, initial []byte, label string) {
	defer local.Close()
	r := p.activeRelay()
	if r == nil {
		p.logf("[tunnel] no relays configured for %s", target)
		return
	}
	r.mu.Lock()
	needDetect := r.rev == 0 && time.Since(r.lastDetectAt) > 30*time.Second
	r.mu.Unlock()
	if needDetect {
		p.detectRelay(ctx, r)
		if nextR := p.activeRelay(); nextR != nil && nextR != r {
			r = nextR
			r.mu.Lock()
			needDetect2 := r.rev == 0 && time.Since(r.lastDetectAt) > 30*time.Second
			r.mu.Unlock()
			if needDetect2 {
				p.detectRelay(ctx, r)
			}
		}
	}

	sid, merged, err := p.openSession(ctx, r, target, initial)
	if err != nil {
		r2 := p.activeRelay()
		if r2 != nil && r2 != r {
			r2.mu.Lock()
			ready := !r2.cooldownUntil.After(time.Now())
			r2Rev := r2.rev
			r2.mu.Unlock()
			if ready {
				p.logf("[tunnel] open %s on %s failed (%v); failing over to %s", target, r.entry.Name, err, r2.entry.Name)
				r = r2
				if r2Rev == 0 {
					p.detectRelay(ctx, r)
				}
				sid, merged, err = p.openSession(ctx, r, target, initial)
			}
		}
		if err != nil {
			p.logf("[tunnel] open %s failed: %v", target, err)
			return
		}
	}

	p.logf("[tunnel] session %s via %s -> %s (%s)%s", sid, r.entry.Name, target, label, func() string {
		if merged {
			return " [merged]"
		}
		return ""
	}())

	var sidMu sync.Mutex
	getSID := func() string {
		sidMu.Lock()
		defer sidMu.Unlock()
		return sid
	}
	setSID := func(s string) {
		sidMu.Lock()
		sid = s
		sidMu.Unlock()
	}

	sessCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	// Writer goroutine: local -> /t/write
	writeDone := make(chan struct{})
	go func() {
		defer close(writeDone)
		if len(initial) > 0 && !merged {
			resp, werr := p.doRelayReq(sessCtx, r, http.MethodPost, "/t/write?sid="+url.QueryEscape(getSID()), initial, "application/octet-stream", 15*time.Second)
			if werr == nil {
				_, _ = io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
			}
		}
		buf := make([]byte, 32*1024)
		for {
			n, rerr := local.Read(buf)
			fin := rerr != nil
			if n > 0 || fin {
				var chunk []byte
				if n > 0 {
					chunk = append([]byte(nil), buf[:n]...)
				}
				curSID := getSID()
				q := "/t/write?sid=" + url.QueryEscape(curSID)
				if fin {
					q += "&fin=1"
				}
				resp, werr := p.doRelayReq(sessCtx, r, http.MethodPost, q, chunk, "application/octet-stream", 15*time.Second)
				if werr != nil {
					if !fin {
						p.logf("[tunnel] write %s (%s) error: %v", curSID, target, werr)
					}
					if fin {
						return
					}
					time.Sleep(300 * time.Millisecond)
					continue
				}
				_, _ = io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
				if resp.StatusCode == 429 || resp.StatusCode == 403 {
					cancel()
					return
				}
				if resp.StatusCode == 404 && !fin {
					if newSID, _, oerr := p.openSession(sessCtx, r, target, nil); oerr == nil {
						setSID(newSID)
					}
				}
			}
			if fin {
				return
			}
		}
	}()

	// Reader loop: /t/stream -> local
	streamErrs := 0
	for sessCtx.Err() == nil {
		curSID := getSID()
		resp, sCancel, serr := p.doStreamReq(sessCtx, r, "/t/stream?sid="+url.QueryEscape(curSID)+"&sec=50", 65*time.Second)
		if serr != nil {
			if sessCtx.Err() != nil {
				break
			}
			streamErrs++
			p.logf("[tunnel] stream %s (%s) error (%d): %v", curSID, target, streamErrs, serr)
			if streamErrs >= 3 {
				break
			}
			time.Sleep(1 * time.Second)
			continue
		}
		if resp.StatusCode == 429 || resp.StatusCode == 403 {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			sCancel()
			break
		}
		if resp.StatusCode == 404 {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			sCancel()
			newSID, _, oerr := p.openSession(sessCtx, r, target, nil)
			if oerr != nil {
				break
			}
			setSID(newSID)
			streamErrs = 0
			continue
		}
		_, copyErr := io.Copy(local, resp.Body)
		resp.Body.Close()
		sCancel()
		if copyErr != nil && sessCtx.Err() == nil {
			streamErrs++
			p.logf("[tunnel] stream copy %s (%s) error (%d): %v", curSID, target, streamErrs, copyErr)
			if streamErrs >= 3 {
				break
			}
			time.Sleep(500 * time.Millisecond)
			continue
		}
		streamErrs = 0

		pr, perr := p.doRelayReq(sessCtx, r, http.MethodGet, "/t/poll?sid="+url.QueryEscape(getSID())+"&wait=0", nil, "", 10*time.Second)
		if perr != nil {
			continue
		}
		praw, _ := io.ReadAll(io.LimitReader(pr.Body, 16*1024))
		pr.Body.Close()
		var pj struct {
			Closed bool `json:"closed"`
		}
		if json.Unmarshal(praw, &pj) == nil && pj.Closed {
			break
		}
	}
	cancel()
	<-writeDone
}

func spliceConns(client net.Conn, bufRW *bufio.ReadWriter, upstream net.Conn) {
	defer client.Close()
	defer upstream.Close()
	if bufRW != nil && bufRW.Reader.Buffered() > 0 {
		pre := make([]byte, bufRW.Reader.Buffered())
		if _, err := io.ReadFull(bufRW, pre); err == nil {
			_, _ = upstream.Write(pre)
		}
	}
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		_, _ = io.Copy(upstream, client)
		if tc, ok := upstream.(*net.TCPConn); ok {
			_ = tc.CloseWrite()
		}
	}()
	go func() {
		defer wg.Done()
		_, _ = io.Copy(client, upstream)
		if tc, ok := client.(*net.TCPConn); ok {
			_ = tc.CloseWrite()
		}
	}()
	wg.Wait()
}

var directCampusSuffixes = []string{
	"campus.example.edu", "campus-internal.example.edu", "yuque.com",
	"dingtalk.com", "dingtalkapps.com",
	"aliyuncs.com", "aliyun.com", "alicloudapi.com", "alibabadns.com", "kunlunaq.com", "alicdn.com",
	"relay.example.cn", "relay.example.net", "relay.example.com",
}

func isDirectHost(host string) bool {
	h := strings.ToLower(strings.TrimSuffix(strings.TrimSpace(host), "."))
	if h == "" || h == "localhost" || !strings.Contains(h, ".") {
		return true
	}
	if strings.HasSuffix(h, ".local") || strings.HasSuffix(h, ".lan") || strings.HasSuffix(h, ".internal") || strings.HasSuffix(h, ".intranet") {
		return true
	}
	if ip := net.ParseIP(h); ip != nil {
		if ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() {
			return true
		}
		if ip.To4() == nil {
			return true
		}
		return false
	}
	for _, s := range directCampusSuffixes {
		if h == s || strings.HasSuffix(h, "."+s) {
			return true
		}
	}
	return false
}

func parsePort(portStr string, fallback int) int {
	n, err := strconv.Atoi(portStr)
	if err != nil || n <= 0 {
		return fallback
	}
	return n
}
