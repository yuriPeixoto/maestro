package watchdog

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"
)

const natsWait = 5 * time.Second

func userSeed(t *testing.T, name string) (seedFile, publicKey string) {
	t.Helper()
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatal(err)
	}
	seed, _ := kp.Seed()
	publicKey, _ = kp.PublicKey()
	seedFile = filepath.Join(t.TempDir(), name+".nk")
	if err := os.WriteFile(seedFile, seed, 0o600); err != nil {
		t.Fatal(err)
	}
	return seedFile, publicKey
}

type natsFixture struct {
	srv          *server.Server
	url          string
	adminSeed    string
	watchdogSeed string
}

// startNATS runs a server with the heartbeat stream and the users render-users.sh writes: the
// operator, and maestro-watchdog reading the last heartbeats only.
func startNATS(t *testing.T) *natsFixture {
	t.Helper()
	adminSeed, adminPub := userSeed(t, "admin")
	watchdogSeed, watchdogPub := userSeed(t, DefaultNATSUser)
	srv, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: server.RANDOM_PORT, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
		Nkeys: []*server.NkeyUser{
			{Nkey: adminPub},
			{Nkey: watchdogPub, Permissions: &server.Permissions{
				Publish: &server.SubjectPermission{Allow: []string{
					"$JS.API.STREAM.INFO.MAESTRO_HEARTBEAT", "$JS.API.DIRECT.GET.MAESTRO_HEARTBEAT.>",
				}},
				Subscribe: &server.SubjectPermission{Allow: []string{"_INBOX_" + DefaultNATSUser + ".>"}},
			}},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(natsWait) {
		t.Fatal("nats server not ready")
	}
	f := &natsFixture{srv: srv, url: srv.ClientURL(), adminSeed: adminSeed, watchdogSeed: watchdogSeed}
	t.Cleanup(f.stop)
	ctx, cancel := context.WithTimeout(context.Background(), natsWait)
	defer cancel()
	if _, err := f.admin(t).CreateStream(ctx, jetstream.StreamConfig{
		Name: heartbeatStream, Subjects: []string{"maestro.ingest.*.heartbeat"}, MaxMsgsPerSubject: 1, AllowDirect: true,
	}); err != nil {
		t.Fatal(err)
	}
	return f
}

func (f *natsFixture) stop() {
	if f.srv != nil {
		f.srv.Shutdown()
		f.srv.WaitForShutdown()
		f.srv = nil
	}
}

func (f *natsFixture) admin(t *testing.T) jetstream.JetStream {
	t.Helper()
	opt, err := nats.NkeyOptionFromSeed(f.adminSeed)
	if err != nil {
		t.Fatal(err)
	}
	nc, err := nats.Connect(f.url, opt)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	return js
}

func (f *natsFixture) beat(t *testing.T, server string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), natsWait)
	defer cancel()
	if _, err := f.admin(t).Publish(ctx, "maestro.ingest."+server+".heartbeat", []byte(`{"type":"heartbeat"}`)); err != nil {
		t.Fatal(err)
	}
}

func (f *natsFixture) checker(t *testing.T, now func() time.Time) *NATSChecker {
	t.Helper()
	c, err := NewNATSChecker(NATSOptions{URL: f.url, NKeyFile: f.watchdogSeed, MaxHeartbeatAge: 3 * time.Minute}, now)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	deadline := time.Now().Add(natsWait)
	for !c.nc.IsConnected() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	return c
}

func check(c Checker, url string) Result {
	ctx, cancel := context.WithTimeout(context.Background(), natsWait)
	defer cancel()
	return c.Check(ctx, Target{Name: "x", URL: url})
}

func TestNATSCheckerHeartbeats(t *testing.T) {
	f := startNATS(t)
	f.beat(t, "web-1")
	clock := time.Now()
	c := f.checker(t, func() time.Time { return clock })

	if r := check(c, "nats:"); !r.OK {
		t.Fatalf("nats: %+v", r)
	}
	if r := check(c, "heartbeat:web-1"); !r.OK {
		t.Fatalf("fresh heartbeat: %+v", r)
	}
	if r := check(c, "heartbeat:web-2"); r.OK || r.Detail != "no heartbeat" {
		t.Fatalf("missing heartbeat: %+v", r)
	}
	clock = clock.Add(10 * time.Minute)
	if r := check(c, "heartbeat:web-1"); r.OK || r.Detail != "last heartbeat 10 min ago" {
		t.Fatalf("old heartbeat: %+v", r)
	}
}

