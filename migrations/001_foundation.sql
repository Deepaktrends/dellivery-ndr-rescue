-- Review and back up first. One-time PostgreSQL migration; never runs at startup.
-- Stops if legacy NDR tenant/shipment/AWB links conflict, or a target table exists.
-- Locking may briefly block readers/writers. Requires an isolated maintenance window.
-- Execute with psql -X -v ON_ERROR_STOP=1 after backup and read-only preflight.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SET LOCAL search_path = public, pg_catalog;
LOCK TABLE public.tenants, public.shipments, public.ndr_events IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE target_name text;
BEGIN
    FOREACH target_name IN ARRAY ARRAY['conversations','messages','tms_operations',
        'shipment_events','reminders','chat_tokens','brand_configs'] LOOP
        IF to_regclass('public.' || target_name) IS NOT NULL THEN
            RAISE EXCEPTION 'Migration stopped: target table % already exists', target_name;
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM public.ndr_events AS n
        LEFT JOIN public.shipments AS s ON s.id = n.shipment_id
        WHERE s.id IS NULL OR s.tenant_id IS DISTINCT FROM n.tenant_id
           OR s.awb IS DISTINCT FROM n.awb
    ) THEN
        RAISE EXCEPTION 'Migration stopped: legacy NDR tenant/shipment/AWB mismatch; review without deleting data';
    END IF;
END $$;

ALTER TABLE public.shipments ADD CONSTRAINT uq_shipments_tenant_id_awb
    UNIQUE (tenant_id, id, awb);
ALTER TABLE public.ndr_events ADD CONSTRAINT uq_ndr_tenant_shipment_id
    UNIQUE (tenant_id, shipment_id, id);
ALTER TABLE public.ndr_events ADD CONSTRAINT fk_ndr_shipment_tenant_awb
    FOREIGN KEY (tenant_id, shipment_id, awb)
    REFERENCES public.shipments (tenant_id, id, awb);

CREATE TABLE brand_configs (
	tenant_id VARCHAR(100) NOT NULL,
	brand VARCHAR(150) NOT NULL,
	tone VARCHAR(50) NOT NULL,
	allowed_actions JSON NOT NULL,
	languages JSON NOT NULL,
	PRIMARY KEY (tenant_id, brand),
	FOREIGN KEY(tenant_id) REFERENCES tenants (tenant_id)
);

CREATE TABLE conversations (
	id VARCHAR(64) NOT NULL,
	tenant_id VARCHAR(100) NOT NULL,
	shipment_id INTEGER NOT NULL,
	ndr_event_id INTEGER,
	awb VARCHAR(100) NOT NULL,
	source VARCHAR(30) DEFAULT 'ops_demo' NOT NULL,
	status VARCHAR(40) DEFAULT 'ACTIVE' NOT NULL,
	language VARCHAR(20) DEFAULT 'en' NOT NULL,
	pending_action JSON,
	outcome VARCHAR(40),
	encrypted_tms_key TEXT,
	processing_token VARCHAR(64),
	processing_lease_until TIMESTAMP WITH TIME ZONE,
	processing_generation INTEGER DEFAULT 0 NOT NULL,
	first_contacted_at TIMESTAMP WITH TIME ZONE,
	resolved_at TIMESTAMP WITH TIME ZONE,
	total_cost_inr NUMERIC(10, 4),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_conversation_tenant_shipment_id UNIQUE (tenant_id, shipment_id, id),
	CONSTRAINT fk_conversation_shipment_tenant_awb FOREIGN KEY(tenant_id, shipment_id, awb) REFERENCES shipments (tenant_id, id, awb),
	CONSTRAINT fk_conversation_ndr_same_shipment FOREIGN KEY(tenant_id, shipment_id, ndr_event_id) REFERENCES ndr_events (tenant_id, shipment_id, id),
	CONSTRAINT ck_conversation_source CHECK (source IN ('ops_demo', 'eval_hook')),
	CONSTRAINT ck_conversation_lease_pair CHECK ((processing_token IS NULL AND processing_lease_until IS NULL) OR (processing_token IS NOT NULL AND processing_lease_until IS NOT NULL)),
	CONSTRAINT ck_conversation_generation CHECK (processing_generation >= 0)
);

CREATE INDEX ix_conversations_shipment_id ON conversations (shipment_id);

CREATE INDEX ix_conversations_status ON conversations (status);

CREATE INDEX ix_conversations_tenant_id ON conversations (tenant_id);

CREATE TABLE chat_tokens (
	id SERIAL NOT NULL,
	conversation_id VARCHAR(64) NOT NULL,
	token_hash VARCHAR(64) NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	revoked_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(conversation_id) REFERENCES conversations (id),
	UNIQUE (token_hash)
);

