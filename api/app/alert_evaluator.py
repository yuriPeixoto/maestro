"""Judges every alert rule each cycle, and tells the channels what changed.

Rules and their state live in Postgres (app.alert_store); each server is judged by the
rules that win there (app.rule_scope). A rule is FIRING, NO_DATA (its metric stopped
arriving), or calm (INACTIVE, RESOLVED). A change of state is applied with a
compare-and-set on the state's version, then goes to the ClickHouse history; if that
insert fails the alert is still delivered, because a notification matters more than a
history row. Only the evaluator holding the advisory lock works; another stands by.

What the channels hear is decided apart from the state, against `notified_state` (what
they last heard):

- while a server is in maintenance or a silence covers the alert (app.quiet), nothing is
  sent; when the quiet ends, a state that changed meanwhile is announced, saying when;
- "no data" of a server that sends no heartbeat is not sent: "no signal" already says it;
- a firing alert nobody acknowledged repeats every `cooldown_minutes`;
- every line of one cycle for one server goes out as one message (app.alert_outbox).

Before a line is queued its `notified_state` is written with another compare-and-set, so
two evaluators never send it twice.

The evaluator runs in the alerting service (app.alert_service). Rules, channels, silences,
maintenance and server groups come from its cache (app.alert_cache), which Postgres keeps
current through LISTEN/NOTIFY; the state is read from Postgres every cycle. When Postgres
cannot be reached the evaluator keeps going on the cache and the state it last read, in
memory, and writes what changed back when Postgres returns (app.alert_memory).
"""
from __future__ import annotations

import asyncio
import logging
import operator as op
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app import alert_outbox, alert_store, db, heartbeats, maintenance, notification_retries, server_store
from app.alert_cache import AlertCache
from app.alert_memory import MemoryStates, PostgresStates, StateStore
from app.alert_outbox import Outgoing
from app.alert_store import (
    STATE_FIRING,
    STATE_NO_DATA,
    STATE_RESOLVED,
    AlertRule,
    AlertState,
    RuleToEvaluate,
)
from app.clickhouse import AlertEvent, ClickHouseReader, ClickHouseWriter
from app.config import settings
from app.default_rules import ensure_global_default_rules
from app.heartbeats import HeartbeatSource
from app.delivery import KIND_DATA_BACK, KIND_FIRING, KIND_NO_DATA, KIND_REMINDER, KIND_RESOLVED, Line
from app.notification_text import (
    alert_text,
    data_back_text,
    late_suffix,
    no_data_text,
    offline_suffix,
    reminder_text,
)
from app.quiet import QuietNow
from app.rule_values import HEARTBEAT_AGE_METRIC, current_rule_value, heartbeat_age_seconds

logger = logging.getLogger(__name__)

EVAL_INTERVAL_SECONDS = 30
# Longer than this to check or take the lock counts as Postgres being unreachable.
LOCK_CHECK_TIMEOUT_SECONDS = 10
MAINTENANCE_EXTEND_SECONDS = 3600
# A metric missing now is "no data" only if the server sent it in this lookback: one never
# collected (a typo in the rule, a metric this agent does not send) has nothing that stopped.
NO_DATA_LOOKBACK = timedelta(hours=24)
# A server that comes back after having no heartbeat sends some metrics only a minute or so later
# (disk, every 60 s). A "no data" that began during the outage waits this long after the return:
# if the metric arrives meanwhile, the channels never hear of it; if not, it is told then.
NO_DATA_GRACE_AFTER_RETURN = timedelta(minutes=3)
# How long a return is remembered, for the suffix of a "no data" told after the grace.
RETURN_MEMORY = timedelta(hours=1)

# Advisory lock key of the evaluator ("maestro" + 0x01): one evaluator works at a time.
EVALUATOR_LOCK_KEY = 0x6D61657374726F01

_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    ">":  op.gt,
    "<":  op.lt,
    ">=": op.ge,
    "<=": op.le,
    "==": op.eq,
}

_CALM = "calm"


# Whether the last cycle reached Postgres; None before the first cycle. For app.alert_health.
_postgres_reachable: bool | None = None


def postgres_reachable() -> bool | None:
    return _postgres_reachable


