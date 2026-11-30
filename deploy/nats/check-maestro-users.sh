#!/bin/sh
# Checks the permissions of Maestro's own NATS users (ADR-015) against a NATS server with the
# streams and consumers in place: maestro-worker reads the ingest consumers and the last
# heartbeats; maestro-api, maestro-alerts and maestro-watchdog only the heartbeats; none of them
# publishes data or commands, manages streams or consumers, or reads another stream.
#
# Usage: check-maestro-users.sh WORKER_SEED API_SEED ALERTS_SEED WATCHDOG_SEED
# Connection: NATS_URL, and NATS_CA when the server uses TLS (the nats CLI's environment).
# Asking a consumer for a message may deliver one without acking it: it is redelivered after the
# consumer's ack wait, and the ingest process drops it if it was already written.
set -u

[ $# -eq 4 ] || { echo "usage: $0 WORKER_SEED API_SEED ALERTS_SEED WATCHDOG_SEED" >&2; exit 64; }
worker_seed=$1
api_seed=$2
alerts_seed=$3
watchdog_seed=$4
failures=0

as_user() {
  user=$1
  seed=$2
  shift 2
  nats --nkey "$seed" --inbox-prefix "_INBOX_$user" --timeout 3s "$@"
}
as_worker() { as_user maestro-worker "$worker_seed" "$@"; }
as_api() { as_user maestro-api "$api_seed" "$@"; }
listen_as() {
  timeout 3 nats --nkey "$2" --inbox-prefix "_INBOX_$1" sub "$3" --count 1
}
listen_as_worker() { listen_as maestro-worker "$worker_seed" "$1"; }

outcome() {
  status=$1
  output=$2
  case $output in
    *"Permissions Violation"* | *"permissions violation"*) echo refused; return ;;
  esac
  case $status in
    0 | 124 | 143) echo allowed ;;   # 124/143: `timeout` stopped a subscription that was listening
    *)
      # JetStream answering "no messages" or "not found" still means the request got through.
      case $output in
        *"No Messages"* | *"no message found"* | *"10037"* | *"404"*) echo allowed ;;
        *) echo error ;;
      esac
      ;;
  esac
}

expect() {
  wanted=$1
  label=$2
  shift 2
  output=$("$@" 2>&1)
  got=$(outcome $? "$output")
  if [ "$got" = "$wanted" ]; then
    echo "ok    $label: $got"
    return
  fi
  echo "FAIL  $label: $got, expected $wanted"
  echo "$output" | sed 's/^/      /'
  failures=$((failures + 1))
}

next_request='{"batch":1,"no_wait":true}'
last_heartbeat='{"last_by_subj":"maestro.ingest.nobody.heartbeat"}'

for consumer in MAESTRO_METRICS.maestro-ingest-metrics MAESTRO_LOGS.maestro-ingest-logs \
                MAESTRO_EVENTS.maestro-ingest-events; do
  stream=${consumer%%.*}
  name=${consumer#*.}
  expect allowed "worker: next message of $stream/$name" \
    as_worker req "\$JS.API.CONSUMER.MSG.NEXT.$stream.$name" "$next_request"
  expect refused "api: next message of $stream/$name" \
    as_api req "\$JS.API.CONSUMER.MSG.NEXT.$stream.$name" "$next_request"
done

expect allowed "worker: heartbeat stream info" as_worker req '$JS.API.STREAM.INFO.MAESTRO_HEARTBEAT' ''
expect allowed "worker: last heartbeat of a server" \
  as_worker req '$JS.API.DIRECT.GET.MAESTRO_HEARTBEAT.maestro.ingest.nobody.heartbeat' ''

expect refused "worker: publish maestro.ingest.nobody.metrics" \
  as_worker pub --jetstream maestro.ingest.nobody.metrics '{}'
expect refused "worker: subscribe maestro.ingest.>" listen_as_worker 'maestro.ingest.>'
expect refused "worker: publish maestro.cmd.nobody" as_worker pub maestro.cmd.nobody '{}'
expect refused "worker: list streams" as_worker stream ls
expect refused "worker: create a consumer" \
  as_worker req '$JS.API.CONSUMER.CREATE.MAESTRO_METRICS.rogue' '{"stream_name":"MAESTRO_METRICS"}'
expect refused "worker: direct get on MAESTRO_METRICS" \
  as_worker req '$JS.API.DIRECT.GET.MAESTRO_METRICS' "$last_heartbeat"
expect refused "worker: another consumer of MAESTRO_METRICS" \
  as_worker req '$JS.API.CONSUMER.MSG.NEXT.MAESTRO_METRICS.rogue' "$next_request"

# The heartbeat readers: the API, the alerting service and the watchdogs.
check_heartbeat_reader() {
  user=$1
  seed=$2
  expect allowed "$user: heartbeat stream info" \
    as_user "$user" "$seed" req '$JS.API.STREAM.INFO.MAESTRO_HEARTBEAT' ''
  expect allowed "$user: last heartbeat of a server" \
    as_user "$user" "$seed" req '$JS.API.DIRECT.GET.MAESTRO_HEARTBEAT.maestro.ingest.nobody.heartbeat' ''
  expect refused "$user: next message of MAESTRO_METRICS/maestro-ingest-metrics" \
    as_user "$user" "$seed" req '$JS.API.CONSUMER.MSG.NEXT.MAESTRO_METRICS.maestro-ingest-metrics' "$next_request"
  expect refused "$user: publish maestro.ingest.nobody.metrics" \
    as_user "$user" "$seed" pub --jetstream maestro.ingest.nobody.metrics '{}'
  expect refused "$user: publish maestro.cmd.nobody" as_user "$user" "$seed" pub maestro.cmd.nobody '{}'
  expect refused "$user: subscribe maestro.ingest.>" listen_as "$user" "$seed" 'maestro.ingest.>'
  expect refused "$user: subscribe another user's inbox" listen_as "$user" "$seed" '_INBOX_maestro-worker.>'
  expect refused "$user: list streams" as_user "$user" "$seed" stream ls
  expect refused "$user: direct get on MAESTRO_METRICS" \
    as_user "$user" "$seed" req '$JS.API.DIRECT.GET.MAESTRO_METRICS' "$last_heartbeat"
}
check_heartbeat_reader maestro-api "$api_seed"
check_heartbeat_reader maestro-alerts "$alerts_seed"
check_heartbeat_reader maestro-watchdog "$watchdog_seed"

if [ "$failures" -gt 0 ]; then
  echo "$failures check(s) failed for Maestro's users"
  exit 1
fi
echo "all checks passed for maestro-worker, maestro-api, maestro-alerts and maestro-watchdog"
