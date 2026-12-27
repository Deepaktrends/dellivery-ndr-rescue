"""Customer WhatsApp-style chat routes (/api/chat/{token}).

Powers the /chat/:token frontend with 2-second polling and full AI/TMS
integration, while respecting STOP opt-out and Human Takeover pause states.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import os

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.conversation_agent import (
    AgentState,
    ConversationAgent,
    format_tms_result_message,
)
from backend.database import get_db
from backend.eval_routes import _execute_tms_write, _extract_known_pii
from backend.gemini_gateway import GeminiGateway
from backend.leases import claim_ai_processing, release_ai_processing
from backend.models import (
    BrandConfig,
    ChatToken,
    Conversation,
    Message,
    NdrEvent,
    Shipment,
)
from backend.pii_redactor import (
    OptOutSignal,
    detect_language_hint,
    detect_opt_out_signal,
    redact_for_llm,
)
from backend.tms_client import TMSClient, TMSRejected

router = APIRouter(prefix="/api/chat", tags=["customer-chat"])


class CustomerChatMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _resolve_chat_conversation(db: Session, raw_token: str) -> Conversation:
    token_row = db.scalar(
        select(ChatToken).where(ChatToken.token_hash == _hash_token(raw_token))
    )
    if token_row is None or token_row.revoked_at is not None:
        raise HTTPException(status_code=404, detail="Invalid or revoked chat link")

    now = datetime.now(timezone.utc)
    expires = token_row.expires_at
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires and expires < now:
        raise HTTPException(status_code=410, detail="Chat link has expired")

    conv = db.get(Conversation, token_row.conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


def _serialize_chat_message(m: Message) -> dict:
    return {
        "id": m.id,
        "sender": m.sender,
        "text": m.text,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


@router.get("/{token}")
def get_customer_chat(token: str, db: Session = Depends(get_db)):
    conv = _resolve_chat_conversation(db, token)
    shipment = db.get(Shipment, conv.shipment_id)
    ndr = db.get(NdrEvent, conv.ndr_event_id) if conv.ndr_event_id else None
    msgs = db.scalars(
        select(Message).where(Message.conversation_id == conv.id).order_by(Message.id)
    ).all()

    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "brand": shipment.brand if shipment else "Dellivery",
        "city": (shipment.address or {}).get("city") if shipment else None,
        "reason_code": ndr.reason_code if ndr else None,
        "status": conv.status,
        "outcome": conv.outcome,
        "language": conv.language,
        "messages": [_serialize_chat_message(m) for m in msgs],
    }


@router.post("/{token}/messages")
def send_customer_chat_message(
    token: str,
    req: CustomerChatMessageRequest,
    db: Session = Depends(get_db),
):
    conv = _resolve_chat_conversation(db, token)

    if conv.status == "OPTED_OUT":
        return {"status": conv.status, "messages": []}

    tms_api_key = os.getenv("TMS_API_KEY", "").strip()

    # 1. Deterministic STOP overrides EVERYTHING (even HUMAN_CONTROLLED / HUMAN_REQUESTED)
    if detect_opt_out_signal(req.text) == OptOutSignal.CLEAR:
        lang = detect_language_hint(req.text, default=conv.language)
        state = AgentState.from_dict(conv.pending_action, default_lang=lang)
        state.clear_pending()
        state.phase = "active"
        state.language = lang

        conv.status = "OPTED_OUT"
        conv.outcome = "opt_out"
        conv.language = lang
        conv.pending_action = state.to_dict()
        conv.resolved_at = datetime.now(timezone.utc)
        db.add(
            Message(
                conversation_id=conv.id,
                sender="customer",
                text=req.text,
                redacted_text="[OPT_OUT_STOP]",
            )
        )
        db.commit()

        tms_status = "CONFIRMED"
        if tms_api_key:
            with TMSClient(api_key=tms_api_key) as tms:
                tms_status, _ = _execute_tms_write(db, tms, conv, "opt_out", {})

        reply_text, _ = format_tms_result_message("opt_out", tms_status, lang)
        reply_msg = Message(
            conversation_id=conv.id,
            sender="agent",
            text=reply_text,
            redacted_text=reply_text,
            decision_trace={"layer": "FAST_PATH_STOP", "tms_status": tms_status},
        )
        db.add(reply_msg)
        db.commit()
        return {"status": conv.status, "messages": [_serialize_chat_message(reply_msg)]}

    # 2. If Human Takeover or Human Requested is active, record customer message (PII-redacted) & stay silent
    if conv.status in {"HUMAN_CONTROLLED", "HUMAN_REQUESTED"}:
        shipment = db.get(Shipment, conv.shipment_id)
        red = redact_for_llm(
            req.text,
            known_pii=_extract_known_pii(shipment) if shipment else None,
        )
        db.add(
            Message(
                conversation_id=conv.id,
                sender="customer",
                text=req.text,
                redacted_text=red.text,
            )
        )
        db.commit()
        return {"status": conv.status, "messages": []}

    if conv.status in {"CLOSED_ABUSIVE", "CLOSED_RTO", "RESOLVED"}:
        return {"status": conv.status, "messages": []}

    lease = claim_ai_processing(db, conv.tenant_id, conv.id, lease_seconds=60)
    if lease is None:
        raise HTTPException(status_code=409, detail="Another message is currently being processed")
    db.commit()

    try:
        shipment = db.get(Shipment, conv.shipment_id)
        ndr = db.get(NdrEvent, conv.ndr_event_id) if conv.ndr_event_id else None
        reason_code = ndr.reason_code if ndr else "CUSTOMER_NOT_REACHABLE"
        trusted_city = str((shipment.address or {}).get("city") or "")

        brand_cfg = (
            db.get(BrandConfig, (conv.tenant_id, shipment.brand))
            if shipment and shipment.brand
            else None
        )
        allowed_actions = brand_cfg.allowed_actions if brand_cfg else None
        state = AgentState.from_dict(conv.pending_action, default_lang=conv.language)

        with TMSClient(api_key=tms_api_key) as tms:
            def _check_pin(pin: str) -> tuple[bool, str | None]:
                try:
                    data = tms.check_pincode(pin)
                except TMSRejected:
                    return False, None
                return bool(data.get("serviceable", False)), data.get("city")

            gateway = GeminiGateway()
            try:
                agent = ConversationAgent(gateway, pincode_checker=_check_pin)
                result = agent.process_turn(
                    req.text,
                    reason_code=reason_code,
                    trusted_city=trusted_city,
                    state=state,
                    known_pii=_extract_known_pii(shipment),
                    allowed_actions=allowed_actions,
                )
            finally:
                gateway.close()

            db.add(
                Message(
                    conversation_id=conv.id,
                    sender="customer",
                    text=req.text,
                    redacted_text=result.redacted_text,
                )
            )
            db.commit()

            final_reply = result.reply_text
            final_status = result.new_status
            trace = dict(result.decision_trace)

            if result.tms_action and result.tms_payload is not None:
                db.refresh(conv)
                if conv.status in {"OPTED_OUT", "HUMAN_CONTROLLED"}:
                    return {"status": conv.status, "messages": []}

                tms_status, _ = _execute_tms_write(
                    db, tms, conv, result.tms_action, result.tms_payload
                )
                trace["tms_status"] = tms_status
                if result.requires_tms_confirmation:
                    final_reply, final_status = format_tms_result_message(
                        result.tms_action,
                        tms_status,
                        result.state.language,
                        result.tms_payload,
                    )

        conv = db.get(Conversation, conv.id)
        db.refresh(conv)
        if conv.status in {"OPTED_OUT", "HUMAN_CONTROLLED"}:
            return {"status": conv.status, "messages": []}

        conv.status = final_status
        conv.language = result.state.language
        conv.pending_action = result.state.to_dict()
        if result.outcome and final_status in {"RESOLVED", "CLOSED_RTO", "OPTED_OUT", "CLOSED_ABUSIVE"}:
            conv.outcome = result.outcome
        if final_status in {"RESOLVED", "CLOSED_RTO", "OPTED_OUT", "CLOSED_ABUSIVE"}:
            conv.resolved_at = datetime.now(timezone.utc)
        if result.cost_inr is not None:
            conv.total_cost_inr = (conv.total_cost_inr or Decimal("0.0000")) + result.cost_inr

        reply_msg = Message(
            conversation_id=conv.id,
            sender="agent",
            text=final_reply,
            redacted_text=final_reply,
            decision_trace=trace,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_inr=result.cost_inr,
        )
        db.add(reply_msg)
        db.commit()
        return {"status": conv.status, "messages": [_serialize_chat_message(reply_msg)]}

    except Exception:
        db.rollback()
        raise
    finally:
        try:
            release_ai_processing(db, lease)
            db.commit()
        except Exception:
            db.rollback()