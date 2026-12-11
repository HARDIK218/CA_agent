import uuid
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


JSONBCompat = JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql")


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    gstin: Mapped[Optional[str]] = mapped_column(String(15), nullable=True, index=True)
    pan: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, index=True)
    dob_or_incorp_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    account_last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    whatsapp_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    region: Mapped[str] = mapped_column(String(10), nullable=False, default="IN", server_default="IN")
    tier: Mapped[str] = mapped_column(String(20), nullable=False, default="SMB", server_default="SMB")
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    internal_due_day: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default=text("10")
    )
    required_doc_types: Mapped[Optional[list[str]]] = mapped_column(
        JSONBCompat, nullable=True
    )
    last_inbound_message_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    credentials: Mapped[list["ClientCredential"]] = relationship(
        back_populates="client", cascade="all, delete-orphan"
    )
    ledgers: Mapped[list["ClientLedger"]] = relationship(
        back_populates="client", cascade="all, delete-orphan"
    )
    document_requests: Mapped[list["DocumentRequest"]] = relationship(
        back_populates="client", cascade="all, delete-orphan"
    )


class ClientCredential(Base):
    __tablename__ = "client_credentials"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    doc_type: Mapped[str] = mapped_column(String(64), nullable=False, default="BANK_STATEMENT")
    encrypted_password: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    client: Mapped["Client"] = relationship(back_populates="credentials")


class ClientLedger(Base):
    __tablename__ = "client_ledgers"
    __table_args__ = (
        UniqueConstraint("client_id", "ledger_name", name="uq_client_ledgers_client_ledger_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ledger_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ledger_group: Mapped[str] = mapped_column(String(255), nullable=False)
    gstin: Mapped[Optional[str]] = mapped_column(String(15), nullable=True, index=True)

    client: Mapped["Client"] = relationship(back_populates="ledgers")


class DocumentRequest(Base):
    __tablename__ = "document_requests"
    __table_args__ = (
        Index(
            "uq_doc_req_client_period_sha256",
            "client_id",
            "filing_period",
            "file_sha256",
            unique=True,
            postgresql_where=text("file_sha256 IS NOT NULL"),
            sqlite_where=text("file_sha256 IS NOT NULL"),
        ),
        Index(
            "ix_doc_req_client_period_doctype",
            "client_id",
            "filing_period",
            "doc_type",
        ),
        Index(
            "uq_doc_req_seeded_client_period_doctype",
            "client_id",
            "filing_period",
            "doc_type",
            unique=True,
            postgresql_where=text("is_seeded IS TRUE"),
            sqlite_where=text("is_seeded = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_requests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    filing_period: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    doc_type: Mapped[str] = mapped_column(String(64), nullable=False)
    internal_due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING", server_default="PENDING", index=True
    )
    is_seeded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    seeded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reminder_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_reminded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_codes: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBCompat, nullable=False, default=list
    )
    raw_file_uri: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    unlocked_file_uri: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    archived_file_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    canonical_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSONBCompat, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    client: Mapped["Client"] = relationship(back_populates="document_requests")
    parent_request: Mapped[Optional["DocumentRequest"]] = relationship(
        remote_side=[id], backref="child_requests"
    )
    extracted_transactions: Mapped[list["ExtractedTransaction"]] = relationship(
        back_populates="document_request", cascade="all, delete-orphan"
    )
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="document_request")


class ColumnAlias(Base):
    __tablename__ = "column_aliases"
    __table_args__ = (
        UniqueConstraint("raw_header_normalized", "doc_type", name="uq_column_aliases_header_doctype"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    raw_header_normalized: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    canonical_field: Mapped[str] = mapped_column(String(128), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="SEEDED", server_default="SEEDED"
    )


class ExtractedTransaction(Base):
    __tablename__ = "extracted_transactions"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    txn_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    canonical_json: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False)
    mapped_ledger_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("client_ledgers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_new_vendor: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    document_request: Mapped["DocumentRequest"] = relationship(
        back_populates="extracted_transactions"
    )
    mapped_ledger: Mapped[Optional["ClientLedger"]] = relationship()


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    provider_message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_requests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False, default=dict)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    document_request: Mapped[Optional["DocumentRequest"]] = relationship(
        back_populates="audit_logs"
    )
