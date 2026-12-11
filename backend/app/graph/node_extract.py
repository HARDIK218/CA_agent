from __future__ import annotations

from typing import Optional

from backend.app.adapters.ocr_base import OCRProvider, get_ocr_provider
from backend.app.db.schemas import DocType
from backend.app.graph.state import DocumentState


async def extract_node(
    state: DocumentState,
    *,
    ocr_provider: Optional[OCRProvider] = None,
) -> DocumentState:
    """Node 4: Invoke swappable OCR provider to extract raw tables and fields."""
    new_state: DocumentState = dict(state)
    provider = ocr_provider or get_ocr_provider()

    file_bytes = new_state.get("file_bytes") or b""
    doc_type = new_state.get("doc_type", DocType.UNKNOWN.value)
    raw_uri = new_state.get("unlocked_file_uri") or new_state.get("raw_file_uri") or "document.pdf"
    filename = raw_uri.rsplit("/", 1)[-1] or "document.pdf"

    ocr_result = await provider.extract(
        file_bytes,
        doc_type=doc_type,
        filename=filename,
    )

    audit_events = list(new_state.get("audit_events", []))
    audit_events.append(
        {
            "action": "OCR_EXTRACTED",
            "actor": "node_extract",
            "details": {
                "provider": ocr_result.provider_name,
                "doc_type": doc_type,
            },
        }
    )

    new_state["raw_extracted_json"] = ocr_result.raw_json
    if ocr_result.raw_text:
        existing_text = new_state.get("raw_text", "")
        new_state["raw_text"] = (
            f"{existing_text}\n{ocr_result.raw_text}".strip()
            if existing_text and ocr_result.raw_text not in existing_text
            else (ocr_result.raw_text or existing_text)
        )
    if ocr_result.page_texts:
        new_state["page_texts"] = ocr_result.page_texts
    new_state["audit_events"] = audit_events
    return new_state
