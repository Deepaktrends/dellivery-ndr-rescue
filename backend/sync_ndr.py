import os
from decimal import Decimal

from dotenv import load_dotenv
from sqlalchemy import select

from backend.database import Base, engine, SessionLocal
from backend.models import Tenant, Shipment, NdrEvent
from backend.tms_client import TMSClient

load_dotenv()


def sync_ndr():
    tenant_id = os.getenv("TMS_TENANT_ID")

    if not tenant_id:
        raise RuntimeError("TMS_TENANT_ID missing in .env")

    Base.metadata.create_all(bind=engine)

    client = TMSClient()
    total_saved = 0
    page = 1

    try:
        with SessionLocal() as db:

            tenant = db.get(Tenant, tenant_id)

            if tenant is None:
                tenant = Tenant(
                    tenant_id=tenant_id,
                    name="Dellivery Development"
                )
                db.add(tenant)
                db.commit()

            while page:
                print(f"Fetching page {page}...")

                result = client.get_ndr_page(page=page)
                records = result.get("data", [])

                for record in records:
                    awb = str(record["awb"])

                    shipment = db.scalar(
                        select(Shipment).where(
                            Shipment.tenant_id == tenant_id,
                            Shipment.awb == awb
                        )
                    )

                    amount = record.get("cod_amount")

                    if amount is not None:
                        amount = Decimal(str(amount))

                    customer = record.get("customer") or {}
                    address = record.get("address") or {}
                    items = record.get("items") or []

                    if shipment is None:
                        shipment = Shipment(
                            tenant_id=tenant_id,
                            awb=awb,
                            brand=record.get("brand"),
                            payment_mode=record.get("payment_mode"),
                            cod_amount=amount,
                            customer=customer,
                            address=address,
                            items=items
                        )
                        db.add(shipment)
                        db.flush()
                    else:
                        shipment.brand = record.get("brand")
                        shipment.payment_mode = record.get("payment_mode")
                        shipment.cod_amount = amount
                        shipment.customer = customer
                        shipment.address = address
                        shipment.items = items
                        db.flush()

                    existing = db.scalar(
                        select(NdrEvent).where(
                            NdrEvent.tenant_id == tenant_id,
                            NdrEvent.ndr_id == str(record["ndr_id"])
                        )
                    )

                    if existing is None:
                        db.add(
                            NdrEvent(
                                tenant_id=tenant_id,
                                shipment_id=shipment.id,
                                ndr_id=str(record["ndr_id"]),
                                awb=awb,
                                reason_code=record["reason_code"],
                                courier_remark=record.get("courier_remark"),
                                attempt_no=record.get("attempt_no"),
                                attempted_at=record.get("attempted_at"),
                                raw_data=record
                            )
                        )
                        total_saved += 1

                db.commit()

                print(f"Page {page} saved: {len(records)} records")

                page = result.get("next_page")

        print("\nNDR synchronisation completed.")
        print("New NDR events saved:", total_saved)

    except Exception:
        # Do not print raw API responses or customer information.
        raise

    finally:
        client.close()


if __name__ == "__main__":
    sync_ndr()