async def run_alert_evaluator(
    reader: ClickHouseReader,
    writer: ClickHouseWriter,
    cache: AlertCache,
    on_cycle: Callable[[], None] = lambda: None,
) -> None:
    """Judge every EVAL_INTERVAL_SECONDS until cancelled.

    With Postgres reachable: only while holding the advisory lock, state by compare-and-set
    there. Without it: from the cached configuration and the state last read, in memory
    (app.alert_memory), written back once Postgres answers again.
    """
    global _postgres_reachable
    beats = heartbeats.source()
    lock = db.AdvisoryLock(EVALUATOR_LOCK_KEY)
    standing_by = False
    memory: MemoryStates | None = None
    try:
        logger.info("alert_evaluator: started (interval=%ds)", EVAL_INTERVAL_SECONDS)
        while True:
            await asyncio.sleep(EVAL_INTERVAL_SECONDS)
            try:
                # A dropped network can leave the lock's connection hanging rather than failing.
                held = await asyncio.wait_for(lock.hold(), timeout=LOCK_CHECK_TIMEOUT_SECONDS)
                _postgres_reachable = True
            except Exception as exc:
                _postgres_reachable = False
                if memory is None:
                    logger.warning("alert_evaluator: Postgres unreachable (%s); judging from the cached configuration", exc)
                    memory = MemoryStates(cache.states)
                try:
                    await _evaluate_from_cache(reader, writer, beats, cache, memory)
                except Exception as exc:
                    logger.error("alert_evaluator: evaluation cycle without Postgres failed: %s", exc)
                    continue
                on_cycle()
                continue
            try:
                if not held:
                    if not standing_by:
                        logger.warning("alert_evaluator: another evaluator holds the lock; standing by")
                        standing_by = True
                    on_cycle()
                    continue
                if standing_by:
                    logger.info("alert_evaluator: took the lock; evaluating")
                    standing_by = False
                if memory is not None:
                    await _write_back(memory)
                    memory = None
                await _evaluate_all(reader, writer, beats, cache)
            except Exception as exc:
                logger.error("alert_evaluator: evaluation cycle failed: %s", exc)
                continue
            on_cycle()
    finally:
        await lock.release()


async def _write_back(memory: MemoryStates) -> None:
    if not memory.pending:
        logger.info("alert_evaluator: Postgres is back; nothing changed meanwhile")
        return
    result = await memory.write_back()
    logger.info(
        "alert_evaluator: Postgres is back; %d alert states written, %d kept as Postgres had them, %d deliveries"
        " queued for retry", result.written, result.kept_by_postgres, result.retries,
    )


@dataclass
class _Cycle:
    """What every rule of one cycle shares, and the lines it collects for the channels."""
    quiet: QuietNow = field(default_factory=QuietNow)
    labels: dict[str, str] = field(default_factory=dict)
    # Servers whose heartbeat is older than the offline limit.
    offline: set[str] = field(default_factory=set)
    outgoing: list[Outgoing] = field(default_factory=list)
    # Where state changes go: Postgres, or memory while Postgres is away.
    store: StateStore = field(default_factory=PostgresStates)
    # When each server that this evaluator saw without a heartbeat started sending one again.
    returned_at: dict[str, datetime] = field(default_factory=dict)

    def began_while_offline(self, server_id: str, state: AlertState) -> datetime | None:
        """When the server came back, if this "no data" began before that (the outage explains it)."""
        returned = self.returned_at.get(server_id)
        if returned is None or state.changed_at is None or state.changed_at >= returned:
            return None
        return returned


class _Returns:
    """Which servers came back from having no heartbeat, and when, as this evaluator saw it.

    Kept in memory: after a restart nothing counts as just back, which only means a "no data"
    from before the restart is announced as it was before this existed.
    """

    def __init__(self) -> None:
        self._offline: set[str] = set()
        self._returned_at: dict[str, datetime] = {}

    def note(self, server_ids: list[str], offline: set[str], now: datetime) -> dict[str, datetime]:
        for server_id in server_ids:
            if server_id in offline:
                self._offline.add(server_id)
                self._returned_at.pop(server_id, None)
            elif server_id in self._offline:
                self._offline.discard(server_id)
                self._returned_at[server_id] = now
        for server_id, at in list(self._returned_at.items()):
            if now - at > RETURN_MEMORY:
                del self._returned_at[server_id]
        return dict(self._returned_at)


