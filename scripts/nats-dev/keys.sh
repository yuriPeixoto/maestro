#!/bin/sh
# Local development only. Generates NKeys for the operator, Maestro's own users (maestro-worker,
# maestro-api, maestro-alerts, maestro-watchdog) and two fake servers (dev-a, dev-b), and the
# users file the dev NATS server includes. Existing seeds are kept, so the keys survive
# `docker compose down` (they go with `down -v`); a seed added by a newer version is generated
# and the users file rendered again (restart the nats service to load it).
set -eu

dir=/nats-dev
names="admin maestro-worker maestro-api maestro-alerts maestro-watchdog dev-a dev-b"

generated=""
for name in $names; do
  [ -f "$dir/$name.nk" ] && continue
  nk -gen user > "$dir/$name.nk"
  chmod 600 "$dir/$name.nk"
  generated="$generated $name"
done

public_key() { nk -inkey "$dir/$1.nk" -pubout; }

sh /deploy/nats/render-users.sh "$(public_key admin)" \
  "maestro-worker=$(public_key maestro-worker)" \
  "maestro-api=$(public_key maestro-api)" \
  "maestro-alerts=$(public_key maestro-alerts)" \
  "maestro-watchdog=$(public_key maestro-watchdog)" \
  "dev-a=$(public_key dev-a)" \
  "dev-b=$(public_key dev-b)" > "$dir/users.conf.tmp"
mv "$dir/users.conf.tmp" "$dir/users.conf"
echo "keys: users file rendered in $dir; generated:${generated:- nothing new}"
