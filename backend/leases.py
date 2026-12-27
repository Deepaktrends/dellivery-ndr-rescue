"""Atomic conversation-processing leases for PostgreSQL.

Commit a successful claim before an external TMS call. A lease does not cancel
an already-sent network request. Recheck control state immediately before a
write, use the operation ledger, and reconcile uncertain or in-flight writes.
STOP suppression must not wait for this AI-processing lease.
"""
from dataclasses import dataclass
from datetime import timedelta
import secrets

from sqlalchemy import Interval, bindparam, func, or_, update
from sqlalchemy.orm import Session

from backend.models import Conversation


@dataclass(frozen=True)
class ProcessingLease:
    tenant_id: str
    conversation_id: str
    token: str
    generation: int


def claim_ai_processing(db: Session, tenant_id: str, conversation_id: str,
                        lease_seconds: int = 60) -> ProcessingLease | None:
    """Atomically claim eligible AI work. Caller must commit before sending."""
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 1 <= lease_seconds <= 300:
        raise ValueError('lease_seconds must be an integer from 1 to 300')
    if not tenant_id or not conversation_id:
        raise ValueError('tenant_id and conversation_id are required')
    token = secrets.token_urlsafe(32)
    now = func.statement_timestamp()
    expiry = now + bindparam('lease_duration', timedelta(seconds=lease_seconds), type_=Interval())
    stmt = (
        update(Conversation)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.id == conversation_id,
            Conversation.status.in_(['ACTIVE', 'AWAITING_CONFIRMATION']),
            or_(Conversation.processing_token.is_(None), Conversation.processing_lease_until <= now),
        )
        .values(
            processing_token=token,
            processing_lease_until=expiry,
            processing_generation=Conversation.processing_generation + 1,
        )
        .returning(Conversation.processing_generation)
    )
    generation = db.execute(stmt).scalar_one_or_none()
    if generation is None:
        return None
    return ProcessingLease(tenant_id=tenant_id, conversation_id=conversation_id,
                           token=token, generation=generation)


def release_ai_processing(db: Session, lease: ProcessingLease) -> bool:
    """Release only the current unexpired lease. Caller commits the transaction."""
    now = func.statement_timestamp()
    stmt = (
        update(Conversation)
        .where(
            Conversation.tenant_id == lease.tenant_id,
            Conversation.id == lease.conversation_id,
            Conversation.processing_token == lease.token,
            Conversation.processing_generation == lease.generation,
            Conversation.processing_lease_until > now,
        )
        .values(processing_token=None, processing_lease_until=None)
        .returning(Conversation.id)
    )
    return db.execute(stmt).scalar_one_or_none() is not None
