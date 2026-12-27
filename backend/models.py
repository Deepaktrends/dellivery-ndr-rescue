from sqlalchemy import (
    String, Integer, Text, Numeric,
    DateTime, ForeignKey, JSON,
    UniqueConstraint, func
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database import Base


class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id: Mapped[str] = mapped_column(
        String(100), primary_key=True
    )
    name: Mapped[str] = mapped_column(
        String(150), nullable=False
    )
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now()
    )


class Shipment(Base):
    __tablename__ = "shipments"

    id: Mapped[int] = mapped_column(primary_key=True)

    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.tenant_id"),
        nullable=False
    )

    awb: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    brand: Mapped[str | None] = mapped_column(String(150))
    payment_mode: Mapped[str | None] = mapped_column(String(30))
    cod_amount: Mapped[float | None] = mapped_column(Numeric(12, 2))

    customer: Mapped[dict | None] = mapped_column(JSON)
    address: Mapped[dict | None] = mapped_column(JSON)
    items: Mapped[list | None] = mapped_column(JSON)

    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "awb"),
    )


class NdrEvent(Base):
    __tablename__ = "ndr_events"

    id: Mapped[int] = mapped_column(primary_key=True)

    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.tenant_id"),
        nullable=False
    )

    shipment_id: Mapped[int] = mapped_column(
        ForeignKey("shipments.id"),
        nullable=False
    )

    ndr_id: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    awb: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    reason_code: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    courier_remark: Mapped[str | None] = mapped_column(Text)
    attempt_no: Mapped[int | None] = mapped_column(Integer)
    attempted_at: Mapped[str | None] = mapped_column(String(100))

    raw_data: Mapped[dict] = mapped_column(JSON, nullable=False)

    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "ndr_id"),
    )