_returns = _Returns()

_last_housekeeping: float | None = None


async def _housekeeping(force: bool) -> bool:
    """On the first cycle with Postgres and then at most once an hour: store the default rules if
    they never were, and keep the weekly maintenance windows' occurrences written ahead.
    True when it wrote something."""
    global _last_housekeeping
    now = time.monotonic()
    if not force and _last_housekeeping is not None and now - _last_housekeeping < MAINTENANCE_EXTEND_SECONDS:
        return False
    _last_housekeeping = now
    stored_defaults = await ensure_global_default_rules()
    added = await maintenance.extend_weekly_windows()
    if added:
        logger.info("alert_evaluator: %d maintenance occurrences written ahead", added)
    return stored_defaults or added > 0


async def _offline_servers(beats: HeartbeatSource, server_ids: list[str], now: datetime) -> set[str]:
    entries = await beats.get_many(server_ids)
    offline = set()
    for server_id, raw in zip(server_ids, entries):
        age = heartbeat_age_seconds(raw, now)
        if age is None or age > settings.offline_threshold_seconds:
            offline.add(server_id)
    return offline


async def _evaluate_all(
    reader: ClickHouseReader, writer: ClickHouseWriter, beats: HeartbeatSource, cache: AlertCache,
) -> None:
    """A cycle with Postgres: configuration from the cache, state from Postgres."""
    server_ids = sorted(await beats.all())
    if not server_ids:
        return
    first = not cache.loaded_from_postgres
    wrote = await _housekeeping(force=first)
    unknown = first or any(not cache.config.knows(server_id) for server_id in server_ids)
    if unknown:
        await server_store.register_servers(server_ids)
    if wrote or unknown:
        # The trigger tells the listener too, but this cycle should already judge a new server
        # with its group and with the default rules just stored, not wait for the notification.
        await cache.reload()
    config = cache.config
    now = _now()
    items = await alert_store.with_states(config.rules_for(server_ids))
    cache.remember(items)
    offline = await _offline_servers(beats, server_ids, now)
    cycle = _Cycle(
        config.quiet_at(now), config.labels_of(server_ids), offline,
        returned_at=_returns.note(server_ids, offline, now),
    )
    await _judge(items, reader, writer, beats, cycle)
    alert_outbox.send_soon(cycle.outgoing, writer, cycle.labels, config.channels_reaching)
    notification_retries.run_soon(writer)


async def _evaluate_from_cache(
    reader: ClickHouseReader, writer: ClickHouseWriter, beats: HeartbeatSource, cache: AlertCache, memory: MemoryStates,
) -> None:
    """A cycle without Postgres: configuration from the cache, state in memory. New servers are
    judged by the global rules; failed deliveries wait in memory for Postgres."""
    server_ids = sorted(await beats.all())
    if not server_ids:
        return
    config = cache.config
    now = _now()
    items = memory.items(config.rules_for(server_ids))
    offline = await _offline_servers(beats, server_ids, now)
    cycle = _Cycle(
        config.quiet_at(now), config.labels_of(server_ids), offline, store=memory,
        returned_at=_returns.note(server_ids, offline, now),
    )
    await _judge(items, reader, writer, beats, cycle)
    alert_outbox.send_soon(cycle.outgoing, writer, cycle.labels, config.channels_reaching, memory.keep_for_retry)


