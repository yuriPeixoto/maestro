package watchdog

import (
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Settings is what the watchdog binary reads from its environment.
type Settings struct {
	Config
	Interval      time.Duration
	Timeout       time.Duration
	TelegramToken string
	TelegramChat  string
	// Empty means the public Bot API; only a test points it elsewhere.
	TelegramAPIURL string
	Announce       bool
	// Set when a target is checked through NATS.
	NATS *NATSOptions
}

const (
	defaultInterval = time.Minute
	defaultTimeout  = 10 * time.Second
	defaultFailures = 3
	defaultRemind   = time.Hour
	// The agent beats every 30 s; three minutes is several missed beats, not a slow one.
	defaultHeartbeatAge = 3 * time.Minute
)

// LoadSettings reads WATCHDOG_* and TELEGRAM_* variables through getenv.
//
//	WATCHDOG_TARGETS   name=target pairs separated by commas (required); a target is an
//	                   http(s):// URL, nats: or heartbeat:<server>
//	TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (required)
//	WATCHDOG_NATS_URL  for nats: and heartbeat: targets (required by them)
//	WATCHDOG_NATS_NKEY_FILE  the seed (default $CREDENTIALS_DIRECTORY/nats.nk under systemd)
//	WATCHDOG_NATS_CA_FILE    the CA that signed the NATS certificate; empty means no TLS
//	WATCHDOG_NATS_USER       the NATS user, for the inbox prefix (default maestro-watchdog)
//	WATCHDOG_HEARTBEAT_MAX_AGE  a heartbeat older than this is missing (default 3m)
//	WATCHDOG_INTERVAL  between polls, Go duration (default 1m)
//	WATCHDOG_TIMEOUT   per request (default 10s)
//	WATCHDOG_FAILURES  consecutive failures before alerting (default 3)
//	WATCHDOG_REMIND    repeat while down, 0 to never repeat (default 1h)
//	WATCHDOG_LANGUAGE  pt-BR or en (default pt-BR)
//	WATCHDOG_ANNOUNCE  send a message on start (default true)
func LoadSettings(getenv func(string) string) (Settings, error) {
	targets, err := parseTargets(getenv("WATCHDOG_TARGETS"))
	if err != nil {
		return Settings{}, err
	}
	s := Settings{
		TelegramToken:  strings.TrimSpace(getenv("TELEGRAM_BOT_TOKEN")),
		TelegramChat:   strings.TrimSpace(getenv("TELEGRAM_CHAT_ID")),
		TelegramAPIURL: strings.TrimSpace(getenv("TELEGRAM_API_URL")),
	}
	s.Targets = targets
	s.Texts = TextsFor(getenv("WATCHDOG_LANGUAGE"))
	if s.TelegramToken == "" || s.TelegramChat == "" {
		return Settings{}, errors.New("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
	}

	if s.Interval, err = durationOr(getenv("WATCHDOG_INTERVAL"), defaultInterval); err != nil {
		return Settings{}, fmt.Errorf("WATCHDOG_INTERVAL: %w", err)
	}
	if s.Timeout, err = durationOr(getenv("WATCHDOG_TIMEOUT"), defaultTimeout); err != nil {
		return Settings{}, fmt.Errorf("WATCHDOG_TIMEOUT: %w", err)
	}
	if s.RemindEvery, err = durationOr(getenv("WATCHDOG_REMIND"), defaultRemind); err != nil {
		return Settings{}, fmt.Errorf("WATCHDOG_REMIND: %w", err)
	}
	if s.FailuresBeforeAlert, err = intOr(getenv("WATCHDOG_FAILURES"), defaultFailures); err != nil || s.FailuresBeforeAlert < 1 {
		return Settings{}, errors.New("WATCHDOG_FAILURES must be a whole number of at least 1")
	}
	s.Announce = getenv("WATCHDOG_ANNOUNCE") != "false"
	if slices.ContainsFunc(s.Targets, func(t Target) bool { return isNATSTarget(t.URL) }) {
		opts, err := loadNATSOptions(getenv)
		if err != nil {
			return Settings{}, err
		}
		s.NATS = &opts
	}
	return s, nil
}

func parseTargets(raw string) ([]Target, error) {
	var targets []Target
	seen := map[string]bool{}
	for pair := range strings.SplitSeq(raw, ",") {
		pair = strings.TrimSpace(pair)
		if pair == "" {
			continue
		}
		name, url, found := strings.Cut(pair, "=")
		name, url = strings.TrimSpace(name), strings.TrimSpace(url)
		if !found || name == "" || !validTargetURL(url) {
			return nil, fmt.Errorf("WATCHDOG_TARGETS: %q is not name=http(s)://url, name=nats: or name=heartbeat:<server>", pair)
		}
		if seen[name] {
			return nil, fmt.Errorf("WATCHDOG_TARGETS: %q appears twice", name)
		}
		seen[name] = true
		targets = append(targets, Target{Name: name, URL: url})
	}
	if len(targets) == 0 {
		return nil, errors.New("WATCHDOG_TARGETS is empty")
	}
	return targets, nil
}

// serverToken is a server id as the NATS subjects write it (ADR-015).
var serverToken = regexp.MustCompile(`^[a-z0-9_-]+$`)

func validTargetURL(url string) bool {
	if strings.HasPrefix(url, "http://") || strings.HasPrefix(url, "https://") || url == natsScheme {
		return true
	}
	server, ok := strings.CutPrefix(url, heartbeatScheme)
	return ok && serverToken.MatchString(server)
}

func loadNATSOptions(getenv func(string) string) (NATSOptions, error) {
	opts := NATSOptions{
		URL:      strings.TrimSpace(getenv("WATCHDOG_NATS_URL")),
		NKeyFile: strings.TrimSpace(getenv("WATCHDOG_NATS_NKEY_FILE")),
		CAFile:   strings.TrimSpace(getenv("WATCHDOG_NATS_CA_FILE")),
		User:     strings.TrimSpace(getenv("WATCHDOG_NATS_USER")),
	}
	if opts.URL == "" {
		return NATSOptions{}, errors.New("WATCHDOG_NATS_URL is required for nats: and heartbeat: targets")
	}
	if opts.NKeyFile == "" {
		// systemd's LoadCredential= hands the seed to a DynamicUser service here.
		if dir := strings.TrimSpace(getenv("CREDENTIALS_DIRECTORY")); dir != "" {
			opts.NKeyFile = filepath.Join(dir, "nats.nk")
		}
	}
	var err error
	if opts.MaxHeartbeatAge, err = durationOr(getenv("WATCHDOG_HEARTBEAT_MAX_AGE"), defaultHeartbeatAge); err != nil {
		return NATSOptions{}, fmt.Errorf("WATCHDOG_HEARTBEAT_MAX_AGE: %w", err)
	}
	return opts, nil
}

func durationOr(raw string, fallback time.Duration) (time.Duration, error) {
	if strings.TrimSpace(raw) == "" {
		return fallback, nil
	}
	return time.ParseDuration(strings.TrimSpace(raw))
}

func intOr(raw string, fallback int) (int, error) {
	if strings.TrimSpace(raw) == "" {
		return fallback, nil
	}
	return strconv.Atoi(strings.TrimSpace(raw))
}
