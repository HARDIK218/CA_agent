"""Initial schema for Indian CA Document Chase & Pre-Filing Extraction System.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-10 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

jsonb_compat = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("gstin", sa.String(length=15), nullable=True),
        sa.Column("pan", sa.String(length=10), nullable=True),
        sa.Column("dob_or_incorp_date", sa.Date(), nullable=True),
        sa.Column("account_last4", sa.String(length=4), nullable=True),
        sa.Column("whatsapp_number", sa.String(length=32), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("region", sa.String(length=10), server_default="IN", nullable=False),
        sa.Column("tier", sa.String(length=20), server_default="SMB", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_inbound_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_clients_email", "clients", ["email"], unique=False)
    op.create_index("ix_clients_gstin", "clients", ["gstin"], unique=False)
    op.create_index("ix_clients_pan", "clients", ["pan"], unique=False)
    op.create_index("ix_clients_whatsapp_number", "clients", ["whatsapp_number"], unique=False)

    op.create_table(
        "column_aliases",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("raw_header_normalized", sa.String(length=255), nullable=False),
        sa.Column("canonical_field", sa.String(length=128), nullable=False),
        sa.Column("doc_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="SEEDED", nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "raw_header_normalized", "doc_type", name="uq_column_aliases_header_doctype"
        ),
    )
    op.create_index("ix_column_aliases_doc_type", "column_aliases", ["doc_type"], unique=False)
    op.create_index(
        "ix_column_aliases_raw_header_normalized",
        "column_aliases",
        ["raw_header_normalized"],
        unique=False,
    )

    op.create_table(
        "webhook_events",
        sa.Column("provider_message_id", sa.String(length=255), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("provider_message_id"),
    )

    op.create_table(
        "client_credentials",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("client_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("doc_type", sa.String(length=64), nullable=False),
        sa.Column("encrypted_password", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_client_credentials_client_id", "client_credentials", ["client_id"], unique=False
    )

    op.create_table(
        "client_ledgers",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("client_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("ledger_name", sa.String(length=255), nullable=False),
        sa.Column("ledger_group", sa.String(length=255), nullable=False),
        sa.Column("gstin", sa.String(length=15), nullable=True),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "client_id", "ledger_name", name="uq_client_ledgers_client_ledger_name"
        ),
    )
    op.create_index("ix_client_ledgers_client_id", "client_ledgers", ["client_id"], unique=False)
    op.create_index("ix_client_ledgers_gstin", "client_ledgers", ["gstin"], unique=False)

    op.create_table(
        "document_requests",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("client_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("parent_request_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("filing_period", sa.String(length=7), nullable=False),
        sa.Column("doc_type", sa.String(length=64), nullable=False),
        sa.Column("internal_due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="PENDING", nullable=False),
        sa.Column("reminder_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_reminder_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_codes", jsonb_compat, nullable=False),
        sa.Column("raw_file_uri", sa.Text(), nullable=True),
        sa.Column("unlocked_file_uri", sa.Text(), nullable=True),
        sa.Column("archived_file_url", sa.Text(), nullable=True),
        sa.Column("file_sha256", sa.String(length=64), nullable=True),
        sa.Column("canonical_payload", jsonb_compat, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["parent_request_id"], ["document_requests.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_doc_req_client_period_doctype",
        "document_requests",
        ["client_id", "filing_period", "doc_type"],
        unique=False,
    )
    op.create_index(
        "ix_document_requests_client_id", "document_requests", ["client_id"], unique=False
    )
    op.create_index(
        "ix_document_requests_filing_period", "document_requests", ["filing_period"], unique=False
    )
    op.create_index(
        "ix_document_requests_internal_due_date",
        "document_requests",
        ["internal_due_date"],
        unique=False,
    )
    op.create_index(
        "ix_document_requests_parent_request_id",
        "document_requests",
        ["parent_request_id"],
        unique=False,
    )
    op.create_index("ix_document_requests_status", "document_requests", ["status"], unique=False)
    op.create_index(
        "uq_doc_req_client_period_sha256",
        "document_requests",
        ["client_id", "filing_period", "file_sha256"],
        unique=True,
        postgresql_where=sa.text("file_sha256 IS NOT NULL"),
        sqlite_where=sa.text("file_sha256 IS NOT NULL"),
    )

    op.create_table(
        "extracted_transactions",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("txn_hash", sa.String(length=64), nullable=False),
        sa.Column("canonical_json", jsonb_compat, nullable=False),
        sa.Column("mapped_ledger_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "is_new_vendor", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.ForeignKeyConstraint(["mapped_ledger_id"], ["client_ledgers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["request_id"], ["document_requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_extracted_transactions_mapped_ledger_id",
        "extracted_transactions",
        ["mapped_ledger_id"],
        unique=False,
    )
    op.create_index(
        "ix_extracted_transactions_request_id",
        "extracted_transactions",
        ["request_id"],
        unique=False,
    )
    op.create_index(
        "ix_extracted_transactions_txn_hash",
        "extracted_transactions",
        ["txn_hash"],
        unique=False,
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("details", jsonb_compat, nullable=False),
        sa.Column(
            "timestamp",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["request_id"], ["document_requests.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"], unique=False)
    op.create_index("ix_audit_logs_request_id", "audit_logs", ["request_id"], unique=False)
    op.create_index("ix_audit_logs_timestamp", "audit_logs", ["timestamp"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_audit_logs_timestamp", table_name="audit_logs")
    op.drop_index("ix_audit_logs_request_id", table_name="audit_logs")
    op.drop_index("ix_audit_logs_action", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_index("ix_extracted_transactions_txn_hash", table_name="extracted_transactions")
    op.drop_index("ix_extracted_transactions_request_id", table_name="extracted_transactions")
    op.drop_index("ix_extracted_transactions_mapped_ledger_id", table_name="extracted_transactions")
    op.drop_table("extracted_transactions")

    op.drop_index("uq_doc_req_client_period_sha256", table_name="document_requests")
    op.drop_index("ix_document_requests_status", table_name="document_requests")
    op.drop_index("ix_document_requests_parent_request_id", table_name="document_requests")
    op.drop_index("ix_document_requests_internal_due_date", table_name="document_requests")
    op.drop_index("ix_document_requests_filing_period", table_name="document_requests")
    op.drop_index("ix_document_requests_client_id", table_name="document_requests")
    op.drop_index("ix_doc_req_client_period_doctype", table_name="document_requests")
    op.drop_table("document_requests")

    op.drop_index("ix_client_ledgers_gstin", table_name="client_ledgers")
    op.drop_index("ix_client_ledgers_client_id", table_name="client_ledgers")
    op.drop_table("client_ledgers")

    op.drop_index("ix_client_credentials_client_id", table_name="client_credentials")
    op.drop_table("client_credentials")

    op.drop_table("webhook_events")

    op.drop_index("ix_column_aliases_raw_header_normalized", table_name="column_aliases")
    op.drop_index("ix_column_aliases_doc_type", table_name="column_aliases")
    op.drop_table("column_aliases")

    op.drop_index("ix_clients_whatsapp_number", table_name="clients")
    op.drop_index("ix_clients_pan", table_name="clients")
    op.drop_index("ix_clients_gstin", table_name="clients")
    op.drop_index("ix_clients_email", table_name="clients")
    op.drop_table("clients")
