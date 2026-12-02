package transport

import (
	"encoding/json"
	"log"

	"github.com/nats-io/nats.go"
)

// Commands come from Maestro on maestro.cmd.<server> as NATS requests (ADR-015): never stored, so a
// command for an agent that is offline does not run when it comes back. The credential lets the agent
// hear only its own subject and answer only what it was asked (allow_responses).
//
// An agent runs only actions from a closed list, never a free command line. The list is empty:
// every command is answered "not allowed" and logged. Adding an action takes code, a release, and
// the roles and audit on Maestro's side that decide who may send it.

const maxCommandBytes = 64 << 10

// allowedActions is the closed list of what an agent may be asked to do. Empty on purpose.
var allowedActions = map[string]func(Command) CommandReply{}

// Command is the request body. Fields an agent does not know are ignored.
type Command struct {
	ID          string `json:"id"`
	Action      string `json:"action"`
	RequestedBy string `json:"requested_by,omitempty"`
}

// CommandReply is the answer, sent to the request's reply subject.
type CommandReply struct {
	ID     string `json:"id,omitempty"`
	Action string `json:"action,omitempty"`
	OK     bool   `json:"ok"`
	Error  string `json:"error,omitempty"`
}

const (
	errNotAllowed = "not allowed"
	errUnreadable = "unreadable command"
)

func commandSubject(serverID string) string {
	return "maestro.cmd." + serverID
}

// handleCommand decides the answer to one request and logs what was asked.
func handleCommand(serverID string, data []byte) CommandReply {
	var cmd Command
	if len(data) > maxCommandBytes || json.Unmarshal(data, &cmd) != nil {
		log.Printf("warn [commands]: unreadable command on %s (%d bytes), refused", commandSubject(serverID), len(data))
		return CommandReply{Error: errUnreadable}
	}
	run, ok := allowedActions[cmd.Action]
	if !ok {
		log.Printf("warn [commands]: refused action %q (id %q, requested by %q): not allowed on this agent",
			cmd.Action, cmd.ID, cmd.RequestedBy)
		return CommandReply{ID: cmd.ID, Action: cmd.Action, Error: errNotAllowed}
	}
	log.Printf("info [commands]: running action %q (id %q, requested by %q)", cmd.Action, cmd.ID, cmd.RequestedBy)
	return run(cmd)
}

// listenForCommands subscribes to the server's command subject. With RetryOnFailedConnect the
// subscription is made once the connection is up, and again after each reconnect.
func listenForCommands(nc *nats.Conn, serverID string) (*nats.Subscription, error) {
	return nc.Subscribe(commandSubject(serverID), func(msg *nats.Msg) {
		reply := handleCommand(serverID, msg.Data)
		if msg.Reply == "" {
			return
		}
		payload, err := json.Marshal(reply)
		if err != nil {
			return
		}
		if err := msg.Respond(payload); err != nil {
			log.Printf("warn [commands]: could not answer command %q: %v", reply.ID, err)
		}
	})
}
