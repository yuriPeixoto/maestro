# Security Policy

## Supported versions

Only the latest release receives fixes. Maestro is installed by hand, so upgrading to the latest release is the way to
get a fix.

| Version | Supported |
|---------|-----------|
| Latest release | Yes |
| Older releases | No |

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

Report it privately through GitHub:
[Security → Report a vulnerability](https://github.com/yuriPeixoto/maestro/security/advisories/new).

Include what you found, how to reproduce it, the version and the impact you expect. You should get a first answer
within a week. Once a fix is released, the advisory is published with credit to the reporter, unless you prefer
otherwise.

## Scope

In scope: the agent, the watchdog, the API, ingest, worker and alerting processes, the dashboard, and the
configuration shipped in `deploy/`.

Out of scope: vulnerabilities in third-party services you run next to Maestro (ClickHouse, Postgres, NATS, Redis),
unless Maestro's documented configuration makes them exploitable.
