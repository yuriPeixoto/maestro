"""
The alerting service: its cached configuration (app.alert_config, app.alert_cache), kept current by
the Postgres trigger and LISTEN/NOTIFY (Alembic 0007), and the evaluator going on without Postgres,
with the state in memory and written back when Postgres returns (app.alert_memory).
"""
from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import asyncpg
import httpx
import pytest
from sqlalchemy import select, text

from app import alert_cache, alert_config, alert_evaluator, alert_health, alert_outbox, alert_service, alert_store, db
from app import maintenance, notification_dispatcher, silences, telegram_dispatcher
from app.alert_cache import AlertCache, listen_dsn
from app.alert_config import AlertConfig, MaintenanceSpan, Snapshot, state_key
from app.alert_memory import MemoryStates
from app.alert_store import STATE_FIRING, AlertChannel, AlertRule, AlertState
from app.config import settings
from app.delivery import Notification
from app.models import AlertStateRow, NotificationRetryRow
from app.rule_scope import SCOPE_GLOBAL, SCOPE_GROUP, SCOPE_SERVER, Place
from app.silences import Silence
from app.task_health import TaskRegistry

_UTC = timezone.utc
_SERVER = "web-1"


def _now() -> datetime:
    return datetime.now(_UTC)


def _rule(scope: str = SCOPE_SERVER, metric: str = "cpu_usage_percent", group_id: int | None = None) -> AlertRule:
    return AlertRule(
        rule_id=uuid4(), server_id=_SERVER if scope == SCOPE_SERVER else None, metric_name=metric, operator=">=",
        threshold=90.0, severity="critical", cooldown_minutes=15, created_at=_now(), scope=scope, group_id=group_id,
    )


def _channel(scope: str = SCOPE_SERVER, rule_id=None, group_id: int | None = None, chat: str = "42") -> AlertChannel:
    return AlertChannel(
        channel_id=uuid4(), rule_id=rule_id, server_id=_SERVER if scope == SCOPE_SERVER else None,
        channel_type="telegram", config={"chat_id": chat}, created_at=_now(), scope=scope, group_id=group_id,
    )


def _silence(place: Place, starts: datetime, ends: datetime, rule_id=None) -> Silence:
    return Silence(
        silence_id=uuid4(), place=place, rule_id=rule_id, starts_at=starts, ends_at=ends, reason="test",
        created_by=1, created_by_name="ana", created_at=starts,
    )


class _ClickHouse:
    def __init__(self, value: float | None = 95.0) -> None:
        self.value = value
        self.events: list = []
        self.records: list = []

    async def get_status_metric_value(self, _server_id, _metric):
        return self.value

    async def get_latest_anomaly_score(self, _server_id, _metric):
        return None

    async def get_open_episode_score(self, _server_id, _metric):
        return None

    async def has_metric_since(self, _server_id, _metric, _since):
        return True

    async def insert_alert_event(self, event) -> None:
        self.events.append(event)

    async def insert_notification_records(self, records) -> None:
        self.records.extend(records)


class _Beats:
    """A heartbeat source where every server beat just now."""

    def __init__(self, servers: list[str]) -> None:
        self.states = {s: json.dumps({"last_seen": _now().isoformat()}) for s in servers}

    async def all(self):
        return dict(self.states)

    async def get(self, server_id):
        return self.states.get(server_id)

    async def get_many(self, server_ids):
        return [self.states.get(s) for s in server_ids]


def _mock_telegram(monkeypatch, status: int = 200) -> list[dict]:
    monkeypatch.setattr(telegram_dispatcher.settings, "telegram_bot_token", "1:tok")
    sent: list[dict] = []
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({"url": str(request.url), **json.loads(request.content)})
        return httpx.Response(status, json={"ok": status == 200, "description": "down"})

    def factory(*_args, **kwargs):
        return real(transport=httpx.MockTransport(handler), timeout=kwargs.get("timeout"))

    monkeypatch.setattr(notification_dispatcher.httpx, "AsyncClient", factory)
    return sent