CREATE INDEX ix_chat_tokens_conversation_id ON chat_tokens (conversation_id);

CREATE TABLE messages (
	id SERIAL NOT NULL,
	conversation_id VARCHAR(64) NOT NULL,
	sender VARCHAR(20) NOT NULL,
	text TEXT NOT NULL,
	redacted_text TEXT,
	decision_trace JSON,
	dedupe_key VARCHAR(128),
	prompt_tokens INTEGER,
	completion_tokens INTEGER,
	cost_inr NUMERIC(10, 4),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_message_conversation_dedupe UNIQUE (conversation_id, dedupe_key),
	FOREIGN KEY(conversation_id) REFERENCES conversations (id)
);

CREATE INDEX ix_messages_conversation_id ON messages (conversation_id);

CREATE TABLE reminders (
	id SERIAL NOT NULL,
	conversation_id VARCHAR(64) NOT NULL,
	scheduled_for TIMESTAMP WITH TIME ZONE NOT NULL,
	status VARCHAR(20) DEFAULT 'PENDING' NOT NULL,
	sent_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_reminder_status CHECK (status IN ('PENDING', 'CLAIMED', 'SENT', 'CANCELLED')),
	UNIQUE (conversation_id),
	FOREIGN KEY(conversation_id) REFERENCES conversations (id)
);

CREATE INDEX ix_reminders_scheduled_for ON reminders (scheduled_for);

CREATE TABLE shipment_events (
	id SERIAL NOT NULL,
	tenant_id VARCHAR(100) NOT NULL,
	shipment_id INTEGER NOT NULL,
	awb VARCHAR(100) NOT NULL,
	conversation_id VARCHAR(64),
	event_type VARCHAR(60) NOT NULL,
	summary TEXT NOT NULL,
	meta JSON,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT fk_shipment_event_shipment_tenant_awb FOREIGN KEY(tenant_id, shipment_id, awb) REFERENCES shipments (tenant_id, id, awb),
	CONSTRAINT fk_shipment_event_conversation_same_shipment FOREIGN KEY(tenant_id, shipment_id, conversation_id) REFERENCES conversations (tenant_id, shipment_id, id)
);

CREATE INDEX ix_shipment_events_conversation_id ON shipment_events (conversation_id);

CREATE INDEX ix_shipment_events_shipment_id ON shipment_events (shipment_id);

CREATE INDEX ix_shipment_events_tenant_id ON shipment_events (tenant_id);

CREATE TABLE tms_operations (
	id SERIAL NOT NULL,
	tenant_id VARCHAR(100) NOT NULL,
	shipment_id INTEGER NOT NULL,
	conversation_id VARCHAR(64) NOT NULL,
	awb VARCHAR(100) NOT NULL,
	action_type VARCHAR(40) NOT NULL,
	logical_action_key VARCHAR(128) NOT NULL,
	idempotency_key VARCHAR(128) NOT NULL,
	payload JSON NOT NULL,
	status VARCHAR(30) DEFAULT 'PENDING' NOT NULL,
	response_summary JSON,
	attempts INTEGER DEFAULT 0 NOT NULL,
	last_error TEXT,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_operation_tenant_logical_action UNIQUE (tenant_id, logical_action_key),
	CONSTRAINT fk_operation_shipment_tenant_awb FOREIGN KEY(tenant_id, shipment_id, awb) REFERENCES shipments (tenant_id, id, awb),
	CONSTRAINT fk_operation_conversation_same_shipment FOREIGN KEY(tenant_id, shipment_id, conversation_id) REFERENCES conversations (tenant_id, shipment_id, id),
	CONSTRAINT ck_operation_action_type CHECK (action_type IN ('reattempt', 'address_update', 'prepaid', 'rto', 'opt_out')),
	CONSTRAINT ck_operation_status CHECK (status IN ('PENDING', 'CONFIRMED', 'UNKNOWN', 'REJECTED', 'FAILED')),
	CONSTRAINT ck_operation_attempts CHECK (attempts >= 0),
	UNIQUE (idempotency_key)
);

CREATE INDEX ix_tms_operations_conversation_id ON tms_operations (conversation_id);

CREATE INDEX ix_tms_operations_shipment_id ON tms_operations (shipment_id);

CREATE INDEX ix_tms_operations_tenant_id ON tms_operations (tenant_id);

CREATE UNIQUE INDEX uq_tms_unresolved_non_optout ON tms_operations (tenant_id, shipment_id) WHERE status IN ('PENDING', 'UNKNOWN') AND action_type <> 'opt_out';

CREATE UNIQUE INDEX uq_tms_unresolved_optout ON tms_operations (tenant_id, shipment_id) WHERE status IN ('PENDING', 'UNKNOWN') AND action_type = 'opt_out';


COMMIT;
