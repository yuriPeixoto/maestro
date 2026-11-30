"""The alerting service's copy of the alert configuration, kept current by Postgres notifications.

A trigger on every table the configuration comes from (rules, channels, silences, maintenance,
servers, groups; Alembic 0007) calls `pg_notify('maestro_alert_config', <table>)` after each
statement, whoever wrote it: the API, the worker, or someone in a SQL client. The service
LISTENs on a connection of its own and reloads the whole configuration (app.alert_config) when
told, a moment later so a burst of changes is one reload. It also reloads after reconnecting,
since notifications sent while it was away are lost, and every SAFETY_RELOAD_SECONDS.

Each reload, and the alert state the evaluator reads, is written to a file (atomically): a
service that starts while Postgres is unreachable judges with what it last knew instead of
nothing.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url

from app import alert_config
from app.alert_config import AlertConfig, Snapshot, state_key
from app.alert_store import AlertState, RuleToEvaluate
from app.config import settings

logger = logging.getLogger(__name__)

NOTIFY_CHANNEL = "maestro_alert_config"
SAFETY_RELOAD_SECONDS = 600.0
# Changes usually come in bursts (a rule and its channel, a window and its occurrences).
DEBOUNCE_SECONDS = 1.0
# How often the listening connection is checked, and how long to wait before reconnecting.
_PING_SECONDS = 30.0
_PING_TIMEOUT_SECONDS = 5.0
_RECONNECT_SECONDS = 5.0


def listen_dsn(url: str) -> str:
    """The plain postgresql:// form asyncpg takes, from MAESTRO_DATABASE_URL."""
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


class AlertCache:
    def __init__(self, path: str = "") -> None:
        self.config = AlertConfig()
        self.states: dict[str, AlertState] = {}
        self._path = Path(path) if path else None
        # True once the configuration came from Postgres in this process, not from the file.
        self.loaded_from_postgres = False

    async def reload(self) -> None:
        self.config = await alert_config.load()
        self.loaded_from_postgres = True
        self.save()

    def remember(self, items: list[RuleToEvaluate]) -> None:
        """Keep the state the evaluator just read from Postgres, for when it cannot."""
        for item in items:
            self.states[state_key(item.rule.rule_id, item.server_id)] = item.state
        self.save()

    def save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            data = alert_config.dump(Snapshot(self.config, self.states))
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".alert-cache-")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                os.replace(tmp, self._path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except Exception as exc:
            logger.warning("alert_cache: could not write %s: %s", self._path, exc)

    def load_file(self) -> bool:
        """Start from the file the last run left. False when there is none or it is unreadable."""
        if self._path is None or not self._path.exists():
            return False
        try:
            snapshot = alert_config.parse(self._path.read_bytes())
        except Exception as exc:
            logger.warning("alert_cache: ignoring unreadable %s: %s", self._path, exc)
            return False
        self.config, self.states = snapshot.config, snapshot.states
        logger.info(
            "alert_cache: %d rules and %d channels from %s (read from Postgres at %s)",
            len(self.config.rules), len(self.config.channels), self._path, self.config.loaded_at,
        )
        return True

    async def listen_forever(self, on_listening: Callable[[], None] = lambda: None) -> None:
        """LISTEN and reload until cancelled. Never raises: a lost connection is retried."""
        while True:
            try:
                await self._listen_once(on_listening)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("alert_cache: not listening for changes (%s); retrying in %.0fs", exc, _RECONNECT_SECONDS)
            await asyncio.sleep(_RECONNECT_SECONDS)

    async def _listen_once(self, on_listening: Callable[[], None]) -> None:
        changed = asyncio.Event()
        lost = asyncio.Event()
        conn = await asyncpg.connect(
            listen_dsn(settings.database_url), timeout=_PING_TIMEOUT_SECONDS,
            server_settings={"application_name": "maestro-alerts-listen"},
        )
        try:
            conn.add_termination_listener(lambda _conn: lost.set())
            await conn.add_listener(NOTIFY_CHANNEL, lambda *_args: changed.set())
            # Whatever changed while nobody listened is in this reload.
            await self.reload()
            logger.info("alert_cache: listening for configuration changes (%d rules)", len(self.config.rules))
            on_listening()
            since_reload = 0.0
            while not lost.is_set():
                started = asyncio.get_running_loop().time()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), timeout=_PING_SECONDS)
                since_reload += asyncio.get_running_loop().time() - started
                if changed.is_set():
                    await asyncio.sleep(DEBOUNCE_SECONDS)
                    changed.clear()
                    await self.reload()
                    since_reload = 0.0
                    logger.info("alert_cache: configuration reloaded after a change")
                elif since_reload >= SAFETY_RELOAD_SECONDS:
                    await self.reload()
                    since_reload = 0.0
                else:
                    await asyncio.wait_for(conn.execute("SELECT 1"), timeout=_PING_TIMEOUT_SECONDS)
                on_listening()
            raise ConnectionError("the listening connection was closed")
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.close(), timeout=_PING_TIMEOUT_SECONDS)
