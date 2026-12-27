"""Mandatory automated evaluation endpoints (enabled when ENABLE_EVAL_HOOKS=true).

Implements:
- POST /api/eval/conversations
- POST /api/eval/conversations/{conversation_id}/messages

Key guarantees:
- Tenant isolation per evaluator TMS API key + Fernet-encrypted key storage (TMSKeyVault)
- Deterministic STOP override even before AI processing lease, plus re-checks before write/save
- BrandConfig allowed_actions enforcement (safety rules cannot be disabled)
- Fail-closed pincode serviceability check via TMS
- Durable TmsOperation committed BEFORE external TMS call (no DB lock during network I/O)
- Lost-response reconciliation via GET /v1/shipments/{awb}
- Truthful customer replies generated ONLY AFTER TMS write-back result is known
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.conversation_agent import (
    AgentState,
    ConversationAgent,
    build_opening_message,
    format_tms_result_message,
)
from backend.database import get_db
from backend.gemini_gateway import GeminiGateway
from backend.key_vault import TMSKeyVault
from backend.leases import claim_ai_processing, release_ai_processing
from backend.models import (
    BrandConfig,
    Conversation,
    Message,
    NdrEvent,
    Shipment,
    ShipmentEvent,
    Tenant,
    TmsOperation,
)
from backend.pii_redactor import OptOutSignal, detect_language_hint, detect_opt_out_signal
from backend.tms_client import (
    TMSClient,
    TMSOutcomeUnknown,
    TMSRateLimited,
    TMSRejected,
    TMSUnavailable,
)

router = APIRouter(prefix="/api/eval", tags=["evaluator"])


class StartEvalRequest(BaseModel):
    awb: str = Field(..., min_length=1, max_length=100)
    tms_api_key: str = Field(..., min_length=1)


class EvalMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


def _eval_tenant_id(api_key: str) -> str:
    return "eval-" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _make_idempotency_key(tenant_id: str, awb: str, action: str, payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{tenant_id}:{awb}:{action}:{canonical}".encode("utf-8")).hexdigest()
    return f"dlv-{action}-{digest[:32]}"


def _extract_known_pii(shipment: Shipment) -> list[str]:
    pii: list[str] = []
    cust = shipment.customer or {}
    addr = shipment.address or {}
    candidates = (
        shipment.awb,
        cust.get("name"),
        cust.get("phone"),
        addr.get("line1"),
        addr.get("landmark"),
        addr.get("pincode"),
    )
    for val in candidates:
        if isinstance(val, (str, int)) and not isinstance(val, bool):
            cleaned = str(val).strip()
            if cleaned:
                pii.append(cleaned)
    return pii


def _execute_tms_write(
    db: Session,
    tms: TMSClient,
    conv: Conversation,
    action: str,
    payload: dict,
) -> tuple[str, dict | None]:
    """Commit TmsOperation first, release DB transaction, call TMS, reconcile on unknown."""
    payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    logical_key = f"{conv.id}:{action}:{payload_hash}"
    idem_key = _make_idempotency_key(conv.tenant_id, conv.awb, action, payload)

    op = db.scalar(
        select(TmsOperation).where(
            TmsOperation.tenant_id == conv.tenant_id,
            TmsOperation.logical_action_key == logical_key,
        )
    )
    if op is None:
        op = TmsOperation(
            tenant_id=conv.tenant_id,
            shipment_id=conv.shipment_id,
            conversation_id=conv.id,
            awb=conv.awb,
            action_type=action,
            logical_action_key=logical_key,
            idempotency_key=idem_key,
            payload=payload,
            status="PENDING",
            attempts=0,
        )
        db.add(op)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return "UNKNOWN", None
    elif op.status == "CONFIRMED":
        return "CONFIRMED", op.response_summary

    op_id = op.id
    persisted_key = op.idempotency_key

    # External TMS call runs AFTER DB commit (no DB lock held across network I/O)
    try:
        if action == "reattempt":
            res = tms.schedule_reattempt(
                conv.awb,
                payload["date"],
                payload["slot"],
                payload.get("note", ""),
                persisted_key,
            )
        elif action == "address_update":
            res = tms.update_address(
                conv.awb,
                payload["line1"],
                payload["landmark"],
                payload["city"],
                payload["pincode"],
                persisted_key,
            )
        elif action == "prepaid":
            res = tms.convert_to_prepaid(conv.awb, persisted_key)
        elif action == "rto":
            res = tms.mark_rto(conv.awb, payload.get("reason", "customer_refused"), persisted_key)
        elif action == "opt_out":
            res = tms.opt_out(conv.awb, persisted_key)
        else:
            raise ValueError(f"Unsupported TMS action: {action}")

        op_row = db.get(TmsOperation, op_id)
        op_row.status = "CONFIRMED"
        op_row.attempts += 1
        op_row.response_summary = res if isinstance(res, dict) else {"ok": True}
        db.add(
            ShipmentEvent(
                tenant_id=conv.tenant_id,
                shipment_id=conv.shipment_id,
                awb=conv.awb,
                conversation_id=conv.id,
                event_type=f"tms_{action}_confirmed",
                summary=f"TMS {action} confirmed (idempotency_key={persisted_key})",
                meta={"action": action, "idempotency_key": persisted_key},
            )
        )
        db.commit()
        return "CONFIRMED", op_row.response_summary

    except TMSOutcomeUnknown:
        # Reconcile by reading current shipment state from TMS
        reconciled_status = "UNKNOWN"
        reconciled_body = None
        try:
            snap = tms.get_shipment(conv.awb)
            reconciled_body = snap if isinstance(snap, dict) else None
            if isinstance(snap, dict):
                snap_text = json.dumps(snap).lower()
                line1_val = str(payload.get("line1", "")).strip().lower()
                pin_val = str(payload.get("pincode", "")).strip()
                if (
                    (action == "reattempt" and str(payload.get("date", "")).lower() in snap_text)
                    or (
                        action == "address_update"
                        and bool(line1_val)
                        and line1_val in snap_text
                        and bool(pin_val)
                        and pin_val in snap_text
                    )
                    or (action == "prepaid" and "prepaid" in snap_text)
                    or (action == "rto" and "rto" in snap_text)
                    or (action == "opt_out" and "opt" in snap_text)
                ):
                    reconciled_status = "CONFIRMED"
        except Exception:
            pass

        op_row = db.get(TmsOperation, op_id)
        op_row.status = reconciled_status
        op_row.attempts += 1
        op_row.last_error = (
            "TMSOutcomeUnknown (reconciled)" if reconciled_status == "CONFIRMED" else "TMSOutcomeUnknown"
        )
        op_row.response_summary = reconciled_body
        db.add(
            ShipmentEvent(
                tenant_id=conv.tenant_id,
                shipment_id=conv.shipment_id,
                awb=conv.awb,
                conversation_id=conv.id,
                event_type=f"tms_{action}_{reconciled_status.lower()}",
                summary=f"TMS {action} reconciled -> {reconciled_status}",
                meta={"action": action, "idempotency_key": persisted_key},
            )
        )
        db.commit()
        return reconciled_status, reconciled_body

    except (TMSRejected, TMSRateLimited, TMSUnavailable) as exc:
        op_row = db.get(TmsOperation, op_id)
        op_row.status = "REJECTED" if isinstance(exc, TMSRejected) else "FAILED"
        op_row.attempts += 1
        op_row.last_error = type(exc).__name__
        db.add(
            ShipmentEvent(
                tenant_id=conv.tenant_id,
                shipment_id=conv.shipment_id,
                awb=conv.awb,
                conversation_id=conv.id,
                event_type=f"tms_{action}_{op_row.status.lower()}",
                summary=f"TMS {action} {op_row.status.lower()} ({type(exc).__name__})",
                meta={"action": action, "idempotency_key": persisted_key},
            )
        )
        db.commit()
        return op_row.status, None


@router.post("/conversations")
def start_eval_conversation(req: StartEvalRequest, db: Session = Depends(get_db)):
    tenant_id = _eval_tenant_id(req.tms_api_key)
    vault = TMSKeyVault()

    # Fetch NDR / shipment live from TMS using the evaluator's key
    with TMSClient(api_key=req.tms_api_key) as tms:
        ndr_record = None
        try:
            feed = tms.get_ndr_by_awb(req.awb)
            items = feed.get("data") or []
            if items:
                ndr_record = items[0]
        except Exception:
            pass

        if ndr_record is None:
            try:
                ndr_record = tms.get_shipment(req.awb)
            except TMSRejected as exc:
                raise HTTPException(
                    status_code=exc.status_code or 404,
                    detail="Shipment not found in TMS",
                ) from None
            except Exception:
                raise HTTPException(
                    status_code=502,
                    detail="Unable to fetch shipment from TMS",
                ) from None

    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        db.add(Tenant(tenant_id=tenant_id, name="Evaluator Tenant"))
        db.flush()

    shipment = db.scalar(
        select(Shipment).where(Shipment.tenant_id == tenant_id, Shipment.awb == req.awb)
    )
    cod_amt = ndr_record.get("cod_amount")
    if shipment is None:
        shipment = Shipment(
            tenant_id=tenant_id,
            awb=req.awb,
            brand=ndr_record.get("brand"),
            payment_mode=ndr_record.get("payment_mode"),
            cod_amount=Decimal(str(cod_amt)) if cod_amt is not None else None,
            customer=ndr_record.get("customer") or {},
            address=ndr_record.get("address") or {},
            items=ndr_record.get("items") or [],
        )
        db.add(shipment)
        db.flush()

    ndr_id = str(ndr_record.get("ndr_id") or f"NDR-{req.awb}")
    reason_code = str(ndr_record.get("reason_code") or "CUSTOMER_NOT_REACHABLE")
    ndr_event = db.scalar(
        select(NdrEvent).where(NdrEvent.tenant_id == tenant_id, NdrEvent.ndr_id == ndr_id)
    )
    if ndr_event is None:
        ndr_event = NdrEvent(
            tenant_id=tenant_id,
            shipment_id=shipment.id,
            ndr_id=ndr_id,
            awb=req.awb,
            reason_code=reason_code,
            courier_remark=ndr_record.get("courier_remark"),
            attempt_no=ndr_record.get("attempt_no"),
            attempted_at=ndr_record.get("attempted_at"),
            raw_data=ndr_record,
        )
        db.add(ndr_event)
        db.flush()

    conv_id = f"eval-{uuid.uuid4().hex[:16]}"
    encrypted_key = vault.encrypt(req.tms_api_key, tenant_id=tenant_id, conversation_id=conv_id)
    preferred_lang = (shipment.customer or {}).get("preferred_language")
    opening_text, lang = build_opening_message(
        reason_code, shipment.brand or "Dellivery", req.awb, preferred_lang
    )

    conv = Conversation(
        id=conv_id,
        tenant_id=tenant_id,
        shipment_id=shipment.id,
        ndr_event_id=ndr_event.id,
        awb=req.awb,
        source="eval_hook",
        status="ACTIVE",
        language=lang,
        pending_action=AgentState(phase="active", language=lang).to_dict(),
        encrypted_tms_key=encrypted_key,
        first_contacted_at=datetime.now(timezone.utc),
    )
    db.add(conv)
    db.flush()

    db.add(
        Message(
            conversation_id=conv_id,
            sender="agent",
            text=opening_text,
            redacted_text=opening_text,
        )
    )
    db.add(
        ShipmentEvent(
            tenant_id=tenant_id,
            shipment_id=shipment.id,
            awb=req.awb,
            conversation_id=conv_id,
            event_type="conversation_started",
            summary=f"Opening NDR message sent ({reason_code}, lang={lang})",
        )
    )
    db.commit()

    return {"conversation_id": conv_id, "messages": [{"text": opening_text}]}


@router.post("/conversations/{conversation_id}/messages")
def send_eval_message(conversation_id: str, req: EvalMessageRequest, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if conv is None or conv.source != "eval_hook":
        raise HTTPException(status_code=404, detail="Conversation not found")

    if conv.status == "OPTED_OUT":
        # Confirmed opt-out once earlier -> send nothing more
        return {"messages": []}

    # Deterministic STOP bypasses AI-processing leases and overrides HUMAN_REQUESTED / HUMAN_CONTROLLED
    if detect_opt_out_signal(req.text) == OptOutSignal.CLEAR:
        lang = detect_language_hint(req.text, default=conv.language)
        state = AgentState.from_dict(conv.pending_action, default_lang=lang)
        state.clear_pending()
        state.phase = "active"
        state.language = lang

        # Immediately suppress locally first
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

        vault = TMSKeyVault()
        tms_api_key = vault.decrypt(
            conv.encrypted_tms_key, tenant_id=conv.tenant_id, conversation_id=conv.id
        )
        with TMSClient(api_key=tms_api_key) as tms:
            tms_status, _ = _execute_tms_write(db, tms, conv, "opt_out", {})

        reply_text, _ = format_tms_result_message("opt_out", tms_status, lang)
        db.add(
            Message(
                conversation_id=conv.id,
                sender="agent",
                text=reply_text,
                redacted_text=reply_text,
                decision_trace={"layer": "FAST_PATH_STOP", "tms_status": tms_status},
            )
        )
        db.commit()
        return {"messages": [{"text": reply_text}]}

    if conv.status in {"CLOSED_ABUSIVE", "CLOSED_RTO", "RESOLVED"}:
        return {"messages": []}

    lease = claim_ai_processing(db, conv.tenant_id, conv.id, lease_seconds=60)
    if lease is None:
        raise HTTPException(status_code=409, detail="Conversation is not accepting automated turns")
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

        vault = TMSKeyVault()
        tms_api_key = vault.decrypt(
            conv.encrypted_tms_key, tenant_id=conv.tenant_id, conversation_id=conv.id
        )
        state = AgentState.from_dict(conv.pending_action, default_lang=conv.language)

        with TMSClient(api_key=tms_api_key) as tms:
            def _check_pin(pin: str) -> tuple[bool, str | None]:
                # Fail-closed: raise on network/5xx so ConversationAgent never silently accepts
                try:
                    data = tms.check_pincode(pin)
                except TMSRejected:
                    return False, None
                serviceable = bool(data.get("serviceable", False))
                return serviceable, data.get("city")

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

            # Execute TMS write-back synchronously & format truthful reply ONLY AFTER TMS result
            if result.tms_action and result.tms_payload is not None:
                db.refresh(conv)
                if conv.status == "OPTED_OUT":
                    return {"messages": []}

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

        conv = db.get(Conversation, conversation_id)
        db.refresh(conv)
        if conv.status == "OPTED_OUT":
            return {"messages": []}

        conv.status = final_status
        conv.language = result.state.language
        conv.pending_action = result.state.to_dict()
        if result.outcome and final_status in {"RESOLVED", "CLOSED_RTO", "OPTED_OUT", "CLOSED_ABUSIVE"}:
            conv.outcome = result.outcome
        if final_status in {"RESOLVED", "CLOSED_RTO", "OPTED_OUT", "CLOSED_ABUSIVE"}:
            conv.resolved_at = datetime.now(timezone.utc)
        if result.cost_inr is not None:
            conv.total_cost_inr = (conv.total_cost_inr or Decimal("0.0000")) + result.cost_inr

        db.add(
            Message(
                conversation_id=conv.id,
                sender="agent",
                text=final_reply,
                redacted_text=final_reply,
                decision_trace=trace,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                cost_inr=result.cost_inr,
            )
        )
        db.commit()
        return {"messages": [{"text": final_reply}]}

    except Exception:
        db.rollback()
        raise
    finally:
        try:
            release_ai_processing(db, lease)
            db.commit()
        except Exception:
            db.rollback()
