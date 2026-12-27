"""Ops Console API routes for Dellivery NDR Rescue (/ops).

Covers:
- GET  /api/ops/ndrs                          -> Paginated NDR list with filters (status, reason_code, brand, city, search)
- GET  /api/ops/shipments/{awb}               -> Shipment details, conversation, messages, TMS ops, and chronological timeline
- POST /api/ops/shipments/{awb}/start         -> Start (or open existing) ops_demo conversation & issue a ChatToken (/chat/:token)
- POST /api/ops/conversations/{id}/takeover   -> Pause AI automation (HUMAN_CONTROLLED)
- POST /api/ops/conversations/{id}/reply      -> Send human operator reply (blocked if customer opted out via STOP; PII-redacted log)
- POST /api/ops/conversations/{id}/resume     -> Hand conversation back to AI (ACTIVE)
- POST /api/ops/conversations/{id}/remind     -> Send at most 1 follow-up reminder for silent conversations
- GET  /api/ops/metrics                       -> Contacted, resolved, rescued %, avg time to resolve, INR cost/rescue, outcome breakdown
- GET  /api/ops/brands                        -> List BrandConfig overrides
- PUT  /api/ops/brands/{brand}                -> Update BrandConfig (tone, allowed_actions, languages)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import os
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from backend.conversation_agent import (
    AgentState,
    build_opening_message,
    build_reminder_message,
)
from backend.database import get_db
from backend.eval_routes import _extract_known_pii
from backend.models import (
    BrandConfig,
    ChatToken,
    Conversation,
    Message,
    NdrEvent,
    Reminder,
    Shipment,
    ShipmentEvent,
    Tenant,
    TmsOperation,
)
from backend.pii_redactor import redact_for_llm

router = APIRouter(prefix="/api/ops", tags=["ops"])

RESCUED_OUTCOMES = {"reattempt", "address_update", "prepaid"}


def _default_ops_tenant_id(db: Session) -> str:
    """Resolve the active non-evaluator ops tenant (never falls back to eval-* tenants)."""
    configured = os.getenv("OPS_TENANT_ID", "").strip()
    if configured:
        return configured
    tenant_id = db.scalar(
        select(Shipment.tenant_id)
        .where(~Shipment.tenant_id.like("eval-%"))
        .limit(1)
    )
    if tenant_id:
        return tenant_id
    non_eval_tenant = db.scalar(
        select(Tenant.tenant_id)
        .where(~Tenant.tenant_id.like("eval-%"))
        .limit(1)
    )
    return non_eval_tenant or "default"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _issue_chat_token(db: Session, conversation_id: str, ttl_hours: int = 24) -> str:
    raw_token = secrets.token_urlsafe(24)
    db.add(
        ChatToken(
            conversation_id=conversation_id,
            token_hash=_hash_token(raw_token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=ttl_hours),
        )
    )
    return raw_token


def _serialize_message(m: Message) -> dict:
    return {
        "id": m.id,
        "sender": m.sender,
        "text": m.text,
        "redacted_text": m.redacted_text,
        "decision_trace": m.decision_trace,
        "prompt_tokens": m.prompt_tokens,
        "completion_tokens": m.completion_tokens,
        "cost_inr": float(m.cost_inr) if m.cost_inr is not None else None,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _serialize_event(ev: ShipmentEvent) -> dict:
    return {
        "id": ev.id,
        "event_type": ev.event_type,
        "summary": ev.summary,
        "meta": ev.meta,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
    }


def _serialize_tms_op(op: TmsOperation) -> dict:
    return {
        "id": op.id,
        "action_type": op.action_type,
        "status": op.status,
        "idempotency_key": op.idempotency_key,
        "payload": op.payload,
        "attempts": op.attempts,
        "last_error": op.last_error,
        "created_at": op.created_at.isoformat() if op.created_at else None,
    }


class OpsReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


class BrandConfigUpdate(BaseModel):
    tone: str = Field(default="friendly", min_length=1, max_length=50)
    allowed_actions: list[str] = Field(
        default_factory=lambda: ["reattempt", "address_update", "prepaid", "rto"]
    )
    languages: list[str] = Field(default_factory=lambda: ["en", "hinglish", "hi", "ta"])


@router.get("/ndrs")
def list_ndrs(
    status: str | None = Query(default=None),
    reason_code: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    city: str | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    tenant_id = _default_ops_tenant_id(db)

    stmt = (
        select(NdrEvent, Shipment)
        .join(Shipment, NdrEvent.shipment_id == Shipment.id)
        .where(NdrEvent.tenant_id == tenant_id)
        .order_by(desc(NdrEvent.id))
    )

    if reason_code:
        stmt = stmt.where(NdrEvent.reason_code == reason_code)
    if brand:
        stmt = stmt.where(Shipment.brand == brand)
    if search:
        like_term = f"%{search.strip()}%"
        stmt = stmt.where(
            (NdrEvent.awb.ilike(like_term))
            | (NdrEvent.ndr_id.ilike(like_term))
            | (Shipment.brand.ilike(like_term))
        )

    rows = db.execute(stmt.offset(offset).limit(limit * 3 if (status or city) else limit)).all()

    shipment_ids = [s.id for _, s in rows]
    conv_map: dict[int, Conversation] = {}
    if shipment_ids:
        convs = db.scalars(
            select(Conversation)
            .where(
                Conversation.tenant_id == tenant_id,
                Conversation.shipment_id.in_(shipment_ids),
            )
            .order_by(desc(Conversation.updated_at))
        ).all()
        for c in convs:
            if c.shipment_id not in conv_map:
                conv_map[c.shipment_id] = c

    items = []
    for ndr, ship in rows:
        ship_city = str((ship.address or {}).get("city") or "")
        if city and ship_city.lower() != city.strip().lower():
            continue

        conv = conv_map.get(ship.id)
        conv_status = conv.status if conv else "UNCONTACTED"
        if status and conv_status.upper() != status.strip().upper():
            continue

        cust = ship.customer or {}
        items.append(
            {
                "ndr_id": ndr.ndr_id,
                "awb": ndr.awb,
                "brand": ship.brand,
                "city": ship_city,
                "reason_code": ndr.reason_code,
                "courier_remark": ndr.courier_remark,
                "attempt_no": ndr.attempt_no,
                "attempted_at": ndr.attempted_at,
                "payment_mode": ship.payment_mode,
                "cod_amount": float(ship.cod_amount) if ship.cod_amount is not None else None,
                "customer_name": cust.get("name"),
                "preferred_language": cust.get("preferred_language") or (conv.language if conv else "en"),
                "conversation_id": conv.id if conv else None,
                "status": conv_status,
                "outcome": conv.outcome if conv else None,
                "total_cost_inr": float(conv.total_cost_inr) if (conv and conv.total_cost_inr is not None) else None,
            }
        )
        if len(items) >= limit:
            break

    brands = db.scalars(
        select(Shipment.brand)
        .where(Shipment.tenant_id == tenant_id, Shipment.brand.is_not(None))
        .distinct()
        .order_by(Shipment.brand)
    ).all()
    reasons = db.scalars(
        select(NdrEvent.reason_code)
        .where(NdrEvent.tenant_id == tenant_id)
        .distinct()
        .order_by(NdrEvent.reason_code)
    ).all()

    return {
        "tenant_id": tenant_id,
        "count": len(items),
        "items": items,
        "filters": {
            "brands": list(brands),
            "reason_codes": list(reasons),
            "statuses": [
                "UNCONTACTED",
                "ACTIVE",
                "AWAITING_CONFIRMATION",
                "HUMAN_REQUESTED",
                "HUMAN_CONTROLLED",
                "RESOLVED",
                "CLOSED_RTO",
                "CLOSED_ABUSIVE",
                "OPTED_OUT",
            ],
        },
    }


@router.get("/shipments/{awb}")
def get_shipment_detail(awb: str, db: Session = Depends(get_db)):
    tenant_id = _default_ops_tenant_id(db)
    shipment = db.scalar(
        select(Shipment).where(Shipment.tenant_id == tenant_id, Shipment.awb == awb)
    )
    if shipment is None:
        raise HTTPException(status_code=404, detail="Shipment not found")

    ndr = db.scalar(
        select(NdrEvent)
        .where(NdrEvent.shipment_id == shipment.id)
        .order_by(desc(NdrEvent.id))
    )
    conv = db.scalar(
        select(Conversation)
        .where(Conversation.shipment_id == shipment.id)
        .order_by(desc(Conversation.updated_at))
    )

    messages = []
    reminder_sent = False
    if conv:
        msgs = db.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.id)
        ).all()
        messages = [_serialize_message(m) for m in msgs]
        rem = db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id))
        reminder_sent = bool(rem and rem.status == "SENT")

    events = db.scalars(
        select(ShipmentEvent)
        .where(ShipmentEvent.shipment_id == shipment.id)
        .order_by(ShipmentEvent.id)
    ).all()

    tms_ops = db.scalars(
        select(TmsOperation)
        .where(TmsOperation.shipment_id == shipment.id)
        .order_by(TmsOperation.id)
    ).all()

    return {
        "shipment": {
            "id": shipment.id,
            "tenant_id": shipment.tenant_id,
            "awb": shipment.awb,
            "brand": shipment.brand,
            "payment_mode": shipment.payment_mode,
            "cod_amount": float(shipment.cod_amount) if shipment.cod_amount is not None else None,
            "customer": shipment.customer or {},
            "address": shipment.address or {},
            "items": shipment.items or [],
        },
        "ndr": {
            "ndr_id": ndr.ndr_id,
            "reason_code": ndr.reason_code,
            "courier_remark": ndr.courier_remark,
            "attempt_no": ndr.attempt_no,
            "attempted_at": ndr.attempted_at,
        }
        if ndr
        else None,
        "conversation": {
            "id": conv.id,
            "status": conv.status,
            "language": conv.language,
            "outcome": conv.outcome,
            "source": conv.source,
            "total_cost_inr": float(conv.total_cost_inr) if conv.total_cost_inr is not None else None,
            "first_contacted_at": conv.first_contacted_at.isoformat() if conv.first_contacted_at else None,
            "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
            "reminder_sent": reminder_sent,
        }
        if conv
        else None,
        "messages": messages,
        "timeline": [_serialize_event(e) for e in events],
        "tms_operations": [_serialize_tms_op(op) for op in tms_ops],
    }


@router.post("/shipments/{awb}/start")
def start_or_open_customer_chat(awb: str, db: Session = Depends(get_db)):
    """Start an ops_demo conversation (or reuse existing) and return a /chat/:token link."""
    tenant_id = _default_ops_tenant_id(db)
    shipment = db.scalar(
        select(Shipment).where(Shipment.tenant_id == tenant_id, Shipment.awb == awb)
    )
    if shipment is None:
        raise HTTPException(status_code=404, detail="Shipment not found")

    ndr = db.scalar(
        select(NdrEvent).where(NdrEvent.shipment_id == shipment.id).order_by(desc(NdrEvent.id))
    )
    conv = db.scalar(
        select(Conversation)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.shipment_id == shipment.id,
            Conversation.source == "ops_demo",
        )
        .order_by(desc(Conversation.updated_at))
    )

    if conv is None:
        conv_id = f"ops-{uuid.uuid4().hex[:16]}"
        reason_code = ndr.reason_code if ndr else "CUSTOMER_NOT_REACHABLE"
        preferred_lang = (shipment.customer or {}).get("preferred_language")
        opening_text, lang = build_opening_message(
            reason_code, shipment.brand or "Dellivery", shipment.awb, preferred_lang
        )
        conv = Conversation(
            id=conv_id,
            tenant_id=tenant_id,
            shipment_id=shipment.id,
            ndr_event_id=ndr.id if ndr else None,
            awb=shipment.awb,
            source="ops_demo",
            status="ACTIVE",
            language=lang,
            pending_action=AgentState(phase="active", language=lang).to_dict(),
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
                awb=shipment.awb,
                conversation_id=conv_id,
                event_type="conversation_started",
                summary=f"Ops initiated WhatsApp NDR chat ({reason_code}, lang={lang})",
            )
        )

    raw_token = _issue_chat_token(db, conv.id, ttl_hours=24)
    db.commit()

    return {
        "conversation_id": conv.id,
        "status": conv.status,
        "chat_token": raw_token,
        "chat_path": f"/chat/{raw_token}",
    }


@router.post("/conversations/{conversation_id}/takeover")
def takeover_conversation(conversation_id: str, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status == "OPTED_OUT":
        raise HTTPException(status_code=409, detail="Customer opted out via STOP; messaging is blocked")

    state = AgentState.from_dict(conv.pending_action, default_lang=conv.language)
    state.clear_pending()
    conv.pending_action = state.to_dict()
    conv.status = "HUMAN_CONTROLLED"

    db.add(
        ShipmentEvent(
            tenant_id=conv.tenant_id,
            shipment_id=conv.shipment_id,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="human_takeover",
            summary="Ops manager took over conversation; AI automation paused",
        )
    )
    db.commit()
    return {"conversation_id": conv.id, "status": conv.status}


@router.post("/conversations/{conversation_id}/reply")
def ops_human_reply(conversation_id: str, req: OpsReplyRequest, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status == "OPTED_OUT":
        raise HTTPException(status_code=409, detail="Customer opted out via STOP; cannot send message")

    if conv.status != "HUMAN_CONTROLLED":
        state = AgentState.from_dict(conv.pending_action, default_lang=conv.language)
        state.clear_pending()
        conv.pending_action = state.to_dict()
        conv.status = "HUMAN_CONTROLLED"

    shipment = db.get(Shipment, conv.shipment_id)
    redacted_reply = redact_for_llm(
        req.text.strip(),
        known_pii=_extract_known_pii(shipment) if shipment else None,
    ).text

    msg = Message(
        conversation_id=conv.id,
        sender="human_ops",
        text=req.text.strip(),
        redacted_text=redacted_reply,
        decision_trace={"layer": "HUMAN_OPS_MANUAL"},
    )
    db.add(msg)
    db.add(
        ShipmentEvent(
            tenant_id=conv.tenant_id,
            shipment_id=conv.shipment_id,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="human_ops_reply",
            summary="Ops manager sent a manual reply to customer",
        )
    )
    db.commit()
    return {"conversation_id": conv.id, "status": conv.status, "message": _serialize_message(msg)}


@router.post("/conversations/{conversation_id}/resume")
def resume_ai_automation(conversation_id: str, db: Session = Depends(get_db)):
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status in {"OPTED_OUT", "RESOLVED", "CLOSED_RTO", "CLOSED_ABUSIVE"}:
        raise HTTPException(status_code=409, detail=f"Cannot resume AI for terminal status {conv.status}")

    conv.status = "ACTIVE"
    db.add(
        ShipmentEvent(
            tenant_id=conv.tenant_id,
            shipment_id=conv.shipment_id,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="ai_resumed",
            summary="Ops manager returned conversation to AI automation",
        )
    )
    db.commit()
    return {"conversation_id": conv.id, "status": conv.status}


@router.post("/conversations/{conversation_id}/remind")
def send_single_reminder(conversation_id: str, db: Session = Depends(get_db)):
    """Enforce the strict 1-reminder cap for silent conversations."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status in {"OPTED_OUT", "RESOLVED", "CLOSED_RTO", "CLOSED_ABUSIVE"}:
        raise HTTPException(status_code=409, detail=f"Cannot remind conversation in status {conv.status}")

    existing = db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id))
    if existing and existing.status == "SENT":
        raise HTTPException(status_code=409, detail="Reminder already sent (maximum 1 reminder allowed)")

    now = datetime.now(timezone.utc)
    if existing is None:
        existing = Reminder(
            conversation_id=conv.id,
            scheduled_for=now,
            status="SENT",
            sent_at=now,
        )
        db.add(existing)
    else:
        existing.status = "SENT"
        existing.sent_at = now

    reminder_text = build_reminder_message(conv.language)
    msg = Message(
        conversation_id=conv.id,
        sender="agent",
        text=reminder_text,
        redacted_text=reminder_text,
        decision_trace={"layer": "SINGLE_REMINDER"},
    )
    db.add(msg)
    db.add(
        ShipmentEvent(
            tenant_id=conv.tenant_id,
            shipment_id=conv.shipment_id,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="reminder_sent",
            summary="Sent single follow-up reminder (1/1 cap reached)",
        )
    )
    db.commit()
    return {"conversation_id": conv.id, "reminder_sent": True, "message": _serialize_message(msg)}


