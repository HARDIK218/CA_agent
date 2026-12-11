"""Add Phase 3 scheduler fields (last_reminded_at, seeded_at, is_seeded, client due schedules).

Revision ID: 0003_phase3_scheduler_fields
Revises: 0002_seed_indian_column_aliases
Create Date: 2026-12-10 00:10:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0003_phase3_scheduler_fields"
down_revision: Union[str, None] = "0002_seed_indian_column_aliases"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

jsonb_compat = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "internal_due_day",
            sa.Integer(),
            server_default=sa.text("10"),
            nullable=False,
        ),
    )
    op.add_column(
        "clients",
        sa.Column("required_doc_types", jsonb_compat, nullable=True),
    )

    op.add_column(
        "document_requests",
        sa.Column(
            "is_seeded",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "document_requests",
        sa.Column("seeded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.alter_column(
        "document_requests",
        "last_reminder_at",
        new_column_name="last_reminded_at",
    )
    op.create_index(
        "uq_doc_req_seeded_client_period_doctype",
        "document_requests",
        ["client_id", "filing_period", "doc_type"],
        unique=True,
        postgresql_where=sa.text("is_seeded IS TRUE"),
        sqlite_where=sa.text("is_seeded = 1"),
    )


def downgrade() -> None:
    op.drop_index("uq_doc_req_seeded_client_period_doctype", table_name="document_requests")
    op.alter_column(
        "document_requests",
        "last_reminded_at",
        new_column_name="last_reminder_at",
    )
    op.drop_column("document_requests", "seeded_at")
    op.drop_column("document_requests", "is_seeded")
    op.drop_column("clients", "required_doc_types")
    op.drop_column("clients", "internal_due_day")
