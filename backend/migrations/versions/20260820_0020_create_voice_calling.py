"""Add farmer phone numbers and voice call logs.

Revision ID: 20260820_0020
Revises: 20260819_0019
Create Date: 2026-08-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260820_0020"
down_revision: str | None = "20260819_0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "farmer_profiles",
        sa.Column("phone_number", sa.String(length=20), nullable=True),
    )
    op.create_index(
        op.f("ix_farmer_profiles_phone_number"),
        "farmer_profiles",
        ["phone_number"],
        unique=True,
    )
    op.create_check_constraint(
        "ck_farmer_profiles_phone_e164",
        "farmer_profiles",
        "phone_number IS NULL OR phone_number LIKE '+%'",
    )

    op.create_table(
        "voice_call_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("farmer_id", sa.Uuid(), nullable=True),
        sa.Column("chat_id", sa.Uuid(), nullable=True),
        sa.Column("direction", sa.String(length=16), nullable=False),
        sa.Column("external_conversation_id", sa.String(length=128), nullable=False),
        sa.Column("phone_number", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="initiated", nullable=False),
        sa.Column("transcript_summary", sa.Text(), nullable=True),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["farmer_id"], ["farmer_profiles.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["chat_id"], ["chat_sessions.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "direction IN ('inbound', 'outbound')", name="ck_voice_call_logs_direction"
        ),
        sa.CheckConstraint(
            "status IN ('initiated', 'in_progress', 'completed', 'failed')",
            name="ck_voice_call_logs_status",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_voice_call_logs_farmer_id"), "voice_call_logs", ["farmer_id"]
    )
    op.create_index(op.f("ix_voice_call_logs_chat_id"), "voice_call_logs", ["chat_id"])
    op.create_index(op.f("ix_voice_call_logs_direction"), "voice_call_logs", ["direction"])
    op.create_index(op.f("ix_voice_call_logs_status"), "voice_call_logs", ["status"])
    op.create_unique_constraint(
        "uq_voice_call_logs_external_conversation",
        "voice_call_logs",
        ["external_conversation_id"],
    )


def downgrade() -> None:
    op.drop_table("voice_call_logs")
    op.drop_constraint("ck_farmer_profiles_phone_e164", "farmer_profiles", type_="check")
    op.drop_index(op.f("ix_farmer_profiles_phone_number"), table_name="farmer_profiles")
    op.drop_column("farmer_profiles", "phone_number")
