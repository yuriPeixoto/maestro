"""What the alerting service needs to judge and route alerts, read from Postgres in one go.

`AlertConfig` is a snapshot: the active rules and channels, which group each known server is in
and its label, the silences in force or to come, and the maintenance occurrences that have not
ended. Everything the evaluator asks of it is answered here, without the database, so the
alerting service keeps judging with the last snapshot while Postgres is unreachable
(app.alert_cache). Silences and maintenance are kept with their times, and `quiet_at` tells which
apply at a given moment, so a snapshot stays right as time passes.

Alert state is not part of the configuration: the evaluator reads it from Postgres each cycle,
and keeps its own copy only while Postgres is away (app.alert_memory).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import TypeAdapter
from sqlalchemy import func, select

from app import alert_store, db, rule_scope, silences
from app.alert_store import AlertChannel, AlertRule, AlertState
from app.models import AlertChannelRow, AlertRuleRow, MaintenanceOccurrenceRow, MaintenanceWindowRow, ServerRow
from app.quiet import QuietNow
from app.silences import Silence


@dataclass(frozen=True)
class MaintenanceSpan:
    server_id: str
    starts_at: datetime
    ends_at: datetime

    def covers(self, at: datetime) -> bool:
        return self.starts_at <= at < self.ends_at


@dataclass
class AlertConfig:
    rules: list[AlertRule] = field(default_factory=list)
    channels: list[AlertChannel] = field(default_factory=list)
    # Every server Maestro knows (the `servers` table), with its group (None: no group).
    groups: dict[str, int | None] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    silences: list[Silence] = field(default_factory=list)
    maintenance: list[MaintenanceSpan] = field(default_factory=list)
    loaded_at: datetime | None = None

    def knows(self, server_id: str) -> bool:
        return server_id in self.groups

    def group_of(self, server_id: str) -> int | None:
        return self.groups.get(server_id)

    def rules_for(self, server_ids: list[str]) -> list[tuple[AlertRule, str, int | None]]:
        """Every rule judged on these servers, as (rule, server, group): the winners that are on."""
        pairs = []
        for server_id in server_ids:
            group_id = self.group_of(server_id)
            pairs.extend((rule, server_id, group_id) for rule in rule_scope.effective(self.rules, server_id, group_id))
        return pairs

    def channels_reaching(self, server_id: str, group_id: int | None) -> list[AlertChannel]:
        """Global, group and server channels of this server, in the order alert_store gives them."""
        reaching = [channel for channel in self.channels if channel.place.covers(server_id, group_id)]
        return sorted(reaching, key=lambda channel: (channel.rule_id is not None, channel.created_at))

    def labels_of(self, server_ids: list[str]) -> dict[str, str]:
        return {server_id: self.labels[server_id] for server_id in server_ids if server_id in self.labels}

    def quiet_at(self, at: datetime) -> QuietNow:
        active = [s for s in self.silences if s.starts_at <= at < s.ends_at]
        in_maintenance = {span.server_id for span in self.maintenance if span.covers(at)}
        return QuietNow(active, in_maintenance)


@dataclass
class Snapshot:
    """What the alerting service writes to disk: the configuration and the alert state it last
    read, so that it can start and keep judging while Postgres is unreachable."""
    config: AlertConfig
    states: dict[str, AlertState] = field(default_factory=dict)


_SNAPSHOT = TypeAdapter(Snapshot)


def state_key(rule_id, server_id: str) -> str:
    return f"{rule_id}|{server_id}"


def dump(snapshot: Snapshot) -> bytes:
    return _SNAPSHOT.dump_json(snapshot)


def parse(raw: bytes | str) -> Snapshot:
    return _SNAPSHOT.validate_json(raw)


async def _rules() -> list[AlertRule]:
    async with db.session() as s:
        rows = await s.scalars(
            select(AlertRuleRow).where(AlertRuleRow.deleted_at.is_(None))
            .order_by(AlertRuleRow.created_at, AlertRuleRow.rule_id)
        )
        return [alert_store._rule(row) for row in rows]


async def _channels() -> list[AlertChannel]:
    async with db.session() as s:
        rows = await s.scalars(
            select(AlertChannelRow).where(AlertChannelRow.deleted_at.is_(None))
            .order_by(AlertChannelRow.rule_id.nulls_first(), AlertChannelRow.created_at)
        )
        return [alert_store._channel(row) for row in rows]


async def _servers() -> tuple[dict[str, int | None], dict[str, str]]:
    async with db.session() as s:
        rows = (await s.execute(select(ServerRow.server_id, ServerRow.group_id, ServerRow.label))).all()
    groups = {server_id: group_id for server_id, group_id, _label in rows}
    labels = {server_id: label for server_id, _group, label in rows if label is not None}
    return groups, labels


async def _maintenance() -> list[MaintenanceSpan]:
    """Occurrences that have not ended, of windows that were not cancelled. Weekly windows are
    written HORIZON ahead (app.maintenance), so this covers weeks without the database."""
    async with db.session() as s:
        rows = await s.execute(
            select(
                MaintenanceOccurrenceRow.server_id,
                func.lower(MaintenanceOccurrenceRow.during),
                func.upper(MaintenanceOccurrenceRow.during),
            )
            .join(MaintenanceWindowRow, MaintenanceWindowRow.window_id == MaintenanceOccurrenceRow.window_id)
            .where(MaintenanceWindowRow.deleted_at.is_(None), func.upper(MaintenanceOccurrenceRow.during) > func.now())
            .order_by(func.lower(MaintenanceOccurrenceRow.during))
        )
        return [MaintenanceSpan(server_id, starts, ends) for server_id, starts, ends in rows]


async def load() -> AlertConfig:
    rules, channels, (groups, labels), quiet, spans = await asyncio.gather(
        _rules(), _channels(), _servers(), silences.list_silences(), _maintenance(),
    )
    return AlertConfig(rules, channels, groups, labels, quiet, spans, datetime.now(timezone.utc))