async def _deliveries() -> None:
    for task in list(alert_outbox._deliveries):
        await task


# ── The configuration, without the database ─────────────────────────────────

class TestAlertConfig:
    def test_the_most_specific_rule_wins_on_each_server(self):
        global_rule = _rule(SCOPE_GLOBAL)
        group_rule = _rule(SCOPE_GROUP, group_id=7)
        config = AlertConfig(rules=[global_rule, group_rule], groups={_SERVER: 7, "web-2": None})

        pairs = config.rules_for([_SERVER, "web-2", "new-1"])

        assert [(rule.rule_id, server, group) for rule, server, group in pairs] == [
            (group_rule.rule_id, _SERVER, 7), (global_rule.rule_id, "web-2", None), (global_rule.rule_id, "new-1", None),
        ]

    def test_channels_reaching_a_server_add_up_every_rule_first(self):
        own = _channel()
        for_one_rule = _channel(SCOPE_GLOBAL, rule_id=uuid4())
        everywhere = _channel(SCOPE_GLOBAL)
        other_group = _channel(SCOPE_GROUP, group_id=9)
        config = AlertConfig(channels=[own, for_one_rule, everywhere, other_group], groups={_SERVER: 7})

        reaching = config.channels_reaching(_SERVER, 7)

        assert [c.channel_id for c in reaching] == [own.channel_id, everywhere.channel_id, for_one_rule.channel_id]

    def test_quiet_follows_the_clock_with_no_reload(self):
        now = _now()
        later = now + timedelta(hours=2)
        config = AlertConfig(
            silences=[_silence(Place(SCOPE_SERVER, server_id=_SERVER), now - timedelta(minutes=5), now + timedelta(hours=1))],
            maintenance=[MaintenanceSpan("web-2", now + timedelta(hours=1, minutes=30), now + timedelta(hours=3))],
        )

        assert config.quiet_at(now).reason(_SERVER, None, uuid4()) == "silence"
        assert config.quiet_at(now).reason("web-2", None, uuid4()) is None
        assert config.quiet_at(later).reason(_SERVER, None, uuid4()) is None
        assert config.quiet_at(later).reason("web-2", None, uuid4()) == "maintenance"

    def test_a_snapshot_survives_the_round_trip_to_disk(self):
        rule = _rule()
        state = AlertState(state=STATE_FIRING, version=3, last_event_id=uuid4(), changed_at=_now())
        snapshot = Snapshot(
            AlertConfig(
                rules=[rule], channels=[_channel()], groups={_SERVER: None}, labels={_SERVER: "App"},
                silences=[_silence(Place(SCOPE_GLOBAL), _now(), _now() + timedelta(hours=1))],
                maintenance=[MaintenanceSpan(_SERVER, _now(), _now() + timedelta(hours=1))], loaded_at=_now(),
            ),
            {state_key(rule.rule_id, _SERVER): state},
        )

        assert alert_config.parse(alert_config.dump(snapshot)) == snapshot

    def test_the_listening_connection_uses_the_plain_driver(self):
        assert listen_dsn("postgresql+asyncpg://u:p@db:5432/maestro") == "postgresql://u:p@db:5432/maestro"


class TestCacheFile:
    def test_the_cache_is_written_and_read_back(self, tmp_path):
        path = tmp_path / "alerts" / "cache.json"
        cache = AlertCache(str(path))
        cache.config = AlertConfig(rules=[_rule()], groups={_SERVER: None})
        cache.save()

        again = AlertCache(str(path))

        assert again.load_file()
        assert again.config == cache.config
        assert not again.loaded_from_postgres
        assert list(path.parent.iterdir()) == [path]

    def test_an_unreadable_file_is_ignored(self, tmp_path):
        path = tmp_path / "cache.json"
        path.write_text("{not json")

        assert not AlertCache(str(path)).load_file()
        assert not AlertCache("").load_file()