func TestNATSCheckerWithTheServerGone(t *testing.T) {
	f := startNATS(t)
	c := f.checker(t, time.Now)

	f.stop()
	deadline := time.Now().Add(natsWait)
	for c.nc.IsConnected() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}

	r := check(c, "heartbeat:web-1")
	if r.OK || !strings.HasPrefix(r.Detail, "NATS unreachable") {
		t.Fatalf("got %+v", r)
	}
}

func TestNATSCheckerWithACredentialTheServerRefuses(t *testing.T) {
	f := startNATS(t)
	stranger, _ := userSeed(t, "stranger")
	c, err := NewNATSChecker(NATSOptions{URL: f.url, NKeyFile: stranger, MaxHeartbeatAge: time.Minute}, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	time.Sleep(200 * time.Millisecond)

	if r := check(c, "nats:"); r.OK || !strings.Contains(r.Detail, "NATS unreachable") {
		t.Fatalf("got %+v", r)
	}
}

func TestRoutingChecker(t *testing.T) {
	http := &fakeChecker{results: []Result{{OK: true, Detail: "http"}}}
	r := RoutingChecker{HTTP: http}

	if got := r.Check(context.Background(), Target{URL: "https://x"}); got.Detail != "http" {
		t.Fatalf("http target: %+v", got)
	}
	if got := r.Check(context.Background(), Target{URL: "heartbeat:web-1"}); got.OK || got.Detail != "NATS not configured" {
		t.Fatalf("nats target without nats: %+v", got)
	}
}

func TestLoadSettingsWithNATSTargets(t *testing.T) {
	env := map[string]string{
		"WATCHDOG_TARGETS":           "Maestro=https://m.example.com/api/health, NATS=nats:, web-40=heartbeat:web-40",
		"TELEGRAM_BOT_TOKEN":         "1:t",
		"TELEGRAM_CHAT_ID":           "-100",
		"WATCHDOG_NATS_URL":          "tls://nats.example.com:4222",
		"WATCHDOG_NATS_CA_FILE":      "/etc/maestro/nats-ca.crt",
		"CREDENTIALS_DIRECTORY":      "/run/credentials/maestro-watchdog.service",
		"WATCHDOG_HEARTBEAT_MAX_AGE": "5m",
	}
	getenv := func(k string) string { return env[k] }
	s, err := LoadSettings(getenv)
	if err != nil {
		t.Fatal(err)
	}
	if s.NATS == nil || s.NATS.URL != "tls://nats.example.com:4222" || s.NATS.MaxHeartbeatAge != 5*time.Minute {
		t.Fatalf("nats %+v", s.NATS)
	}
	if want := filepath.Join("/run/credentials/maestro-watchdog.service", "nats.nk"); s.NATS.NKeyFile != want {
		t.Fatalf("seed %q, want %q", s.NATS.NKeyFile, want)
	}

	env["WATCHDOG_NATS_URL"] = ""
	if _, err := LoadSettings(getenv); err == nil {
		t.Error("nats targets without WATCHDOG_NATS_URL accepted")
	}
	for _, bad := range []string{"A=heartbeat:", "A=heartbeat:Web.40", "A=nats://x"} {
		env["WATCHDOG_TARGETS"] = bad
		env["WATCHDOG_NATS_URL"] = "nats://x"
		if _, err := LoadSettings(getenv); err == nil {
			t.Errorf("WATCHDOG_TARGETS=%q accepted", bad)
		}
	}

	env["WATCHDOG_TARGETS"] = "Maestro=https://m.example.com/api/health"
	env["WATCHDOG_NATS_URL"] = ""
	if s, err := LoadSettings(getenv); err != nil || s.NATS != nil {
		t.Fatalf("http only: %+v %v", s.NATS, err)
	}
}

func TestDescribeNATSErrorNamesDialFailures(t *testing.T) {
	_, err := net.Dial("tcp", "127.0.0.1:1")
	if err == nil {
		t.Skip("something listens on port 1")
	}
	if got := describeNATSError(err); got != "connection refused" {
		t.Fatalf("got %q", got)
	}
	if got := describeNATSError(&net.DNSError{Err: "no such host", Name: "nats", IsNotFound: true}); got != "unknown host" {
		t.Fatalf("got %q", got)
	}
}
