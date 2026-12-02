"""Tell the alerting service when the alert configuration changes (LISTEN/NOTIFY).

After every statement that changes a table the alert configuration comes from, a trigger calls
`pg_notify('maestro_alert_config', <table>)`. The alerting service (app.alert_cache) listens on
that channel and reloads its cached configuration right away, instead of reading it every
cycle. Statement-level triggers: one notification per statement, however many rows it touched,
and Postgres folds identical notifications of one transaction into one. A change made outside
Maestro (a SQL client) notifies too. No table changes.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-30
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHANNEL = "maestro_alert_config"
TABLES = (
    "alert_rules",
    "alert_channels",
    "alert_silences",
    "maintenance_windows",
    "maintenance_occurrences",
    "servers",
    "server_groups",
)


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION maestro_alert_config_changed() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        f"  PERFORM pg_notify('{CHANNEL}', TG_TABLE_NAME);\n"
        "  RETURN NULL;\n"
        "END\n"
        "$$"
    )
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_alert_config_notify AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}"
            " FOR EACH STATEMENT EXECUTE FUNCTION maestro_alert_config_changed()"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_alert_config_notify ON {table}")
    op.execute("DROP FUNCTION IF EXISTS maestro_alert_config_changed()")