@router.get("/metrics")
def get_ops_metrics(db: Session = Depends(get_db)):
    tenant_id = _default_ops_tenant_id(db)

    total_ndrs = (
        db.scalar(
            select(func.count(NdrEvent.id)).where(
                NdrEvent.tenant_id == tenant_id
            )
        ) or 0
    )

    rescheduled = (
        db.scalar(
            select(func.count(func.distinct(TmsOperation.shipment_id))).where(
                TmsOperation.tenant_id == tenant_id,
                TmsOperation.action_type == "reattempt",
                TmsOperation.status == "CONFIRMED",
            )
        ) or 0
    )

    convs = db.scalars(
        select(Conversation).where(Conversation.tenant_id == tenant_id)
    ).all()

    contacted = len(convs)
    resolved = sum(
        1 for c in convs if c.status in {"RESOLVED", "CLOSED_RTO", "OPTED_OUT", "CLOSED_ABUSIVE"}
    )
    rescued = sum(1 for c in convs if c.outcome in RESCUED_OUTCOMES)
    human_queue = sum(1 for c in convs if c.status in {"HUMAN_REQUESTED", "HUMAN_CONTROLLED"})

    resolve_durations_sec = [
        (c.resolved_at - c.first_contacted_at).total_seconds()
        for c in convs
        if c.resolved_at and c.first_contacted_at and c.resolved_at >= c.first_contacted_at
    ]
    avg_time_to_resolve_sec = (
        round(sum(resolve_durations_sec) / len(resolve_durations_sec), 1)
        if resolve_durations_sec
        else None
    )

    measured_costs = [c.total_cost_inr for c in convs if c.total_cost_inr is not None]
    total_cost_inr = sum(measured_costs, Decimal("0.0000")) if measured_costs else None
    cost_per_rescue_inr = (
        float((total_cost_inr / Decimal(rescued)).quantize(Decimal("0.0001")))
        if (total_cost_inr is not None and rescued > 0)
        else None
    )

    outcome_counts: dict[str, int] = {}
    for c in convs:
        key = c.outcome or c.status.lower()
        outcome_counts[key] = outcome_counts.get(key, 0) + 1

    return {
        "tenant_id": tenant_id,
        "total_ndrs": total_ndrs,
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rescheduled": rescheduled,
        "rescued_pct": round((rescued / contacted) * 100.0, 1) if contacted else 0.0,
        "human_queue": human_queue,
        "avg_time_to_resolve_sec": avg_time_to_resolve_sec,
        "total_cost_inr": float(total_cost_inr) if total_cost_inr is not None else None,
        "cost_per_rescue_inr": cost_per_rescue_inr,
        "outcome_breakdown": outcome_counts,
    }


