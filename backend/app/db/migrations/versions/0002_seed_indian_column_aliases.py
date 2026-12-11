"""Seed initial Indian column_aliases dictionary.

Revision ID: 0002_seed_indian_column_aliases
Revises: 0001_initial_schema
Create Date: 2026-12-10 00:05:00.000000
"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa

from backend.app.db.schemas import AliasStatus
from backend.app.graph.node_normalize import SEEDED_RAW_SYNONYMS, normalize_header


revision: str = "0002_seed_indian_column_aliases"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


column_aliases_table = sa.table(
    "column_aliases",
    sa.column("id", sa.Uuid(as_uuid=True)),
    sa.column("raw_header_normalized", sa.String(length=255)),
    sa.column("canonical_field", sa.String(length=128)),
    sa.column("doc_type", sa.String(length=64)),
    sa.column("status", sa.String(length=32)),
)


def upgrade() -> None:
    bind = op.get_bind()
    existing = {
        (row[0], row[1])
        for row in bind.execute(
            sa.select(
                column_aliases_table.c.raw_header_normalized,
                column_aliases_table.c.doc_type,
            )
        ).fetchall()
    }

    rows_to_insert = []
    seen = set(existing)
    for doc_type, fields in SEEDED_RAW_SYNONYMS.items():
        for canonical_field, variants in fields.items():
            for variant in variants:
                norm = normalize_header(variant)
                if norm and (norm, doc_type) not in seen:
                    seen.add((norm, doc_type))
                    rows_to_insert.append(
                        {
                            "id": uuid.uuid4(),
                            "raw_header_normalized": norm,
                            "canonical_field": canonical_field,
                            "doc_type": doc_type,
                            "status": AliasStatus.SEEDED.value,
                        }
                    )

    if rows_to_insert:
        op.bulk_insert(column_aliases_table, rows_to_insert)


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        column_aliases_table.delete().where(
            column_aliases_table.c.status == AliasStatus.SEEDED.value
        )
    )
