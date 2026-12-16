# 🎼 Maestro

[![CI](https://github.com/yuriPeixoto/maestro/actions/workflows/ci.yml/badge.svg)](https://github.com/yuriPeixoto/maestro/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yuriPeixoto/maestro?sort=semver)](https://github.com/yuriPeixoto/maestro/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Go 1.27](https://img.shields.io/badge/Go-1.27-00ADD8?logo=go&logoColor=white)
![Python 3.14](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)

[🇺🇸 English version (documentação principal)](./README.md)

Observabilidade self-hosted para infraestrutura on-premise. Um agente leve em Go coleta métricas, logs e inventário de
cada servidor e os envia pelo NATS JetStream (e, até a 1.0.0, pelo Redis Streams) para o ClickHouse. Um serviço de
alertas, separado do painel, julga as regras e avisa no Telegram, Slack, e-mail ou webhook, e continua funcionando
quando o banco ou o servidor do painel caem. Um ML que foi medido antes de ser mantido acha o que está fora do normal
para cada hora da semana e prevê a capacidade do disco. Nenhum serviço de nuvem é usado: a telemetria nunca sai da sua
infraestrutura.

<!--
## Prints

Espaço reservado para prints do dashboard (gerados com o seeder de demonstração).
![Dashboard](docs/images/dashboard.png)
-->

---

## Por que o Maestro

- **Não perde dado.** A mensagem só é confirmada depois de gravada; o agente guarda em disco o que ainda não enviou;
  com o agente enviando pelos dois transportes, cada mensagem é gravada uma vez.
- **O alerta sobrevive à falha.** O serviço de alertas roda em outro servidor, julga pela configuração em cache quando o
  Postgres some, e dois vigias vigiam o servidor um do outro.
- **O alerta se explica.** "CPU acima do habitual para terça às 10h", "sem dados desde que o servidor ficou sem sinal":
  uma frase, não uma nota.
- **ML medido, não decorativo.** Uma bancada de avaliação decide qual detector e qual previsão ficam
  ([ADR-010](docs/adrs/010-ml-measured.md)); Prophet, Isolation Forest e River saíram depois de perder para métodos mais simples.
- **Decisões registradas.** Cada escolha de arquitetura tem um [ADR](docs/adrs/).

---

## Arquitetura

```mermaid
flowchart LR
    subgraph host["Servidor monitorado"]
        agent["maestro-agent (Go)<br/>métricas · logs · inventário · pools de DB<br/>fila em disco · canal de comandos"]
    end

    agent -- "NKey por servidor, TLS" --> nats[("NATS JetStream")]
    agent -. "até a 1.0.0" .-> redis[("Redis Streams")]

    subgraph ingest["maestro-ingest"]
        pull["Consumers duráveis (pull)"]
    end
    subgraph worker["maestro-worker"]
        rc["Consumers do Redis (até a 1.0.0)"]
        ml["Jobs de ML (processo filho de baixa prioridade)<br/>linha de base sazonal · tendência do disco"]
    end
    subgraph alerts["maestro-alerts"]
        evaluator["Avaliador, envio, retentativas<br/>configuração em cache"]
    end

    nats --> pull
    redis -.-> rc
    pull --> ch[("ClickHouse<br/>telemetria · histórico")]
    rc --> ch
    pull --> pg[("Postgres<br/>contas · regras · estado · auditoria")]
    ml <--> ch
    evaluator <--> ch
    evaluator <--> pg
    nats -- "heartbeats" --> evaluator
    evaluator --> channels["Telegram · Slack · E-mail · Webhook"]

    subgraph apihost["maestro-api (FastAPI)"]
        rest["API REST + JWT, papéis"]
    end
    rest <--> ch
    rest <--> pg
    ui["Dashboard React"] --> rest

    wd["maestro-watchdog<br/>(um por servidor)"] --> channels
```

- **Transporte.** O agente publica cada mensagem, com um id, no NATS JetStream, no Redis Streams ou nos dois
  (`transport: nats | redis | both`). No NATS, cada servidor tem a própria NKey e só publica nos próprios assuntos
  ([ADR-015](docs/adrs/015-nats-transport.md)); o que não foi enviado espera numa fila em disco. O Redis sai na 1.0.0.
- **Armazenamento.** O ClickHouse guarda a telemetria com TTL por tabela e um resumo por hora por dois anos. O Postgres
  guarda tudo o que se edita: contas, papéis, auditoria, servidores e grupos, regras, canais, silêncios, janelas de
  manutenção e estado dos alertas ([ADR-011](docs/adrs/011-postgres-config-state.md)).
- **Quatro processos.** A API só serve HTTP. O `maestro-ingest` roda os consumers do NATS e grava cada mensagem uma vez
  (ids registrados no Postgres na mesma transação do insert). O `maestro-worker` roda os consumers do Redis e os jobs
  agendados, com o ML num processo filho de baixa prioridade. O `maestro-alerts` julga as regras e foi feito para rodar
  no servidor do NATS, para os alertas continuarem saindo quando o servidor do painel cai. O `/health` mostra todos.
- **Vigias.** Um binário Go pequeno em cada servidor testa o outro por HTTP e pelo NATS (heartbeats e o próprio NATS) e
  avisa direto no Telegram ([docs/watchdog.md](docs/watchdog.md)).

---

## Funcionalidades

**Coleta (agente Go)**
- Métricas de CPU, memória, I/O de disco, espaço em disco, rede e processos, com nomes no padrão Prometheus
- Leitura de arquivos de log (por exemplo `auth.log`, `ufw.log`, logs de aplicação)
- Inventário de runtimes e serviços instalados (Python, Node.js, PHP, Nginx, Apache, OpenSSH e outros) com versões
- Pacotes do sistema no Debian, para a varredura de vulnerabilidades
- Monitoramento opcional de pools de conexão de MySQL/MariaDB, PostgreSQL e ClickHouse
- Heartbeats, configuração YAML com sobrescrita por variável de ambiente, desligamento gracioso, fila em disco
- Um canal de comandos que responde "não permitido" a tudo: o caminho para ações futuras, de lista fechada

**Alertas**
- Regras por limite e regras de ML (disparam enquanto a métrica está fora do normal para a hora da semana)
- Regras e canais para todos os servidores, um grupo ou um servidor; a regra mais específica vence
  ([ADR-013](docs/adrs/013-rule-scopes-silences-maintenance.md))
- Silêncios com motivo e prazo, e janelas de manutenção únicas ou semanais
- Ciclo do alerta com reconhecimento, lembretes até reconhecer, "sem dados" honesto, uma mensagem por servidor e ciclo e
  reenvio de notificação que falhou ([ADR-014](docs/adrs/014-alert-cycle.md))
- Canais Telegram (direto na Bot API), Slack, e-mail (SMTP) e webhook
- Serviço de alertas separado, com a configuração em cache atualizada pelo `LISTEN/NOTIFY` do Postgres, que continua
  julgando com o Postgres fora e grava o estado de volta quando ele retorna

**Machine learning**
- Detecção de anomalias contra uma linha de base sazonal (o normal deste servidor nesta hora da semana), em episódios
  que dizem o que estava fora do normal e qual seria o normal
- Capacidade: tendência do disco desde o último degrau ("disco cheio em N dias"); CPU e memória pelo pico diário contra
  o limite
- Bancada de avaliação (`python -m app.ml.evaluation`) que mede detectores e previsões em dado real
- Impacto de deploy e eventos: comparação antes/depois das métricas principais com teste t

**Sinais de segurança**
- Falhas de login SSH e usuários inválidos, principais atacantes e ataques por hora
- Resumo do firewall UFW e portas mais bloqueadas
- Vulnerabilidades conhecidas de runtimes e pacotes Debian, pelo [OSV.dev](https://osv.dev), comparadas pelas regras de
  versão do próprio Debian, para que correções retroportadas contem

**Dashboard (React)**
- Lista de servidores e gráficos por servidor com marcação de anomalias, linhas de limite e anotações de deploy e eventos
- Telas de Infraestrutura (pools de banco), Segurança, Alertas, Logs (ao vivo) e Planejamento de Capacidade
- Nome comum do servidor, visto por todos, e apelido pessoal
- Contas com papéis (`viewer`, `operator`, `admin`), log de auditoria só de inserção gravado por triggers do banco,
  senha temporária, troca obrigatória de senha e bloqueio ([ADR-012](docs/adrs/012-roles-and-audit-log.md))
- Notas "O que há de novo" por versão; interface em inglês e português (pt-BR)

---

## Stack

| Componente | Tecnologia |
|------------|------------|
| Agente e vigia | Go 1.27, binários estáticos únicos |
| API, ingest, worker, alertas | Python 3.14, FastAPI, Pydantic, nats-py, SQLAlchemy 2 + asyncpg, Alembic |
| ML | pandas, NumPy, SciPy (scikit-learn na bancada de avaliação) |
| Armazenamento | ClickHouse (telemetria e histórico), Postgres 16 (configuração e estado) |
| Transporte | NATS JetStream com TLS e NKeys; Redis Streams até a 1.0.0 |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, TanStack Query, Zustand, Apache ECharts |
| CI | GitHub Actions: Go vet/build/test, pytest com Postgres, checagem de permissões do NATS, build e lint do frontend |

---

## Como rodar (desenvolvimento local)

### Opção A: Docker Compose

Requer Docker Engine com Compose v2 (ou Docker Desktop).

```bash
git clone https://github.com/yuriPeixoto/maestro.git
cd maestro

docker compose up                   # Postgres, ClickHouse, NATS, Redis, API, ingest, worker, alertas, frontend
docker compose --profile demo up    # o mesmo, com o seeder de dados de demonstração
docker compose run --rm nats-check  # prova as permissões do NATS (como o CI)
```

| Serviço | Endereço |
|---------|----------|
| Frontend | http://localhost:5173 |
| API | http://localhost:8000 |
| Documentação da API (OpenAPI) | http://localhost:8000/docs |
| Postgres | localhost:15432 (usuário `maestro`, senha `maestro-local-only`) |
| ClickHouse (HTTP) | http://localhost:18123 |
| ClickHouse (TCP nativo) | localhost:19100 |
| NATS | localhost:14222 (monitoramento em http://localhost:18222) |
| Redis | localhost:16379 |

- As migrations do ClickHouse rodam na primeira subida; o serviço `migrate` aplica as migrations do Postgres (Alembic),
  e `nats-keys` e `nats-streams` criam as chaves, streams e consumers de desenvolvimento.
- As portas no host não são as padrão, para não conflitar com serviços que já rodem na sua máquina. Mude com
  `POSTGRES_HOST_PORT`, `CLICKHOUSE_HTTP_HOST_PORT`, `CLICKHOUSE_TCP_HOST_PORT`, `NATS_HOST_PORT`,
  `NATS_MONITOR_HOST_PORT` ou `REDIS_HOST_PORT` no shell ou num `.env` na raiz do repositório.
- Os testes da API que precisam do Postgres rodam no `maestro_test` desta stack (`docker compose up -d postgres` e
  `MAESTRO_TEST_DATABASE_URL=postgresql://maestro:maestro-local-only@localhost:15432/maestro_test`); sem a variável,
  eles são pulados.
- Depois de puxar uma mudança nos usuários do NATS, recrie o volume de desenvolvimento (`docker compose down -v`); isso
  também apaga os dados locais do Postgres e do ClickHouse.

### Opção B: instalação manual

**Pré-requisitos:** Go 1.27, Python 3.14, [uv](https://docs.astral.sh/uv/), Node.js 20.19+, um servidor ClickHouse, um
Postgres 16+ e um NATS 2.15+ com JetStream (o Redis Streams ainda funciona até a 1.0.0).

```bash
# Agente e vigia
cd agent
go build -ldflags "-X github.com/yuriPeixoto/maestro/agent/internal/heartbeat.Version=$(cat ../VERSION)" -o maestro-agent ./cmd/agent
go build -o maestro-watchdog ./cmd/watchdog

# API, ingest, worker e serviço de alertas
cd api && uv sync --locked  # cria o .venv a partir do uv.lock
cp .env.example .env        # MAESTRO_JWT_SECRET e MAESTRO_DATABASE_URL são obrigatórias
uv run alembic upgrade head # schema do Postgres
uv run uvicorn app.main:app --reload
uv run python -m app.ingest         # consumers do NATS
uv run python -m app.worker         # consumers do Redis e jobs agendados
uv run python -m app.alert_service  # alertas

# Frontend
cd frontend && npm install && npm run dev

# Migrations do ClickHouse (uma vez)
for f in migrations/*.sql; do
  clickhouse-client --multiquery < "$f"
done
```

O agente lê `/etc/maestro/agent.yaml` por padrão (`-config` para mudar); veja o
[`agent.yaml.example`](agent/configs/agent.yaml.example) e o [README do agente](agent/README.md).

### Produção

- [docs/deployment.md](docs/deployment.md): instalação bare-metal com systemd ou supervisor, o serviço de alertas, os
  canais, o `/health` e o teste de queda.
- [docs/nats.md](docs/nats.md): o servidor NATS, chaves, streams e a checagem de permissões.
- [docs/watchdog.md](docs/watchdog.md): os vigias, um por servidor.

---

## Estrutura do projeto

```
agent/       Agente Go (cmd/agent) e vigia (cmd/watchdog)
api/         Python: API REST, ingest, worker, serviço de alertas, ML
frontend/    Dashboard React
migrations/  Migrations SQL do ClickHouse
deploy/      Configuração do NATS, units, streams, consumers e scripts de chaves
scripts/     Utilitários de desenvolvimento e o teste de queda
docs/        Roadmap, guias de instalação, registros de decisão de arquitetura
```

---

## Roadmap

Para onde o projeto vai, por versão, está no [docs/roadmap.md](docs/roadmap.md) e nos
[milestones](https://github.com/yuriPeixoto/maestro/milestones). Em resumo:

- **0.4.0** NATS JetStream ao lado do Redis, serviço de alertas separado e vigias cruzados (mergeado, em instalação)
- **1.0.0** Redis removido, logs de aplicação que importam (arquivos diários, multilinha, journald), processos e
  serviços, binários publicados
- **1.1.0** Acompanhamento de crons e do scheduler do Laravel, alertas por padrão de log que abrem tickets no
  [Aegis](https://github.com/yuriPeixoto/aegis)

## Contribuindo

Issues e pull requests são bem-vindos; veja o [CONTRIBUTING.md](CONTRIBUTING.md) (em inglês). Falhas de segurança vão
pelo [SECURITY.md](SECURITY.md), não por issue pública.

## Licença

[MIT](LICENSE) © 2026 Yuri Peixoto