# ── The configuration, from Postgres ─────────────────────────────────────────

class TestLoad:
    @pytest.mark.asyncio
    async def test_load_reads_what_the_store_holds(self, postgres):
        rule = await alert_store.create_rule(_rule())
        deleted = await alert_store.create_rule(_rule(metric="memory_usage_percent"))
        await alert_store.delete_rule_by_id(deleted.rule_id)
        channel = await alert_store.create_channel(_channel(SCOPE_GLOBAL))
        async with db.session() as s:
            await s.execute(text("INSERT INTO servers (server_id, label) VALUES ('web-1', 'App'), ('web-2', NULL)"))
            await s.execute(text("INSERT INTO users (id, username, email, password_hash) OVERRIDING SYSTEM VALUE"
                                 " VALUES (1, 'ana', 'ana@example.com', 'x')"))
        silence = await silences.create_silence(
            Place(SCOPE_SERVER, server_id=_SERVER), None, _now(), _now() + timedelta(hours=1), "deploy", 1,
        )

        config = await alert_config.load()

        assert [r.rule_id for r in config.rules] == [rule.rule_id]
        assert [c.channel_id for c in config.channels] == [channel.channel_id]
        assert config.groups == {"web-1": None, "web-2": None}
        assert config.labels == {"web-1": "App"}
        assert [s.silence_id for s in config.silences] == [silence.silence_id]
        assert [c.channel_id for c in config.channels_reaching(_SERVER, None)] == [
            c.channel_id for c in await alert_store.channels_reaching(_SERVER, None)
        ]

    @pytest.mark.asyncio
    async def test_load_keeps_the_maintenance_that_has_not_ended(self, postgres):
        async with db.session() as s:
            await s.execute(text("INSERT INTO users (id, username, email, password_hash) OVERRIDING SYSTEM VALUE"
                                 " VALUES (1, 'ana', 'ana@example.com', 'x')"))
            await s.execute(text("INSERT INTO servers (server_id) VALUES ('web-1')"))
        now = _now()
        await maintenance.create_window(_SERVER, "patch", 1, once=(now + timedelta(hours=1), now + timedelta(hours=2)))

        config = await alert_config.load()

        assert [span.server_id for span in config.maintenance] == [_SERVER]
        assert config.quiet_at(now + timedelta(minutes=90)).in_maintenance == {_SERVER}


