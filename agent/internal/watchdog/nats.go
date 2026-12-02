package watchdog

import (
	"context"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// Targets checked through NATS (ADR-015), next to the HTTP ones:
//
//	name=nats:              the NATS server answers and JetStream works (the heartbeat stream's info)
//	name=heartbeat:<server> that server's agent sent a heartbeat recently (its last one in MAESTRO_HEARTBEAT)
const (
	natsScheme      = "nats:"
	heartbeatScheme = "heartbeat:"
	heartbeatStream = "MAESTRO_HEARTBEAT"
	// DefaultNATSUser is the NATS user the watchdogs connect as; it may only read the last heartbeats.
	DefaultNATSUser = "maestro-watchdog"
)

func isNATSTarget(url string) bool {
	return url == natsScheme || strings.HasPrefix(url, heartbeatScheme)
}

// NATSOptions is how the watchdog reaches NATS.
type NATSOptions struct {
	URL      string
	NKeyFile string
	// CAFile verifies the server's certificate. Empty means no TLS (local development only).
	CAFile string
	// User names the reply inbox (_INBOX_<user>), the only one its credential may subscribe to.
	User string
	// A heartbeat older than this counts as missing.
	MaxHeartbeatAge time.Duration
}

// NATSChecker answers the NATS targets over one connection that reconnects on its own.
type NATSChecker struct {
	opts NATSOptions
	now  func() time.Time

	mu      sync.Mutex
	nc      *nats.Conn
	js      jetstream.JetStream
	lastErr string
}

// NewNATSChecker connects in the background: an unreachable server is a failed check, not an error.
func NewNATSChecker(opts NATSOptions, now func() time.Time) (*NATSChecker, error) {
	if opts.User == "" {
		opts.User = DefaultNATSUser
	}
	c := &NATSChecker{opts: opts, now: now}
	connectOpts := []nats.Option{
		nats.Name("maestro-watchdog"),
		nats.CustomInboxPrefix("_INBOX_" + opts.User),
		nats.RetryOnFailedConnect(true),
		nats.MaxReconnects(-1),
		nats.ReconnectWait(5 * time.Second),
		nats.Timeout(5 * time.Second),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) { c.remember(err) }),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { c.remember(err) }),
	}
	if opts.NKeyFile != "" {
		nkey, err := nats.NkeyOptionFromSeed(opts.NKeyFile)
		if err != nil {
			return nil, fmt.Errorf("NATS key: %w", err)
		}
		connectOpts = append(connectOpts, nkey)
	}
	if opts.CAFile != "" {
		connectOpts = append(connectOpts, nats.RootCAs(opts.CAFile))
	}
	nc, err := nats.Connect(opts.URL, connectOpts...)
	if err != nil {
		return nil, fmt.Errorf("NATS: %w", err)
	}
	js, err := jetstream.New(nc)
	if err != nil {
		nc.Close()
		return nil, err
	}
	c.nc, c.js = nc, js
	return c, nil
}

func (c *NATSChecker) remember(err error) {
	if err == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.lastErr = describeNATSError(err)
}

// Close drops the connection.
func (c *NATSChecker) Close() {
	c.nc.Close()
}

func (c *NATSChecker) Check(ctx context.Context, target Target) Result {
	if !c.nc.IsConnected() {
		c.mu.Lock()
		reason := c.lastErr
		c.mu.Unlock()
		if reason == "" {
			return Result{Detail: "NATS unreachable"}
		}
		return Result{Detail: "NATS unreachable: " + reason}
	}
	stream, err := c.js.Stream(ctx, heartbeatStream)
	if err != nil {
		return Result{Detail: "JetStream: " + describeNATSError(err)}
	}
	server, isHeartbeat := strings.CutPrefix(target.URL, heartbeatScheme)
	if !isHeartbeat {
		return Result{OK: true}
	}
	msg, err := stream.GetLastMsgForSubject(ctx, "maestro.ingest."+server+".heartbeat")
	if errors.Is(err, jetstream.ErrMsgNotFound) {
		return Result{Detail: "no heartbeat"}
	}
	if err != nil {
		return Result{Detail: "heartbeat: " + describeNATSError(err)}
	}
	// The time NATS stored it, so the agent's clock does not matter.
	age := c.now().Sub(msg.Time)
	if age > c.opts.MaxHeartbeatAge {
		return Result{Detail: "last heartbeat " + roundAge(age) + " ago"}
	}
	return Result{OK: true}
}

func roundAge(age time.Duration) string {
	if age < time.Minute {
		return age.Round(time.Second).String()
	}
	return fmt.Sprintf("%d min", int(age.Minutes()))
}

func describeNATSError(err error) string {
	switch {
	case errors.Is(err, nats.ErrAuthorization), strings.Contains(strings.ToLower(err.Error()), "authorization"):
		return "credential refused"
	case strings.Contains(strings.ToLower(err.Error()), "permissions violation"):
		return "permission denied"
	case errors.Is(err, context.DeadlineExceeded), errors.Is(err, nats.ErrTimeout):
		return "timeout"
	case errors.Is(err, jetstream.ErrStreamNotFound):
		return "stream not found"
	case errors.Is(err, jetstream.ErrJetStreamNotEnabled), errors.Is(err, nats.ErrJetStreamNotEnabled):
		return "JetStream not enabled"
	case errors.Is(err, io.EOF), errors.Is(err, nats.ErrConnectionClosed):
		return "connection closed"
	}
	// Dial errors: the same names as for URLs, without the error text (it repeats the address).
	if detail := describeTransportError(context.Background(), err); detail != "no answer" {
		return detail
	}
	return "error"
}

// RoutingChecker sends each target to the checker for its kind.
type RoutingChecker struct {
	HTTP Checker
	// Nil when no target needs NATS.
	NATS Checker
}

func (r RoutingChecker) Check(ctx context.Context, target Target) Result {
	if !isNATSTarget(target.URL) {
		return r.HTTP.Check(ctx, target)
	}
	if r.NATS == nil {
		return Result{Detail: "NATS not configured"}
	}
	return r.NATS.Check(ctx, target)
}
