"""Safe isolated tests: model constraints use SQLite in memory, never Neon."""
import os

# Run this file in a separate pytest process. Its model tests create their own
# in-memory SQLite engine and never call the application's configured engine.
# Temporarily set import-time values, then restore the caller's environment.
_original_env = {key: os.environ.get(key) for key in ('DATABASE_URL', 'ENABLE_EVAL_HOOKS', 'CORS_ORIGINS')}
os.environ.setdefault('DATABASE_URL', 'sqlite:////tmp/dellivery_foundation_unused_test.sqlite3')
os.environ['ENABLE_EVAL_HOOKS'] = 'false'
os.environ['CORS_ORIGINS'] = 'http://localhost:5173'

import pytest
from cryptography.fernet import Fernet
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database import Base
from backend import main
from backend.key_vault import KeyVaultError, TMSKeyVault
from backend.models import (
    BrandConfig, ChatToken, Conversation, Message, NdrEvent, Reminder,
    Shipment, ShipmentEvent, Tenant, TmsOperation,
)
for _key, _value in _original_env.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value


@pytest.fixture
def db():
    engine = create_engine('sqlite:///:memory:')
    @event.listens_for(engine, 'connect')
    def enable_fk(dbapi_conn, connection_record):
        dbapi_conn.execute('PRAGMA foreign_keys=ON')
    Base.metadata.create_all(engine)  # In-memory test database only.
    with Session(engine) as session:
        session.add_all([Tenant(tenant_id='A', name='A'), Tenant(tenant_id='B', name='B')])
        session.commit()
        session.add_all([Shipment(id=1, tenant_id='A', awb='AWB-A'),
                         Shipment(id=2, tenant_id='A', awb='AWB-A2'),
                         Shipment(id=3, tenant_id='B', awb='AWB-B')])
        session.commit()
        session.add_all([
            NdrEvent(id=1, tenant_id='A', shipment_id=1, ndr_id='NDR-A', awb='AWB-A', reason_code='TEST', raw_data={}),
            NdrEvent(id=2, tenant_id='A', shipment_id=2, ndr_id='NDR-A2', awb='AWB-A2', reason_code='TEST', raw_data={}),
        ])
        session.commit()
        yield session
    engine.dispose()


def expect_integrity_error(db, item):
    db.add(item)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def add_conversations(db):
    db.add_all([
        Conversation(id='CA', tenant_id='A', shipment_id=1, ndr_event_id=1, awb='AWB-A'),
        Conversation(id='CB', tenant_id='B', shipment_id=3, awb='AWB-B', source='eval_hook'),
    ])
    db.commit()


def test_ndr_wrong_tenant_and_wrong_awb_rejected(db):
    expect_integrity_error(db, NdrEvent(tenant_id='B', shipment_id=1, ndr_id='X', awb='AWB-A', reason_code='TEST', raw_data={}))
    expect_integrity_error(db, NdrEvent(tenant_id='A', shipment_id=1, ndr_id='X', awb='WRONG', reason_code='TEST', raw_data={}))


def test_conversation_tenant_shipment_awb_ndr_are_consistent(db):
    expect_integrity_error(db, Conversation(id='X', tenant_id='B', shipment_id=1, awb='AWB-A'))
    expect_integrity_error(db, Conversation(id='X', tenant_id='A', shipment_id=1, awb='WRONG'))
    expect_integrity_error(db, Conversation(id='X', tenant_id='A', shipment_id=1, ndr_event_id=2, awb='AWB-A'))
    add_conversations(db)


def test_operation_and_event_require_same_conversation_and_shipment(db):
    add_conversations(db)
    expect_integrity_error(db, TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A',
                           conversation_id='CB', action_type='reattempt',
                           logical_action_key='L', idempotency_key='I', payload={}))
    expect_integrity_error(db, ShipmentEvent(tenant_id='A', shipment_id=1, awb='AWB-A',
                           conversation_id='CB', event_type='TEST', summary='safe'))


def test_idempotency_and_logical_action_constraints(db):
    add_conversations(db)
    db.add(TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                        action_type='reattempt', logical_action_key='L', idempotency_key='I', payload={}))
    db.commit()
    expect_integrity_error(db, TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                           action_type='reattempt', logical_action_key='L', idempotency_key='I2', payload={}))
    expect_integrity_error(db, TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                           action_type='reattempt', logical_action_key='L2', idempotency_key='I', payload={}))


def test_brand_config_scoped_to_tenant(db):
    db.add_all([BrandConfig(tenant_id='A', brand='Same'), BrandConfig(tenant_id='B', brand='Same')])
    db.commit()
    assert db.query(BrandConfig).count() == 2


def test_reminder_record_and_message_dedupe(db):
    from datetime import datetime, timezone
    add_conversations(db)
    db.add(Reminder(conversation_id='CA', scheduled_for=datetime.now(timezone.utc)))
    db.add(Message(conversation_id='CA', sender='system', text='test', dedupe_key='reminder:1'))
    db.commit()
    expect_integrity_error(db, Reminder(conversation_id='CA', scheduled_for=datetime.now(timezone.utc)))
    expect_integrity_error(db, Message(conversation_id='CA', sender='system', text='test', dedupe_key='reminder:1'))