class TestNotify:
    @pytest.mark.asyncio
    async def test_a_change_to_the_configuration_is_announced(self, postgres):
        conn = await asyncpg.connect(listen_dsn(postgres))
        heard: asyncio.Queue[str] = asyncio.Queue()
        await conn.add_listener(alert_cache.NOTIFY_CHANNEL, lambda _c, _pid, _ch, payload: heard.put_nowait(payload))
        try:
            await alert_store.create_rule(_rule())
            await alert_store.create_channel(_channel())
            async with db.session() as s:
                await s.execute(text("INSERT INTO servers (server_id) VALUES ('web-1')"))
                # Alert state is not configuration: no notification.
                await s.execute(text("UPDATE alert_state SET version = version"))
            payloads = [await asyncio.wait_for(heard.get(), timeout=5) for _ in range(3)]
        finally:
            await conn.close()

        assert payloads == ["alert_rules", "alert_channels", "servers"]
        assert heard.empty()

    @pytest.mark.asyncio
    async def test_the_listener_reloads_when_told(self, postgres, monkeypatch):
        monkeypatch.setattr(alert_cache, "DEBOUNCE_SECONDS", 0.05)
        cache = AlertCache()
        listening = asyncio.Event()
        task = asyncio.create_task(cache.listen_forever(listening.set))
        try:
            await asyncio.wait_for(listening.wait(), timeout=10)
            assert cache.config.rules == []
            listening.clear()

            rule = await alert_store.create_rule(_rule())
            await asyncio.wait_for(listening.wait(), timeout=10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert [r.rule_id for r in cache.config.rules] == [rule.rule_id]


# ── Without Postgres ─────────────────────────────────────────────────────────

class TestMemoryStates:
    @pytest.mark.asyncio
    async def test_compare_and_set_holds_in_memory(self):
        rule = _rule()
        base = AlertState(version=4)
        memory = MemoryStates({state_key(rule.rule_id, _SERVER): base})
        new = AlertState(state=STATE_FIRING, last_fired_at=_now())

        version = await memory.change_state(rule.rule_id, _SERVER, base, new, uuid4(), _now())

        assert version == 5
        assert await memory.change_state(rule.rule_id, _SERVER, base, new, uuid4(), _now()) is None
        assert await memory.mark_notified(rule.rule_id, _SERVER, 4, STATE_FIRING, _now()) is None
        assert await memory.mark_notified(rule.rule_id, _SERVER, 5, STATE_FIRING, _now()) == 6
        [item] = memory.items([(rule, _SERVER, None)])
        assert (item.state.state, item.state.notified_state, item.state.version) == (STATE_FIRING, STATE_FIRING, 6)
        assert memory.pending

    @pytest.mark.asyncio
    async def test_write_back_stores_the_changes_and_keeps_what_postgres_changed_meanwhile(self, postgres):
        mine = await alert_store.create_rule(_rule())
        theirs = await alert_store.create_rule(_rule(metric="memory_usage_percent"))
        fresh = await alert_store.create_rule(_rule(metric="disk_usage_percent"))
        for rule in (mine, theirs):
            await alert_store.change_state(rule.rule_id, _SERVER, AlertState(), AlertState(state="RESOLVED"), uuid4())
        items = await alert_store.rules_to_evaluate([_SERVER])
        memory = MemoryStates({state_key(i.rule.rule_id, i.server_id): i.state for i in items})
        for item in items:
            event_id = uuid4()
            version = await memory.change_state(
                item.rule.rule_id, _SERVER, item.state, AlertState(state=STATE_FIRING, last_fired_at=_now()), event_id, _now(),
            )
            await memory.mark_notified(item.rule.rule_id, _SERVER, version, STATE_FIRING, _now())
        # Meanwhile, something else moved one of them in Postgres.
        [theirs_now] = [i for i in items if i.rule.rule_id == theirs.rule_id]
        await alert_store.change_state(theirs.rule_id, _SERVER, theirs_now.state, AlertState(state="INACTIVE"), uuid4())

        result = await memory.write_back()

        assert (result.written, result.kept_by_postgres) == (2, 1)
        assert not memory.pending
        async with db.session() as s:
            rows = {r.rule_id: r for r in await s.scalars(select(AlertStateRow))}
        assert (rows[mine.rule_id].state, rows[mine.rule_id].notified_state) == (STATE_FIRING, STATE_FIRING)
        assert (rows[fresh.rule_id].state, rows[fresh.rule_id].version) == (STATE_FIRING, 1)
        assert rows[theirs.rule_id].state == "INACTIVE"

    @pytest.mark.asyncio
    async def test_held_deliveries_are_scheduled_for_retry_on_write_back(self, postgres):
        channel = await alert_store.create_channel(_channel())
        memory = MemoryStates({})
        event = alert_evaluator._event(_rule(), _SERVER, 95.0, STATE_FIRING, _now())
        line = alert_evaluator.Line(alert_evaluator.KIND_FIRING, "🔴 cpu", event)
        await memory.keep_for_retry(channel.channel_id, Notification.of_lines(_SERVER, [line], "🔴 cpu"), "HTTP 502")

        result = await memory.write_back()

        assert result.retries == 1
        async with db.session() as s:
            assert [r.last_error for r in await s.scalars(select(NotificationRetryRow))] == ["HTTP 502"]


class TestEvaluatingWithoutPostgres:
    @pytest.mark.asyncio
    async def test_a_cycle_fires_and_sends_from_the_cache_alone(self, monkeypatch):
        sent = _mock_telegram(monkeypatch)
        rule = _rule()
        cache = AlertCache()
        cache.config = AlertConfig(rules=[rule], channels=[_channel()], groups={_SERVER: None}, labels={_SERVER: "App"})
        memory = MemoryStates({})
        clickhouse = _ClickHouse(value=95.0)
        # Any Postgres access would fail: there is no database configured.
        monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")

        await alert_evaluator._evaluate_from_cache(clickhouse, clickhouse, _Beats([_SERVER]), cache, memory)
        await _deliveries()
        await alert_evaluator._evaluate_from_cache(clickhouse, clickhouse, _Beats([_SERVER]), cache, memory)
        await _deliveries()

        assert [e.state for e in clickhouse.events] == [STATE_FIRING]
        assert len(sent) == 1
        assert "App" in sent[0]["text"]
        [item] = memory.items([(rule, _SERVER, None)])
        assert item.state.notified_state == STATE_FIRING

    @pytest.mark.asyncio
    async def test_a_failed_delivery_waits_in_memory(self, monkeypatch):
        _mock_telegram(monkeypatch, status=502)
        cache = AlertCache()
        cache.config = AlertConfig(rules=[_rule()], channels=[_channel()], groups={_SERVER: None})
        memory = MemoryStates({})
        clickhouse = _ClickHouse(value=95.0)

        await alert_evaluator._evaluate_from_cache(clickhouse, clickhouse, _Beats([_SERVER]), cache, memory)
        await _deliveries()

        assert len(memory._retries) == 1

    @pytest.mark.asyncio
    async def test_the_loop_judges_from_the_cache_when_the_lock_cannot_be_checked(self, monkeypatch):
        sent = _mock_telegram(monkeypatch)

        class _Unreachable:
            def __init__(self, _key) -> None:
                pass

            async def hold(self):
                raise ConnectionRefusedError("postgres is down")

            async def release(self):
                pass

        monkeypatch.setattr(alert_evaluator.db, "AdvisoryLock", _Unreachable)
        monkeypatch.setattr(alert_evaluator, "EVAL_INTERVAL_SECONDS", 0)
        monkeypatch.setattr(alert_evaluator.heartbeats, "source", lambda: _Beats([_SERVER]))
        cache = AlertCache()
        cache.config = AlertConfig(rules=[_rule()], channels=[_channel()], groups={_SERVER: None})
        cycles = asyncio.Event()
        clickhouse = _ClickHouse(value=95.0)

        task = asyncio.create_task(alert_evaluator.run_alert_evaluator(clickhouse, clickhouse, cache, cycles.set))
        try:
            await asyncio.wait_for(cycles.wait(), timeout=5)
            await _deliveries()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_back_with_postgres_the_memory_is_written_and_judging_goes_on(self, postgres, monkeypatch):
        _mock_telegram(monkeypatch)
        rule = await alert_store.create_rule(_rule())
        await alert_store.create_channel(_channel())
        async with db.session() as s:
            await s.execute(text("INSERT INTO servers (server_id) VALUES ('web-1')"))
        cache = AlertCache()
        await cache.reload()
        memory = MemoryStates({})
        clickhouse = _ClickHouse(value=95.0)
        await alert_evaluator._evaluate_from_cache(clickhouse, clickhouse, _Beats([_SERVER]), cache, memory)
        await _deliveries()

        await alert_evaluator._write_back(memory)
        await alert_evaluator._evaluate_all(clickhouse, clickhouse, _Beats([_SERVER]), cache)
        await _deliveries()

        # The cycle with Postgres stores the default rules too: look at this rule only.
        [item] = [i for i in await alert_store.rules_to_evaluate([_SERVER]) if i.rule.rule_id == rule.rule_id]
        assert (item.state.state, item.state.notified_state) == (STATE_FIRING, STATE_FIRING)
        # Firing was told while Postgres was away; judging again with Postgres does not repeat it.
        assert [e.state for e in clickhouse.events if e.rule_id == rule.rule_id] == [STATE_FIRING]


class TestStart:
    @pytest.mark.asyncio
    async def test_without_postgres_the_service_starts_from_the_file(self, tmp_path, monkeypatch):
        path = tmp_path / "cache.json"
        written = AlertCache(str(path))
        written.config = AlertConfig(rules=[_rule()], groups={_SERVER: None})
        written.save()
        monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")
        monkeypatch.setattr(settings, "database_pool_size", 0)
        await db.dispose_engine()
        cache = AlertCache(str(path))
        try:
            await alert_service._start_cache(cache)
        finally:
            await db.dispose_engine()

        assert len(cache.config.rules) == 1
        assert not cache.loaded_from_postgres

    @pytest.mark.asyncio
    async def test_without_postgres_or_file_the_service_refuses_to_start(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")
        monkeypatch.setattr(settings, "database_pool_size", 0)
        await db.dispose_engine()
        try:
            with pytest.raises(RuntimeError, match="no alert cache"):
                await alert_service._start_cache(AlertCache(str(tmp_path / "missing.json")))
        finally:
            await db.dispose_engine()


def test_the_telegram_address_can_point_at_a_test_server(monkeypatch):
    monkeypatch.setattr(settings, "telegram_api_url", "http://fake-telegram:8080/")
    monkeypatch.setattr(settings, "telegram_bot_token", "1:tok")

    assert telegram_dispatcher._send_url() == "http://fake-telegram:8080/bot1:tok/sendMessage"


# ── The service's own /health ────────────────────────────────────────────────

class TestHealthEndpoint:
    def test_listen_values(self):
        assert alert_health.parse_listen("10.0.0.10:8021") == ("10.0.0.10", 8021)
        assert alert_health.parse_listen(":8021") == ("0.0.0.0", 8021)
        for bad in ("8021", "host:", "host:99999", "host:port"):
            with pytest.raises(ValueError):
                alert_health.parse_listen(bad)

    @staticmethod
    def _registry(beat: bool = True) -> TaskRegistry:
        registry = TaskRegistry()
        registry.register("alert-evaluator", stale_after_seconds=150)
        registry.mark_running("alert-evaluator")
        if beat:
            registry.beat("alert-evaluator")
        return registry

    @staticmethod
    async def _ok() -> None:
        return None

    @staticmethod
    async def _down() -> None:
        raise ConnectionError("nats down")

    @pytest.mark.asyncio
    async def test_postgres_down_is_reported_but_the_service_is_healthy(self):
        status, body = await alert_health.report(self._registry(), self._ok, lambda: False)

        assert status == 200
        assert body["dependencies"] == {"nats": "ok", "postgres": "down"}

    @pytest.mark.asyncio
    async def test_without_nats_or_a_working_evaluator_it_cannot_alert(self):
        assert (await alert_health.report(self._registry(), self._down, lambda: True))[0] == 503
        registry = self._registry()
        registry.mark_stopped("alert-evaluator", restarting=True)
        assert (await alert_health.report(registry, self._ok, lambda: True))[0] == 503

    @pytest.mark.asyncio
    async def test_the_endpoint_answers_over_http(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        task = asyncio.create_task(alert_health.serve(f"127.0.0.1:{port}", self._registry(), self._ok, lambda: None))
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                for _ in range(50):
                    try:
                        resp = await client.get("/health")
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.05)
                missing = await client.get("/other")
                posted = await client.post("/health")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert resp.status_code == 200
        assert resp.json()["dependencies"] == {"nats": "ok"}
        assert [t["name"] for t in resp.json()["tasks"]] == ["alert-evaluator"]
        assert (missing.status_code, posted.status_code) == (404, 405)
