"""Data model; relationships do not replace authorization or workflow checks.

Run the reviewed PostgreSQL migration before using the new relationships.
Never run create_all() against an existing database as a migration substitute.
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database import Base


# Existing tables: no existing columns are renamed, removed, or converted.
# The named composite constraints below require the separate migration.
class Tenant(Base):
    __tablename__ = 'tenants'
    tenant_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Shipment(Base):
    __tablename__ = 'shipments'
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey('tenants.tenant_id'), nullable=False)
    awb: Mapped[str] = mapped_column(String(100), nullable=False)
    brand: Mapped[str | None] = mapped_column(String(150))
    payment_mode: Mapped[str | None] = mapped_column(String(30))
    cod_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    customer: Mapped[dict | None] = mapped_column(JSON)
    address: Mapped[dict | None] = mapped_column(JSON)
    items: Mapped[list | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint('tenant_id', 'awb'),
        UniqueConstraint('tenant_id', 'id', 'awb', name='uq_shipments_tenant_id_awb'),
    )


class NdrEvent(Base):
    __tablename__ = 'ndr_events'
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey('tenants.tenant_id'), nullable=False)
    shipment_id: Mapped[int] = mapped_column(ForeignKey('shipments.id'), nullable=False)
    ndr_id: Mapped[str] = mapped_column(String(100), nullable=False)
    awb: Mapped[str] = mapped_column(String(100), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(100), nullable=False)
    courier_remark: Mapped[str | None] = mapped_column(Text)
    attempt_no: Mapped[int | None] = mapped_column(Integer)
    attempted_at: Mapped[str | None] = mapped_column(String(100))
    raw_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint('tenant_id', 'ndr_id'),
        UniqueConstraint('tenant_id', 'shipment_id', 'id', name='uq_ndr_tenant_shipment_id'),
        ForeignKeyConstraint(
            ['tenant_id', 'shipment_id', 'awb'],
            ['shipments.tenant_id', 'shipments.id', 'shipments.awb'],
            name='fk_ndr_shipment_tenant_awb',
        ),
    )


class Conversation(Base):
    __tablename__ = 'conversations'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    shipment_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    ndr_event_id: Mapped[int | None] = mapped_column(Integer)
    awb: Mapped[str] = mapped_column(String(100), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False, server_default=text("'ops_demo'"))
    status: Mapped[str] = mapped_column(String(40), nullable=False, server_default=text("'ACTIVE'"), index=True)
    language: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'en'"))
    pending_action: Mapped[dict | None] = mapped_column(JSON)
    outcome: Mapped[str | None] = mapped_column(String(40))
    # Ciphertext storage only: the application must encrypt and authenticate
    # the TMS key before writing it, using a key held outside this database.
    encrypted_tms_key: Mapped[str | None] = mapped_column(Text)
    processing_token: Mapped[str | None] = mapped_column(String(64))
    processing_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text('0'))
    first_contacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # NULL means unmeasured, not free.
    total_cost_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    __table_args__ = (
        UniqueConstraint('tenant_id', 'shipment_id', 'id', name='uq_conversation_tenant_shipment_id'),
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'awb'],
                             ['shipments.tenant_id', 'shipments.id', 'shipments.awb'],
                             name='fk_conversation_shipment_tenant_awb'),
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'ndr_event_id'],
                             ['ndr_events.tenant_id', 'ndr_events.shipment_id', 'ndr_events.id'],
                             name='fk_conversation_ndr_same_shipment'),
        CheckConstraint("source IN ('ops_demo', 'eval_hook')", name='ck_conversation_source'),
        CheckConstraint('(processing_token IS NULL AND processing_lease_until IS NULL) OR '
                        '(processing_token IS NOT NULL AND processing_lease_until IS NOT NULL)',
                        name='ck_conversation_lease_pair'),
        CheckConstraint('processing_generation >= 0', name='ck_conversation_generation'),
    )


class Message(Base):
    __tablename__ = 'messages'
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey('conversations.id'), nullable=False, index=True)
    sender: Mapped[str] = mapped_column(String(20), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # A name or column is not proof that redaction has actually been performed.
    redacted_text: Mapped[str | None] = mapped_column(Text)
    decision_trace: Mapped[dict | None] = mapped_column(JSON)
    dedupe_key: Mapped[str | None] = mapped_column(String(128))
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_inr: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (UniqueConstraint('conversation_id', 'dedupe_key', name='uq_message_conversation_dedupe'),)


class TmsOperation(Base):
    __tablename__ = 'tms_operations'
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    shipment_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    awb: Mapped[str] = mapped_column(String(100), nullable=False)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False)
    # Both keys must be persisted before the first send and reused for retries.
    logical_action_key: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, server_default=text("'PENDING'"))
    response_summary: Mapped[dict | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text('0'))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    __table_args__ = (
        UniqueConstraint('tenant_id', 'logical_action_key', name='uq_operation_tenant_logical_action'),
        # A safety opt-out must not be blocked by an unresolved delivery write.
        # Separate indexes permit at most one unresolved opt-out and one other
        # unresolved operation. STOP still suppresses messaging locally first.
        Index('uq_tms_unresolved_non_optout', 'tenant_id', 'shipment_id', unique=True,
              postgresql_where=text("status IN ('PENDING', 'UNKNOWN') AND action_type <> 'opt_out'"),
              sqlite_where=text("status IN ('PENDING', 'UNKNOWN') AND action_type <> 'opt_out'")),
        Index('uq_tms_unresolved_optout', 'tenant_id', 'shipment_id', unique=True,
              postgresql_where=text("status IN ('PENDING', 'UNKNOWN') AND action_type = 'opt_out'"),
              sqlite_where=text("status IN ('PENDING', 'UNKNOWN') AND action_type = 'opt_out'")),
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'awb'],
                             ['shipments.tenant_id', 'shipments.id', 'shipments.awb'],
                             name='fk_operation_shipment_tenant_awb'),
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'conversation_id'],
                             ['conversations.tenant_id', 'conversations.shipment_id', 'conversations.id'],
                             name='fk_operation_conversation_same_shipment'),
        CheckConstraint("action_type IN ('reattempt', 'address_update', 'prepaid', 'rto', 'opt_out')",
                        name='ck_operation_action_type'),
        CheckConstraint("status IN ('PENDING', 'CONFIRMED', 'UNKNOWN', 'REJECTED', 'FAILED')",
                        name='ck_operation_status'),
        CheckConstraint('attempts >= 0', name='ck_operation_attempts'),
    )


class ShipmentEvent(Base):
    __tablename__ = 'shipment_events'
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    shipment_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    awb: Mapped[str] = mapped_column(String(100), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'awb'],
                             ['shipments.tenant_id', 'shipments.id', 'shipments.awb'],
                             name='fk_shipment_event_shipment_tenant_awb'),
        ForeignKeyConstraint(['tenant_id', 'shipment_id', 'conversation_id'],
                             ['conversations.tenant_id', 'conversations.shipment_id', 'conversations.id'],
                             name='fk_shipment_event_conversation_same_shipment'),
    )


class Reminder(Base):
    __tablename__ = 'reminders'
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey('conversations.id'), nullable=False, unique=True)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'PENDING'"))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'CLAIMED', 'SENT', 'CANCELLED')", name='ck_reminder_status'),
    )


class ChatToken(Base):
    __tablename__ = 'chat_tokens'
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey('conversations.id'), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BrandConfig(Base):
    __tablename__ = 'brand_configs'
    tenant_id: Mapped[str] = mapped_column(ForeignKey('tenants.tenant_id'), primary_key=True)
    brand: Mapped[str] = mapped_column(String(150), primary_key=True)
    tone: Mapped[str] = mapped_column(String(50), nullable=False, default='friendly')
    allowed_actions: Mapped[list] = mapped_column(JSON, nullable=False,
                                                  default=lambda: ['reattempt', 'address_update', 'prepaid', 'rto'])
    languages: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: ['en', 'hinglish', 'hi', 'ta'])
