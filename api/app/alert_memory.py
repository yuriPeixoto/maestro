"""Where the evaluator writes alert state: Postgres, or memory while Postgres is away.

Normally every change of state, and every "about to tell the channels", is a compare-and-set
in Postgres (app.alert_store), which is what keeps two evaluators from sending twice. When the
alerting service cannot reach Postgres it keeps judging (app.alert_evaluator), and these
writes go to `MemoryStates` instead, starting from the state it last read. Only one alerting
service runs, so nothing else changes the state meanwhile, except an acknowledgement, which
needs the API and therefore Postgres too.

When Postgres is back, `write_back` stores each state that changed with a compare-and-set
against the version Postgres had when it went away. A row that moved meanwhile keeps what
Postgres has: that is logged, never overwritten. Deliveries that failed while Postgres was away
are handed to app.notification_retries then.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app import alert_store, notification_retries
from app.alert_config import state_key
from app.alert_store import AlertRule, AlertState, RuleToEvaluate
from app.delivery import Notification

logger = logging.getLogger(__name__)


class StateStore(Protocol):
    async def change_state(
        self, rule_id: UUID, server_id: str, read: AlertState, new: AlertState, event_id: UUID, at: datetime,
    ) -> int | None: ...

    async def mark_notified(
        self, rule_id: UUID, server_id: str, version: int, notified_state: str, at: datetime,
    ) -> int | None: ...

    async def keep_for_retry(self, channel_id: UUID, notification: Notification, error: str) -> None: ...


class PostgresStates:
    """The normal store: compare-and-set in Postgres, failed deliveries kept there for a retry."""

    async def change_state(self, rule_id, server_id, read, new, event_id, at):
        return await alert_store.change_state(rule_id, server_id, read, new, event_id, at=at)

    async def mark_notified(self, rule_id, server_id, version, notified_state, at):
        return await alert_store.mark_notified(rule_id, server_id, version, notified_state, at)

    async def keep_for_retry(self, channel_id, notification, error):
        await notification_retries.schedule(channel_id, notification, error)


@dataclass(frozen=True)
class _HeldRetry:
    channel_id: UUID
    notification: Notification
    error: str


@dataclass(frozen=True)
class WriteBack:
    written: int
    kept_by_postgres: int
    retries: int


class MemoryStates:
    """The store while Postgres is away. Same compare-and-set rules, on a copy of the state."""

    def __init__(self, base: dict[str, AlertState]) -> None:
        self._base = dict(base)
        self._current = dict(base)
        # Version each changed alert had in Postgres; what write_back compares against.
        self._read_versions: dict[str, int | None] = {}
        self._retries: list[_HeldRetry] = []

    @property
    def pending(self) -> bool:
        return bool(self._read_versions or self._retries)

    def items(self, pairs: list[tuple[AlertRule, str, int | None]]) -> list[RuleToEvaluate]:
        return [
            RuleToEvaluate(rule, server_id, group_id, self._current.get(state_key(rule.rule_id, server_id), AlertState()))
            for rule, server_id, group_id in pairs
        ]

    def _touch(self, key: str) -> None:
        if key not in self._read_versions:
            base = self._base.get(key)
            self._read_versions[key] = base.version if base is not None else None

    async def change_state(self, rule_id, server_id, read, new, event_id, at):
        key = state_key(rule_id, server_id)
        current = self._current.get(key, AlertState())
        if current.version != read.version:
            return None
        self._touch(key)
        opened_or_closed = read.is_open != new.is_open
        version = (current.version or 0) + 1
        self._current[key] = replace(
            current, state=new.state, last_fired_at=new.last_fired_at, last_resolved_at=new.last_resolved_at,
            last_event_id=event_id, changed_at=at, version=version,
            acknowledged_at=None if opened_or_closed else current.acknowledged_at,
            acknowledged_by=None if opened_or_closed else current.acknowledged_by,
        )
        return version

    async def mark_notified(self, rule_id, server_id, version, notified_state, at):
        key = state_key(rule_id, server_id)
        current = self._current.get(key)
        if current is None or current.version != version:
            return None
        self._touch(key)
        self._current[key] = replace(
            current, notified_state=notified_state, last_notified_at=at, version=version + 1,
        )
        return version + 1

    async def keep_for_retry(self, channel_id, notification, error):
        if notification.lines:
            self._retries.append(_HeldRetry(channel_id, notification, error))

    async def write_back(self) -> WriteBack:
        """Store what changed while Postgres was away. Raises when Postgres fails again; what was
        not written yet stays pending for the next attempt."""
        written = kept = 0
        for key in list(self._read_versions):
            rule_id, server_id = key.split("|", 1)
            stored = await alert_store.restore_state(UUID(rule_id), server_id, self._read_versions[key], self._current[key])
            del self._read_versions[key]
            if stored is None:
                kept += 1
                logger.warning(
                    "alert_evaluator: rule %s on %s changed in Postgres while it was unreachable; kept that",
                    rule_id, server_id,
                )
                continue
            written += 1
        retries = 0
        while self._retries:
            held = self._retries[0]
            await notification_retries.schedule(held.channel_id, held.notification, held.error)
            self._retries.pop(0)
            retries += 1
        return WriteBack(written, kept, retries)
