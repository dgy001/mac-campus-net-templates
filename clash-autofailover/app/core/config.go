package main

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

type RelayEntry struct {
	Name string `json:"name"`
	URL  string `json:"url"`
	Key  string `json:"key"`
}

type AppConfig struct {
	Mode                  string   `json:"mode"` // "pac" or "clash"
	Override              string   `json:"override"` // "auto", "on", "off"
	BackupProfile         string   `json:"backup_profile"`
	PreferredNodePatterns []string `json:"preferred_node_patterns"`
	MaxBackupNodes        int      `json:"max_backup_nodes"`
	VPNServiceName        string   `json:"vpn_service_name"`
	PollInterval          int      `json:"poll_interval"`
	BackupHealthInterval  int      `json:"backup_health_interval"`
	RelayPort             int      `json:"relay_port"`
	BackupPort            int      `json:"backup_port"`
	PACPort               int      `json:"pac_port"`
	ClashMixedPort        int      `json:"clash_mixed_port"`
	APIPort               int      `json:"api_port"`
	MihomoBin             string   `json:"mihomo_bin"`
	CampusDNS             []string `json:"campus_dns"`
	PublicDNS             []string `json:"public_dns"`
	BlockedPrefixes       []string `json:"blocked_relay_ip_prefixes"`
}

type InvitePayload struct {
	V               int          `json:"v"`
	Relays          []RelayEntry `json:"relays"`
	CampusDNS       []string     `json:"campus_dns,omitempty"`
	BlockedPrefixes []string     `json:"blocked_prefixes,omitempty"`
}

func DefaultConfig() AppConfig {
	return AppConfig{
		Mode:                  "pac",
		Override:              "auto",
		BackupProfile:         "auto",
		PreferredNodePatterns: []string{"SG", "JP", "HK", "TW"},
		MaxBackupNodes:        4,
		VPNServiceName:        "Campus VPN",
		PollInterval:          15,
		BackupHealthInterval:  60,
		RelayPort:             3132,
		BackupPort:            3131,
		PACPort:               8893,
		ClashMixedPort:        7897,
		APIPort:               18893,
		MihomoBin:             "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo",
		CampusDNS:             []string{"10.0.0.53", "10.0.0.54"},
		PublicDNS:             []string{"223.5.5.5", "119.29.29.29"},
		BlockedPrefixes:       []string{"27.222.20."},
	}
}

func DefaultDataDir() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.Getenv("HOME")
	}
	return filepath.Join(home, "Library", "Application Support", "CampusNet")
}

func EnsureDataDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	_ = os.Chmod(dir, 0o700)
	logsDir := filepath.Join(dir, "logs")
	if err := os.MkdirAll(logsDir, 0o700); err != nil {
		return err
	}
	_ = os.Chmod(logsDir, 0o700)
	return nil
}

func LoadConfig(dataDir string) AppConfig {
	cfg := DefaultConfig()
	p := filepath.Join(dataDir, "config.json")
	raw, err := os.ReadFile(p)
	if err != nil {
		return cfg
	}
	_ = json.Unmarshal(raw, &cfg)
	if cfg.Mode != "pac" && cfg.Mode != "clash" {
		cfg.Mode = "pac"
	}
	if cfg.Override != "auto" && cfg.Override != "on" && cfg.Override != "off" {
		cfg.Override = "auto"
	}
	if cfg.PollInterval <= 0 {
		cfg.PollInterval = 15
	}
	if cfg.BackupHealthInterval <= 0 {
		cfg.BackupHealthInterval = 60
	}
	if cfg.RelayPort <= 0 {
		cfg.RelayPort = 3132
	}
	if cfg.BackupPort <= 0 {
		cfg.BackupPort = 3131
	}
	if cfg.PACPort <= 0 {
		cfg.PACPort = 8893
	}
	if cfg.ClashMixedPort <= 0 {
		cfg.ClashMixedPort = 7897
	}
	if cfg.APIPort <= 0 {
		cfg.APIPort = 18893
	}
	if cfg.MaxBackupNodes <= 0 {
		cfg.MaxBackupNodes = 4
	}
	if len(cfg.CampusDNS) == 0 {
		cfg.CampusDNS = []string{"10.0.0.53", "10.0.0.54"}
	}
	if len(cfg.PublicDNS) == 0 {
		cfg.PublicDNS = []string{"223.5.5.5", "119.29.29.29"}
	}
	if len(cfg.BlockedPrefixes) == 0 {
		cfg.BlockedPrefixes = []string{"27.222.20."}
	}
	if cfg.VPNServiceName == "" {
		cfg.VPNServiceName = "Campus VPN"
	}
	if cfg.MihomoBin == "" {
		cfg.MihomoBin = "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo"
	}
	return cfg
}

func SaveConfig(dataDir string, cfg AppConfig) error {
	b, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	b = append(b, '\n')
	tmp := filepath.Join(dataDir, "config.json.tmp")
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(dataDir, "config.json"))
}

