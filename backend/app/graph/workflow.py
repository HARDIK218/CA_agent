from __future__ import annotations

from typing import Any, Callable, Optional
import uuid

from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.ocr_base import OCRProvider
from backend.app.adapters.storage import StorageBackend
from backend.app.db.models import AuditLog, DocumentRequest
from backend.app.db.schemas import RequestStatus
from backend.app.graph.node_extract import extract_node
from backend.app.graph.node_map_ledgers import map_ledgers_node
from backend.app.graph.node_normalize import ColumnLearner, normalize_node
from backend.app.graph.node_preflight import preflight_node
from backend.app.graph.node_route import route_node
from backend.app.graph.node_split_classify import split_classify_node
from backend.app.graph.node_unlock_pdf import unlock_pdf_node
from backend.app.graph.node_validate_math import validate_math_node
from backend.app.graph.state import DocumentState


def build_document_workflow(
    *,
    db_session: Optional[AsyncSession] = None,
    storage: Optional[StorageBackend] = None,
    ocr_provider: Optional[OCRProvider] = None,
    llm_learner: Optional[ColumnLearner] = None,
    send_client_message: Optional[Callable[[str, str], Any]] = None,
    fernet_key: Optional[str] = None,
):
    """Compile the complete 8-node LangGraph StateGraph for document processing."""

    async def _unlock_pdf(state: DocumentState) -> DocumentState:
        return await unlock_pdf_node(
            state,
            db_session=db_session,
            storage=storage,
            send_client_message=send_client_message,
            fernet_key=fernet_key,
        )

    async def _preflight(state: DocumentState) -> DocumentState:
        return await preflight_node(
            state,
            db_session=db_session,
            storage=storage,
            send_client_message=send_client_message,
        )

    async def _split_classify(state: DocumentState) -> DocumentState:
        return await split_classify_node(
            state,
            db_session=db_session,
            storage=storage,
        )

    async def _extract(state: DocumentState) -> DocumentState:
        return await extract_node(state, ocr_provider=ocr_provider)

    async def _normalize(state: DocumentState) -> DocumentState:
        return await normalize_node(
            state, db_session=db_session, llm_learner=llm_learner
        )

    async def _validate_math(state: DocumentState) -> DocumentState:
        return await validate_math_node(state, db_session=db_session)

    async def _map_ledgers(state: DocumentState) -> DocumentState:
        return await map_ledgers_node(state, db_session=db_session)

    async def _route(state: DocumentState) -> DocumentState:
        return await route_node(state, db_session=db_session)

    # Subgraph (Nodes 4 -> 8) reused for split multi-bill child PDFs
    child_builder = StateGraph(DocumentState)
    child_builder.add_node("extract", _extract)
    child_builder.add_node("normalize", _normalize)
    child_builder.add_node("validate_math", _validate_math)
    child_builder.add_node("map_ledgers", _map_ledgers)
    child_builder.add_node("route", _route)
    child_builder.add_edge(START, "extract")
    child_builder.add_edge("extract", "normalize")
    child_builder.add_edge("normalize", "validate_math")
    child_builder.add_edge("validate_math", "map_ledgers")
    child_builder.add_edge("map_ledgers", "route")
    child_builder.add_edge("route", END)
    child_graph = child_builder.compile()

    async def _process_children(state: DocumentState) -> DocumentState:
        new_state: DocumentState = dict(state)
        children = list(new_state.get("child_requests") or [])
        processed_children: list[dict[str, Any]] = []
        any_review = False
        all_errors: list[dict[str, Any]] = list(new_state.get("errors", []))

        for child in children:
            child_res = await child_graph.ainvoke(child)
            processed_children.append(
                {
                    "request_id": child_res.get("request_id"),
                    "doc_type": child_res.get("doc_type"),
                    "status": child_res.get("status"),
                    "errors": child_res.get("errors", []),
                    "has_unresolved_new_vendor": child_res.get("has_unresolved_new_vendor", False),
                    "raw_file_uri": child_res.get("raw_file_uri"),
                }
            )
            if child_res.get("status") != RequestStatus.VERIFIED.value:
                any_review = True
            all_errors.extend(child_res.get("errors", []))

        parent_status = (
            RequestStatus.NEEDS_REVIEW.value
            if (any_review or len(all_errors) > 0)
            else RequestStatus.VERIFIED.value
        )
        if db_session is not None and new_state.get("request_id"):
            parent_uuid = uuid.UUID(str(new_state["request_id"]))
            parent_req = await db_session.get(DocumentRequest, parent_uuid)
            if parent_req is not None:
                parent_req.status = parent_status
                parent_req.error_codes = all_errors
            db_session.add(
                AuditLog(
                    request_id=parent_uuid,
                    action=f"PARENT_ROUTED_{parent_status}",
                    actor="workflow_children",
                    details={"child_count": len(processed_children), "status": parent_status},
                )
            )
            await db_session.flush()

        new_state["child_requests"] = processed_children
        new_state["status"] = parent_status
        new_state["errors"] = all_errors
        return new_state

    def _after_unlock(state: DocumentState) -> str:
        return "halt" if state.get("halt") else "continue"

    def _after_preflight(state: DocumentState) -> str:
        return "halt" if state.get("halt") else "continue"

    def _after_split_classify(state: DocumentState) -> str:
        if state.get("halt"):
            return "route_unknown"
        if state.get("child_requests"):
            return "process_children"
        return "extract"

    builder = StateGraph(DocumentState)
    builder.add_node("unlock_pdf", _unlock_pdf)
    builder.add_node("preflight", _preflight)
    builder.add_node("split_classify", _split_classify)
    builder.add_node("extract", _extract)
    builder.add_node("normalize", _normalize)
    builder.add_node("validate_math", _validate_math)
    builder.add_node("map_ledgers", _map_ledgers)
    builder.add_node("route", _route)
    builder.add_node("process_children", _process_children)

    builder.add_edge(START, "unlock_pdf")
    builder.add_conditional_edges(
        "unlock_pdf",
        _after_unlock,
        {"halt": END, "continue": "preflight"},
    )
    builder.add_conditional_edges(
        "preflight",
        _after_preflight,
        {"halt": END, "continue": "split_classify"},
    )
    builder.add_conditional_edges(
        "split_classify",
        _after_split_classify,
        {
            "route_unknown": "route",
            "process_children": "process_children",
            "extract": "extract",
        },
    )
    builder.add_edge("extract", "normalize")
    builder.add_edge("normalize", "validate_math")
    builder.add_edge("validate_math", "map_ledgers")
    builder.add_edge("map_ledgers", "route")
    builder.add_edge("route", END)
    builder.add_edge("process_children", END)

    return builder.compile()
