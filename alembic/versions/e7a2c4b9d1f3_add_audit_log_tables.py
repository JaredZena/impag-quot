"""add audit log tables (Actividad)

audit_request, audit_change, client_event, replay_session: who changed what,
which requests failed, which errors people saw in the admin, and the index of
session recordings (the recordings themselves live in R2, not here).
docs/AUDIT_LOG_PLAN.md. The app writes nothing to them until they exist.

Hand-written (autogenerate is NOT trusted on this DB — see MIGRATIONS.md).
Only the four new tables are touched.

Revision ID: e7a2c4b9d1f3
Revises: d4f2a8c6e1b9
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7a2c4b9d1f3"
down_revision: str | Sequence[str] | None = "d4f2a8c6e1b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audit_request",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_key", sa.String(36), nullable=False, unique=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(255), nullable=True),
        sa.Column("actor_kind", sa.String(10), nullable=False),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("query", sa.String(1000), nullable=True),
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("replay_session_id", sa.String(36), nullable=True),
        sa.Column("client_request_id", sa.String(36), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("user_agent", sa.String(400), nullable=True),
        sa.Column("request_body", sa.Text(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("traceback", sa.Text(), nullable=True),
    )
    op.create_index("ix_audit_request_at", "audit_request", ["at"])
    op.create_index("ix_audit_request_actor", "audit_request", ["actor"])
    op.create_index(
        "ix_audit_request_replay_session_id", "audit_request", ["replay_session_id"]
    )
    op.create_index(
        "ix_audit_request_client_request_id", "audit_request", ["client_request_id"]
    )

    op.create_table(
        "audit_change",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=True),
        sa.Column("replay_session_id", sa.String(36), nullable=True),
        sa.Column("actor", sa.String(255), nullable=True),
        sa.Column("actor_kind", sa.String(10), nullable=False),
        sa.Column("table_name", sa.String(80), nullable=False),
        sa.Column("row_id", sa.String(120), nullable=True),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("label", sa.String(300), nullable=True),
        sa.Column("search_text", sa.String(400), nullable=True),
        sa.Column("changes", sa.JSON(), nullable=True),
    )
    op.create_index("ix_audit_change_at", "audit_change", ["at"])
    op.create_index("ix_audit_change_request_key", "audit_change", ["request_key"])
    op.create_index(
        "ix_audit_change_replay_session_id", "audit_change", ["replay_session_id"]
    )
    op.create_index("ix_audit_change_actor", "audit_change", ["actor"])
    op.create_index("ix_audit_change_table_name", "audit_change", ["table_name"])
    op.create_index(
        "ix_audit_change_table_row", "audit_change", ["table_name", "row_id"]
    )

    op.create_table(
        "client_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("client_ts", sa.Float(), nullable=True),
        sa.Column("actor", sa.String(255), nullable=True),
        sa.Column("replay_session_id", sa.String(36), nullable=True),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(40), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=True),
        sa.Column("page_url", sa.String(1000), nullable=True),
        sa.Column("client_request_id", sa.String(36), nullable=True),
        sa.Column("status", sa.SmallInteger(), nullable=True),
        sa.Column("method", sa.String(8), nullable=True),
        sa.Column("endpoint", sa.String(500), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=True),
        sa.Column("user_agent", sa.String(400), nullable=True),
    )
    op.create_index("ix_client_event_at", "client_event", ["at"])
    op.create_index("ix_client_event_actor", "client_event", ["actor"])
    op.create_index(
        "ix_client_event_replay_session_id", "client_event", ["replay_session_id"]
    )
    op.create_index("ix_client_event_fingerprint", "client_event", ["fingerprint"])

    op.create_table(
        "replay_session",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("actor", sa.String(255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_ts", sa.Float(), nullable=True),
        sa.Column("last_ts", sa.Float(), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_url", sa.String(1000), nullable=True),
        sa.Column("last_url", sa.String(1000), nullable=True),
        sa.Column("user_agent", sa.String(400), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("storage_prefix", sa.String(200), nullable=False),
    )
    op.create_index("ix_replay_session_actor", "replay_session", ["actor"])
    op.create_index("ix_replay_session_started_at", "replay_session", ["started_at"])


def downgrade() -> None:
    op.drop_table("replay_session")
    op.drop_table("client_event")
    op.drop_table("audit_change")
    op.drop_table("audit_request")
