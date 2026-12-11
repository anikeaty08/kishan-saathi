"""Add leases for in-app Realtime calls."""

import sqlalchemy as sa
from alembic import op

revision = "20260820_0021"
down_revision = "20260820_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "realtime_voice_leases",
        sa.Column("farmer_id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("call_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("provider_id", sa.String(128)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("input_item_id", sa.String(128)),
        sa.Column("review_message_id", sa.Uuid()),
        sa.Column("turn_failed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["farmer_id"], ["farmer_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["chat_id"], ["chat_sessions.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_realtime_voice_leases_expires_at", "realtime_voice_leases", ["expires_at"])


def downgrade() -> None:
    op.drop_table("realtime_voice_leases")
