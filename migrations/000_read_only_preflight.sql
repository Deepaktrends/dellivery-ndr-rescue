-- Read-only checks. Run against the intended database after backup; do not post PII.
SELECT current_database() AS database_name, current_schema() AS current_schema;
SELECT 'tenants' AS entity, count(*) AS records FROM public.tenants
UNION ALL SELECT 'shipments', count(*) FROM public.shipments
UNION ALL SELECT 'ndr_events', count(*) FROM public.ndr_events;
SELECT count(*) AS legacy_link_mismatch_count
FROM public.ndr_events AS n
LEFT JOIN public.shipments AS s ON s.id = n.shipment_id
WHERE s.id IS NULL OR s.tenant_id IS DISTINCT FROM n.tenant_id
   OR s.awb IS DISTINCT FROM n.awb;
SELECT conrelid::regclass AS table_name, conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN ('public.tenants'::regclass, 'public.shipments'::regclass, 'public.ndr_events'::regclass)
ORDER BY conrelid::regclass::text, conname;
SELECT table_name, column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_schema = 'public' AND table_name IN ('tenants', 'shipments', 'ndr_events')
ORDER BY table_name, ordinal_position;
SELECT name, to_regclass('public.' || name) IS NOT NULL AS already_exists
FROM unnest(ARRAY['conversations','messages','tms_operations','shipment_events','reminders','chat_tokens','brand_configs']) AS name;