func LoadRelays(dataDir string) ([]RelayEntry, error) {
	p := filepath.Join(dataDir, "relays.json")
	raw, err := os.ReadFile(p)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var list []RelayEntry
	if err := json.Unmarshal(raw, &list); err != nil {
		return nil, err
	}
	out := make([]RelayEntry, 0, len(list))
	for i, r := range list {
		r.URL = strings.TrimRight(strings.TrimSpace(r.URL), "/")
		r.Name = strings.TrimSpace(r.Name)
		if r.URL == "" {
			continue
		}
		if r.Name == "" {
			r.Name = fmt.Sprintf("relay-%d", i+1)
		}
		out = append(out, r)
	}
	return out, nil
}

func SaveRelays(dataDir string, relays []RelayEntry) error {
	b, err := json.MarshalIndent(relays, "", "  ")
	if err != nil {
		return err
	}
	b = append(b, '\n')
	tmp := filepath.Join(dataDir, "relays.json.tmp")
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(dataDir, "relays.json"))
}

func ValidateRelays(relays []RelayEntry) ([]RelayEntry, error) {
	if len(relays) == 0 {
		return nil, errors.New("at least one relay is required")
	}
	out := make([]RelayEntry, 0, len(relays))
	for i, r := range relays {
		uStr := strings.TrimRight(strings.TrimSpace(r.URL), "/")
		if uStr == "" {
			continue
		}
		u, err := url.Parse(uStr)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
			return nil, fmt.Errorf("invalid relay URL: %q", r.URL)
		}
		name := strings.TrimSpace(r.Name)
		if name == "" {
			name = fmt.Sprintf("relay-%d", i+1)
		}
		out = append(out, RelayEntry{
			Name: name,
			URL:  uStr,
			Key:  strings.TrimSpace(r.Key),
		})
	}
	if len(out) == 0 {
		return nil, errors.New("no valid relay URLs found")
	}
	return out, nil
}

func EncodeInvite(relays []RelayEntry, campusDNS, blockedPrefixes []string) (string, error) {
	clean, err := ValidateRelays(relays)
	if err != nil {
		return "", err
	}
	payload := InvitePayload{
		V:               1,
		Relays:          clean,
		CampusDNS:       campusDNS,
		BlockedPrefixes: blockedPrefixes,
	}
	rawJSON, err := json.Marshal(payload)
	if err != nil {
		return "", err
	}
	var buf bytes.Buffer
	gz, err := gzip.NewWriterLevel(&buf, gzip.BestCompression)
	if err != nil {
		return "", err
	}
	if _, err := gz.Write(rawJSON); err != nil {
		return "", err
	}
	if err := gz.Close(); err != nil {
		return "", err
	}
	return "campusnet://v1/" + base64.RawURLEncoding.EncodeToString(buf.Bytes()), nil
}

func DecodeInvite(raw string) (*InvitePayload, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return nil, errors.New("empty invite code")
	}
	// Strip accidental whitespace/newlines from chat copy-paste
	s = strings.Map(func(r rune) rune {
		if r == ' ' || r == '\t' || r == '\r' || r == '\n' {
			return -1
		}
		return r
	}, s)

	var token string
	switch {
	case strings.HasPrefix(s, "campusnet://v1/"):
		token = strings.TrimPrefix(s, "campusnet://v1/")
	case strings.HasPrefix(s, "campusnet://invite?"):
		u, err := url.Parse(s)
		if err != nil {
			return nil, fmt.Errorf("invalid invite URI: %w", err)
		}
		code := u.Query().Get("code")
		if strings.HasPrefix(code, "campusnet://v1/") {
			token = strings.TrimPrefix(code, "campusnet://v1/")
		} else {
			token = code
		}
	default:
		token = s
	}

	if token == "" {
		return nil, errors.New("missing invite payload")
	}
	compressed, err := base64.RawURLEncoding.DecodeString(token)
	if err != nil {
		return nil, fmt.Errorf("invalid invite encoding: %w", err)
	}
	gr, err := gzip.NewReader(bytes.NewReader(compressed))
	if err != nil {
		return nil, fmt.Errorf("invalid invite archive: %w", err)
	}
	defer gr.Close()
	rawJSON, err := io.ReadAll(io.LimitReader(gr, 256*1024))
	if err != nil {
		return nil, fmt.Errorf("corrupt invite data: %w", err)
	}
	var payload InvitePayload
	if err := json.Unmarshal(rawJSON, &payload); err != nil {
		return nil, fmt.Errorf("invalid invite JSON: %w", err)
	}
	if payload.V != 1 {
		return nil, fmt.Errorf("unsupported invite version: %d", payload.V)
	}
	clean, err := ValidateRelays(payload.Relays)
	if err != nil {
		return nil, err
	}
	payload.Relays = clean
	return &payload, nil
}
