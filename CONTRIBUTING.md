# Contributing to Maestro

Thanks for your interest. Maestro is maintained by one person, so small, focused changes are the easiest to review.

## Before you start

- **Bugs:** open an issue with the bug template. Include the version (About screen or `VERSION`), what you did, what
  you expected and what happened. Logs help; remove hostnames, IPs and secrets first.
- **Features:** open an issue first. The [roadmap](docs/roadmap.md) and the
  [milestones](https://github.com/yuriPeixoto/maestro/milestones) show what is planned; some ideas are deliberately
  out of scope (see the end of the roadmap).
- **Security issues:** do not open a public issue. See [SECURITY.md](SECURITY.md).
- Issues labelled `good first issue` are a good place to start.

## Development setup

The quickest way is the Docker Compose stack described in the [README](README.md#getting-started-local-development):
Postgres, ClickHouse, NATS, Redis, the API, the ingest, worker and alerting processes, and the frontend.

Architecture decisions are recorded in [docs/adrs](docs/adrs/). Read the relevant ADR before changing how a component
works; a change that contradicts one should come with an ADR update.

## Checks

Run the same checks as CI before opening a pull request:

```bash
# Agent and watchdog (Go)
cd agent && go vet ./... && go test ./... && go build ./cmd/agent ./cmd/watchdog

# API (Python): Postgres tests need MAESTRO_TEST_DATABASE_URL, see the README
cd api && uv run --locked python -m pytest

# Frontend
cd frontend && npm run build && npm run lint

# NATS permissions
docker compose run --rm nats-check
```

## Conventions

- **Commits:** [Conventional Commits](https://www.conventionalcommits.org/) (`feat(agent): ...`, `fix(alerts): ...`),
  in English.
- **Python:** async FastAPI, Pydantic models for every request and response, type hints. A Postgres schema change
  comes with an Alembic revision (`uv run alembic check` must report nothing); a new audited or alert-configuration
  table needs its trigger in the migration.
- **Go:** standard formatting (`gofmt`), no runtime dependencies in the binaries.
- **Frontend:** every user-facing text in both locales (English and pt-BR).
- **Docs:** user-visible changes update the README or `docs/`; behaviour that changes a decision updates its ADR.
- Never commit secrets, real hostnames or IP addresses.

## Pull requests

- One logical change per pull request, with a description of what changed and how it was tested.
- CI must pass.
- Releases are cut by the maintainer: version bumps, `CHANGELOG.md` and release notes are not needed in your PR.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
