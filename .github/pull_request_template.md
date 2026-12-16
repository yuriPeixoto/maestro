## What

<!-- What changes and why. Link the issue: "Closes #123". -->

## How it was tested

<!-- Commands run, screens checked, compose scenario. -->

## Checklist

- [ ] Same checks as CI pass (`go vet`/`go test`, `pytest`, `npm run build && npm run lint`)
- [ ] Postgres schema change has an Alembic revision, and `alembic check` is clean
- [ ] User-facing text in English and pt-BR
- [ ] Docs or ADR updated when behaviour or a decision changed
- [ ] No secrets, real hostnames or IP addresses