@router.get("/brands")
def list_brand_configs(db: Session = Depends(get_db)):
    tenant_id = _default_ops_tenant_id(db)
    configs = db.scalars(
        select(BrandConfig).where(BrandConfig.tenant_id == tenant_id).order_by(BrandConfig.brand)
    ).all()
    return {
        "tenant_id": tenant_id,
        "brands": [
            {
                "brand": c.brand,
                "tone": c.tone,
                "allowed_actions": c.allowed_actions,
                "languages": c.languages,
            }
            for c in configs
        ],
    }


@router.put("/brands/{brand}")
def upsert_brand_config(brand: str, req: BrandConfigUpdate, db: Session = Depends(get_db)):
    tenant_id = _default_ops_tenant_id(db)
    cfg = db.get(BrandConfig, (tenant_id, brand))
    if cfg is None:
        cfg = BrandConfig(
            tenant_id=tenant_id,
            brand=brand,
            tone=req.tone,
            allowed_actions=req.allowed_actions,
            languages=req.languages,
        )
        db.add(cfg)
    else:
        cfg.tone = req.tone
        cfg.allowed_actions = req.allowed_actions
        cfg.languages = req.languages
    db.commit()
    return {
        "brand": cfg.brand,
        "tone": cfg.tone,
        "allowed_actions": cfg.allowed_actions,
        "languages": cfg.languages,
    }