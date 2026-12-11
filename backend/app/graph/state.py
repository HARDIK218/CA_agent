from typing import Any, Optional, TypedDict


class DocumentState(TypedDict, total=False):
    """Shared state passed across the 8-node LangGraph document processing pipeline."""

    request_id: str
    client_id: str
    client_profile: dict[str, Any]
    filing_period: str
    doc_type: str
    expected_doc_type: Optional[str]

    raw_file_uri: str
    unlocked_file_uri: Optional[str]
    file_bytes: Optional[bytes]
    file_sha256: Optional[str]
    is_pdf_unlocked: bool
    page_texts: list[str]

    child_requests: list[dict[str, Any]]
    raw_extracted_json: dict[str, Any]
    raw_text: str
    canonical_data: dict[str, Any]
    validation_result: dict[str, Any]
    errors: list[dict[str, Any]]
    extracted_transactions: list[dict[str, Any]]
    has_unresolved_new_vendor: bool

    status: str
    halt: bool
    halt_reason: Optional[str]
    client_reply_message: Optional[str]
    audit_events: list[dict[str, Any]]
