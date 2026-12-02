package transport

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

func TestHandleCommandRefusesEveryAction(t *testing.T) {
	reply := handleCommand(ownServer, []byte(`{"id":"c-1","action":"restart","requested_by":"ana"}`))

	if reply.OK || reply.Error != errNotAllowed || reply.ID != "c-1" || reply.Action != "restart" {
		t.Fatalf("got %+v", reply)
	}
	if reply := handleCommand(ownServer, []byte("rm -rf /")); reply.OK || reply.Error != errUnreadable {
		t.Fatalf("unreadable: %+v", reply)
	}
	if reply := handleCommand(ownServer, []byte(`{"action":"`+strings.Repeat("x", maxCommandBytes)+`"}`)); reply.Error != errUnreadable {
		t.Fatalf("oversized: %+v", reply)
	}
}

func (n *testNATS) adminConn() *nats.Conn {
	n.t.Helper()
	opt, err := nats.NkeyOptionFromSeed(n.adminSeed)
	if err != nil {
		n.t.Fatal(err)
	}
	nc, err := nats.Connect(n.url(), opt)
	if err != nil {
		n.t.Fatal(err)
	}
	n.t.Cleanup(nc.Close)
	return nc
}

func TestNATSAgentAnswersCommandsNotAllowed(t *testing.T) {
	n := startTestNATS(t)
	b := n.backend(ownServer, t.TempDir())
	defer b.close()
	admin := n.adminConn()

	var msg *nats.Msg
	var err error
	deadline := time.Now().Add(waitTimeout)
	for time.Now().Before(deadline) {
		// Until the agent's subscription reaches the server there are no responders.
		msg, err = admin.Request("maestro.cmd."+ownServer, []byte(`{"id":"c-1","action":"restart"}`), time.Second)
		if err == nil {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("no answer: %v", err)
	}
	var reply CommandReply
	if err := json.Unmarshal(msg.Data, &reply); err != nil {
		t.Fatal(err)
	}
	if reply.OK || reply.Error != errNotAllowed || reply.ID != "c-1" {
		t.Fatalf("got %+v", reply)
	}
}

func TestNATSAgentDoesNotHearTheNeighboursCommands(t *testing.T) {
	n := startTestNATS(t)
	// dev-a's credential asking to hear dev-b's commands: the server refuses the subscription.
	b := n.backend("dev-b", t.TempDir())
	defer b.close()
	admin := n.adminConn()
	time.Sleep(500 * time.Millisecond)

	if _, err := admin.Request("maestro.cmd.dev-b", []byte(`{"id":"c-2","action":"restart"}`), time.Second); err == nil {
		t.Fatal("a command for dev-b was answered by a dev-a credential")
	}
}
