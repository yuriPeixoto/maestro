// Command watchdog polls health endpoints from another host and reports on
// Telegram when one stops answering. See docs/watchdog.md.
package main

import (
	"context"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/yuriPeixoto/maestro/agent/internal/watchdog"
)

// timeoutChecker bounds each NATS check by WATCHDOG_TIMEOUT, as the HTTP client does for URLs.
type timeoutChecker struct {
	checker watchdog.Checker
	timeout time.Duration
}

func (t timeoutChecker) Check(ctx context.Context, target watchdog.Target) watchdog.Result {
	ctx, cancel := context.WithTimeout(ctx, t.timeout)
	defer cancel()
	return t.checker.Check(ctx, target)
}

func main() {
	settings, err := watchdog.LoadSettings(os.Getenv)
	if err != nil {
		log.Fatalf("error: %v", err)
	}

	client := &http.Client{Timeout: settings.Timeout}
	notifier := watchdog.Telegram{
		Client: client, Token: settings.TelegramToken, ChatID: settings.TelegramChat, BaseURL: settings.TelegramAPIURL,
	}
	checker := watchdog.RoutingChecker{HTTP: watchdog.HTTPChecker{Client: client}}
	if settings.NATS != nil {
		natsChecker, err := watchdog.NewNATSChecker(*settings.NATS, time.Now)
		if err != nil {
			log.Fatalf("error: %v", err)
		}
		defer natsChecker.Close()
		checker.NATS = timeoutChecker{natsChecker, settings.Timeout}
	}
	dog := watchdog.New(settings.Config, checker, notifier, time.Now, log.Printf)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	log.Printf("info: watchdog watching %d target(s) every %s", len(settings.Targets), settings.Interval)
	if settings.Announce {
		if err := notifier.Send(ctx, settings.Texts.Started(len(settings.Targets))); err != nil {
			log.Printf("warning: start message not sent: %v", err)
		}
	}

	ticker := time.NewTicker(settings.Interval)
	defer ticker.Stop()
	for {
		dog.Poll(ctx)
		select {
		case <-ctx.Done():
			log.Printf("info: watchdog stopping")
			return
		case <-ticker.C:
		}
	}
}