async def _judge(
    items: list[RuleToEvaluate], reader: ClickHouseReader, writer: ClickHouseWriter, beats: HeartbeatSource,
    cycle: _Cycle,
) -> None:
    for item in items:
        try:
            await _evaluate_rule(item, reader, writer, beats, cycle)
        except Exception as exc:
            logger.error("alert_evaluator: rule %s on %s failed: %s", item.rule.rule_id, item.server_id, exc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Judging ───────────────────────────────────────────────────────────────────

async def _is_breached(rule: AlertRule, server_id: str, value: float, reader: ClickHouseReader) -> bool | None:
    compare = _OPERATORS.get(rule.operator)
    if compare is None:
        logger.warning("alert_evaluator: unknown operator %r in rule %s", rule.operator, rule.rule_id)
        return None

    mode = rule.alert_mode or "static"
    static_breached = compare(value, rule.threshold) if mode in ("static", "both") else False
    ml_breached = False
    if mode in ("ml", "both"):
        # An episode open for at least 5 minutes, not one anomalous minute (ADR-014).
        score = await reader.get_open_episode_score(server_id, rule.metric_name)
        if score is not None:
            ml_breached = score >= rule.ml_score_threshold
        elif mode == "ml" and await reader.get_latest_anomaly_score(server_id, rule.metric_name) is None:
            # The anomaly job has no recent score for this metric: judge on the threshold instead.
            static_breached = compare(value, rule.threshold)
    return static_breached or ml_breached


def _in_cooldown(rule: AlertRule, state: AlertState, now: datetime) -> bool:
    """Do not fire again too soon after the last resolution."""
    if state.last_resolved_at is None:
        return False
    elapsed_minutes = (now - state.last_resolved_at).total_seconds() / 60
    return elapsed_minutes < rule.cooldown_minutes


async def _target_state(
    rule: AlertRule, state: AlertState, server_id: str, value: float | None, reader: ClickHouseReader, now: datetime,
) -> str | None:
    """The state the rule should move to now, or None to leave it as it is."""
    if value is None:
        # No heartbeat entry at all says nothing: the "no signal" rule judges the age.
        if rule.metric_name == HEARTBEAT_AGE_METRIC or state.state == STATE_NO_DATA:
            return None
        if not await reader.has_metric_since(server_id, rule.metric_name, now - NO_DATA_LOOKBACK):
            return None
        return STATE_NO_DATA

    breached = await _is_breached(rule, server_id, value, reader)
    if breached is None:
        return None
    if breached:
        if state.state == STATE_FIRING or _in_cooldown(rule, state, now):
            return None
        return STATE_FIRING
    if state.state in (STATE_FIRING, STATE_NO_DATA):
        return STATE_RESOLVED
    return None


def _moved(state: AlertState, target: str, now: datetime) -> AlertState:
    fired = now if target == STATE_FIRING else state.last_fired_at
    resolved = now if target == STATE_RESOLVED and state.state == STATE_FIRING else state.last_resolved_at
    return replace(state, state=target, last_fired_at=fired, last_resolved_at=resolved)


def _event(rule: AlertRule, server_id: str, value: float | None, state: str, at: datetime, event_id=None) -> AlertEvent:
    return AlertEvent(
        event_id=event_id or uuid4(), rule_id=rule.rule_id, server_id=server_id,
        metric_name=rule.metric_name, value=value if value is not None else 0.0, threshold=rule.threshold,
        severity=rule.severity, state=state, triggered_at=at,
    )


async def _evaluate_rule(
    item: RuleToEvaluate,
    reader: ClickHouseReader,
    writer: ClickHouseWriter,
    beats: HeartbeatSource,
    cycle: _Cycle | None = None,
) -> None:
    cycle = cycle or _Cycle()
    rule, state, server_id = item.rule, item.state, item.server_id
    now = _now()
    value = await current_rule_value(reader, beats, server_id, rule.metric_name)
    target = await _target_state(rule, state, server_id, value, reader, now)

    event = None
    if target is not None:
        new = _moved(state, target, now)
        event = _event(rule, server_id, value, target, now)
        version = await cycle.store.change_state(rule.rule_id, server_id, state, new, event.event_id, now)
        if version is None:
            logger.info("alert_evaluator: rule %s on %s changed elsewhere; skipping", rule.rule_id, server_id)
            return
        logger.info(
            "alert: %s rule=%s server=%s metric=%s value=%s %s %.2f",
            target, rule.rule_id, server_id, rule.metric_name,
            "none" if value is None else f"{value:.2f}", rule.operator, rule.threshold,
        )
        try:
            await writer.insert_alert_event(event)
        except Exception:
            logger.exception("alert_evaluator: event %s of rule %s left out of the history", event.event_id, rule.rule_id)
        opened_or_closed = state.is_open != new.is_open
        state = replace(
            new, version=version, changed_at=now, last_event_id=event.event_id,
            acknowledged_at=None if opened_or_closed else state.acknowledged_at,
            acknowledged_by=None if opened_or_closed else state.acknowledged_by,
        )

    await _announce(item, state, value, event, cycle, now)


# ── Announcing ────────────────────────────────────────────────────────────────

def _heard(state: str | None) -> str:
    """What a state means to a reader of the chat: firing, no data, or calm."""
    return state if state in (STATE_FIRING, STATE_NO_DATA) else _CALM


def _change_kind(told: str, now_is: str) -> str:
    if now_is == STATE_FIRING:
        return KIND_FIRING
    if now_is == STATE_NO_DATA:
        return KIND_NO_DATA
    return KIND_RESOLVED if told == STATE_FIRING else KIND_DATA_BACK


def _change_text(kind: str, event: AlertEvent, label: str | None) -> str:
    if kind == KIND_NO_DATA:
        return no_data_text(event, label)
    if kind == KIND_DATA_BACK:
        return data_back_text(event, label)
    return alert_text(event, label)


def _reminder_due(rule: AlertRule, state: AlertState, now: datetime) -> bool:
    if rule.cooldown_minutes <= 0 or state.acknowledged or state.last_notified_at is None:
        return False
    return now - state.last_notified_at >= timedelta(minutes=rule.cooldown_minutes)


def _line(
    item: RuleToEvaluate, state: AlertState, value: float | None, event: AlertEvent | None, cycle: _Cycle,
    now: datetime,
) -> tuple[Line, str] | None:
    """The line the channels should get about this alert now, and the state it tells them."""
    rule, server_id = item.rule, item.server_id
    if state.last_event_id is None:
        return None
    label = cycle.labels.get(server_id)
    told, now_is = _heard(state.notified_state), _heard(state.state)
    if event is None:
        # Nothing changed in this cycle: the line is about the alert as it stands.
        event = _event(rule, server_id, value, state.state, state.changed_at or now, event_id=state.last_event_id)

    if now_is != told:
        kind = _change_kind(told, now_is)
        text = _change_text(kind, event, label)
        if state.changed_at is not None and state.changed_at < now:
            seconds_ago = (now - state.changed_at).total_seconds()
            # Held back because the server had no heartbeat, or by a silence or maintenance.
            if kind == KIND_NO_DATA and cycle.began_while_offline(server_id, state) is not None:
                text += offline_suffix(seconds_ago)
            else:
                text += late_suffix(seconds_ago)
        return Line(kind, text, event), state.state
    if state.state == STATE_FIRING and _reminder_due(rule, state, now):
        open_since = state.last_fired_at or state.changed_at or now
        return Line(KIND_REMINDER, reminder_text(event, (now - open_since).total_seconds(), label), event), STATE_FIRING
    return None


async def _announce(
    item: RuleToEvaluate, state: AlertState, value: float | None, event: AlertEvent | None, cycle: _Cycle,
    now: datetime,
) -> None:
    rule, server_id = item.rule, item.server_id
    quiet_reason = cycle.quiet.reason(server_id, item.group_id, rule.rule_id)
    if quiet_reason is not None:
        if event is not None:
            logger.info("alert_evaluator: %s of rule %s on %s not sent (%s)", event.state, rule.rule_id, server_id, quiet_reason)
        return
    if state.state == STATE_NO_DATA and server_id in cycle.offline:
        return
    if state.state == STATE_NO_DATA and _heard(state.notified_state) != STATE_NO_DATA:
        returned = cycle.began_while_offline(server_id, state)
        if returned is not None and now - returned < NO_DATA_GRACE_AFTER_RETURN:
            return
    found = _line(item, state, value, event, cycle, now)
    if found is None:
        return
    line, telling = found
    if state.version is None:
        return
    if await cycle.store.mark_notified(rule.rule_id, server_id, state.version, telling, now) is None:
        logger.info("alert_evaluator: rule %s on %s announced elsewhere; skipping", rule.rule_id, server_id)
        return
    cycle.outgoing.append(Outgoing(line, item.group_id))