def test_lease_columns_must_be_paired(db):
    expect_integrity_error(db, Conversation(id='X', tenant_id='A', shipment_id=1, awb='AWB-A', processing_token='x'))


def test_unknown_cost_is_null_not_zero(db):
    add_conversations(db)
    assert db.get(Conversation, 'CA').total_cost_inr is None


def test_key_vault_round_trip_and_scope_binding():
    vault = TMSKeyVault(Fernet.generate_key())
    ciphertext = vault.encrypt('fake-test-key', tenant_id='A', conversation_id='CA')
    assert 'fake-test-key' not in ciphertext
    assert vault.decrypt(ciphertext, tenant_id='A', conversation_id='CA') == 'fake-test-key'
    with pytest.raises(KeyVaultError):
        vault.decrypt(ciphertext, tenant_id='B', conversation_id='CA')
    with pytest.raises(KeyVaultError):
        vault.decrypt(ciphertext, tenant_id='A', conversation_id='OTHER')
    with pytest.raises(KeyVaultError):
        vault.decrypt('not-a-token', tenant_id='A', conversation_id='CA')


def test_key_vault_requires_configuration(monkeypatch):
    monkeypatch.delenv('TMS_KEY_ENCRYPTION_KEY', raising=False)
    with pytest.raises(KeyVaultError):
        TMSKeyVault()


def test_health_is_liveness_and_ready_is_database_check(monkeypatch):
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'false')
    def fail_db():
        raise RuntimeError('secret-should-not-appear')
    monkeypatch.setattr(main, 'check_database', fail_db)
    with TestClient(main.create_app()) as client:
        assert client.get('/health').status_code == 200
        response = client.get('/ready')
        assert response.status_code == 503
        assert 'secret-should-not-appear' not in response.text
    monkeypatch.setattr(main, 'check_database', lambda: 1)
    with TestClient(main.create_app()) as client:
        assert client.get('/ready').status_code == 200


def test_evaluator_router_disabled_or_enabled_explicitly(monkeypatch):
    router = APIRouter()
    @router.get('/api/eval/test-only')
    def fake_test_route():
        return {'ok': True}
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'false')
    with TestClient(main.create_app(eval_router=router)) as client:
        assert client.get('/api/eval/test-only').status_code == 404
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    with TestClient(main.create_app(eval_router=router)) as client:
        assert client.get('/api/eval/test-only').status_code == 200


def test_invalid_flag_and_wildcard_credentials_fail_closed(monkeypatch):
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'perhaps')
    with pytest.raises(ValueError):
        main.create_app()
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'false')
    monkeypatch.setenv('CORS_ORIGINS', '*')
    with pytest.raises(ValueError):
        main.create_app()


def test_only_one_unresolved_write_per_shipment(db):
    add_conversations(db)
    first = TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                         action_type='reattempt', logical_action_key='L1', idempotency_key='I1', payload={})
    db.add(first)
    db.commit()
    def conflict():
        return TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                            action_type='address_update', logical_action_key='L2', idempotency_key='I2', payload={})
    expect_integrity_error(db, conflict())
    first.status = 'UNKNOWN'
    db.commit()
    expect_integrity_error(db, conflict())
    first.status = 'CONFIRMED'
    db.commit()
    db.add(conflict())
    db.commit()


def test_enabled_eval_flag_without_router_fails_clearly(monkeypatch):
    import importlib.util
    if importlib.util.find_spec('backend.eval_routes') is not None:
        pytest.skip('A real evaluator router exists in this project')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    with pytest.raises(RuntimeError, match='not implemented'):
        main.create_app()


def test_key_vault_rejects_tampered_ciphertext_without_echoing_it():
    vault = TMSKeyVault(Fernet.generate_key())
    ciphertext = vault.encrypt('private-fake-key', tenant_id='A', conversation_id='CA')
    replacement = 'A' if ciphertext[10] != 'A' else 'B'
    tampered = ciphertext[:10] + replacement + ciphertext[11:]
    with pytest.raises(KeyVaultError) as err:
        vault.decrypt(tampered, tenant_id='A', conversation_id='CA')
    assert ciphertext not in str(err.value)
    assert 'private-fake-key' not in str(err.value)



def test_optout_not_blocked_by_uncertain_delivery_write(db):
    add_conversations(db)
    db.add(TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                        action_type='reattempt', logical_action_key='DELIVERY',
                        idempotency_key='DELIVERY-ID', payload={}, status='UNKNOWN'))
    db.commit()
    db.add(TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                        action_type='opt_out', logical_action_key='STOP', idempotency_key='STOP-ID', payload={}))
    db.commit()
    expect_integrity_error(db, TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                           action_type='opt_out', logical_action_key='STOP-2', idempotency_key='STOP-ID-2', payload={}))


def test_unknown_tms_action_type_rejected(db):
    add_conversations(db)
    expect_integrity_error(db, TmsOperation(tenant_id='A', shipment_id=1, awb='AWB-A', conversation_id='CA',
                           action_type='not_an_action', logical_action_key='X', idempotency_key='Y', payload={}))
