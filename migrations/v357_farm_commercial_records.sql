-- Farm-scoped evidence for membership, supply, brand use and private referrals.
-- No accounting entries, remote delivery or provider credentials.
BEGIN;
SET LOCAL lock_timeout = '2s';

CREATE TABLE IF NOT EXISTS farm_commercial_records (
    tenant_id uuid NOT NULL,
    farm_id varchar(50) NOT NULL,
    record_id uuid NOT NULL,
    actor_id text NOT NULL CHECK (btrim(actor_id) <> ''),
    recorded_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    kind text NOT NULL CHECK (kind IN
        ('membership','supply','brand_entitlement','finance_referral','withdraw_referral')),
    valid_from date NOT NULL,
    valid_until date NOT NULL CHECK (valid_until >= valid_from),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'
        AND payload->>'kind' IS NOT DISTINCT FROM kind
        AND NULLIF(btrim(payload->>'evidence_ref'),'') IS NOT NULL),
    PRIMARY KEY (tenant_id,record_id),
    FOREIGN KEY (tenant_id,farm_id) REFERENCES farms(tenant_id,farm_id) ON DELETE RESTRICT,
    CHECK (kind <> 'finance_referral' OR payload->'consent' IS NOT DISTINCT FROM 'true'::jsonb)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_commercial_evidence
    ON farm_commercial_records (tenant_id,kind,(payload->>'evidence_ref'));
CREATE UNIQUE INDEX IF NOT EXISTS uq_referral_withdrawal
    ON farm_commercial_records (tenant_id,(payload->>'referral_id')) WHERE kind='withdraw_referral';
CREATE INDEX IF NOT EXISTS ix_commercial_brand
    ON farm_commercial_records (tenant_id,(payload->>'brand_id')) WHERE kind='brand_entitlement';

SELECT _sahool_apply_tenant_rls('farm_commercial_records');
ALTER TABLE farm_commercial_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE farm_commercial_records FORCE ROW LEVEL SECURITY;
ALTER POLICY tenant_isolation ON farm_commercial_records
    USING (tenant_id::text=public.sahool_effective_tenant_id())
    WITH CHECK (tenant_id::text=public.sahool_effective_tenant_id());
-- Even other members of the farm cannot read a private request.
DROP POLICY IF EXISTS commercial_actor ON farm_commercial_records;
CREATE POLICY commercial_actor ON farm_commercial_records AS RESTRICTIVE
    USING (kind NOT IN ('finance_referral','withdraw_referral')
           OR actor_id=current_setting('app.current_user_id',true))
    WITH CHECK (current_user='sahool_farm_ledger_owner' AND actor_id=current_setting('app.current_user_id',true)
        AND (kind IN ('finance_referral','withdraw_referral')
             OR current_setting('app.current_role',true)='owner'));
CREATE OR REPLACE FUNCTION commercial_history_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    RAISE EXCEPTION 'farm_commercial_records_append_only' USING ERRCODE='55000';
END $$;
DROP TRIGGER IF EXISTS commercial_history_immutable ON farm_commercial_records;
CREATE TRIGGER commercial_history_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
    ON farm_commercial_records FOR EACH STATEMENT EXECUTE FUNCTION commercial_history_guard();

ALTER TABLE market_sales_listings
    ADD COLUMN IF NOT EXISTS brand_entitlement_id uuid,
    ADD COLUMN IF NOT EXISTS brand_id text,
    ADD COLUMN IF NOT EXISTS brand_name text,
    ADD COLUMN IF NOT EXISTS brand_owner_id text,
    ADD COLUMN IF NOT EXISTS brand_owner text;
ALTER TABLE market_sales_listings DROP CONSTRAINT IF EXISTS listing_brand_scope;
ALTER TABLE market_sales_listings ADD CONSTRAINT listing_brand_scope
    FOREIGN KEY (tenant_id,brand_entitlement_id)
    REFERENCES farm_commercial_records(tenant_id,record_id) ON DELETE RESTRICT;
ALTER TABLE market_sales_listings DROP CONSTRAINT IF EXISTS listing_brand_complete;
ALTER TABLE market_sales_listings ADD CONSTRAINT listing_brand_complete CHECK (
    num_nonnulls(brand_entitlement_id,brand_id,brand_name,brand_owner,brand_owner_id)=0
    OR (num_nonnulls(brand_entitlement_id,brand_id,brand_name,brand_owner,brand_owner_id)=5
        AND harvest_lot_id IS NOT NULL AND tenant_id IS NOT NULL AND available_until IS NOT NULL));

-- Hash-bound details live on append-only custody events. Old manual harvests
-- remain manual. Only a typed ticket supplies a reported scale provenance.
CREATE UNIQUE INDEX IF NOT EXISTS uq_harvest_scale_ticket
    ON custody_chain_events (tenant_id,lower(event_details#>>'{scale_ticket,ticket_id}'))
    WHERE event_type='harvest' AND event_details ? 'scale_ticket';
ALTER TABLE custody_chain_events DROP CONSTRAINT IF EXISTS custody_chain_events_event_type_check;
ALTER TABLE custody_chain_events ADD CONSTRAINT custody_chain_events_event_type_check
    CHECK (event_type IN ('harvest','storage','quality_check','transport','sales','manufacturing'));
ALTER TABLE harvest_lots DROP CONSTRAINT IF EXISTS harvest_lots_status_check;
ALTER TABLE harvest_lots ADD CONSTRAINT harvest_lots_status_check
    CHECK (status IN ('harvested','stored','in_transit','at_market','sold','rejected','processed'));
CREATE UNIQUE INDEX IF NOT EXISTS uq_manufacturing_batch
    ON custody_chain_events (tenant_id,lower(event_details->>'batch_id'))
    WHERE event_type='manufacturing';
ALTER TABLE custody_chain_events DROP CONSTRAINT IF EXISTS custody_manufacturing_mass;
ALTER TABLE custody_chain_events ADD CONSTRAINT custody_manufacturing_mass CHECK (
    event_type <> 'manufacturing' OR (
        NULLIF(btrim(event_details->>'batch_id'),'') IS NOT NULL
        AND NULLIF(btrim(event_details->>'output_batch_id'),'') IS NOT NULL
        AND quantity_kg > 0 AND quantity_kg = (event_details->>'input_kg')::numeric
        AND (event_details->>'output_kg')::numeric > 0
        AND (event_details->>'waste_kg')::numeric >= 0
        AND quantity_kg = (event_details->>'output_kg')::numeric + (event_details->>'waste_kg')::numeric
    ) IS TRUE);
CREATE UNIQUE INDEX IF NOT EXISTS uq_manufacturing_output
    ON custody_chain_events (tenant_id,lower(event_details->>'output_batch_id'))
    WHERE event_type='manufacturing';

-- v344's field-management role owns the only callable insertion path. The
-- caller supplies a typed command. Identity and inherited parties come from
-- the session and immutable parent records, never from a client assertion.
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(357, 1);
    IF to_regrole('sahool_r27_call_platform') IS NULL OR NOT EXISTS (
        SELECT FROM pg_roles WHERE rolname='sahool_farm_ledger_owner'
          AND NOT (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                   OR rolcreatedb OR rolreplication OR rolinherit)
    ) THEN
        RAISE EXCEPTION 'v357 requires v344 restricted farm ledger roles';
    END IF;
    IF EXISTS (SELECT FROM pg_auth_members WHERE 'sahool_farm_ledger_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_farm_ledger_owner','public','CREATE')
       OR EXISTS (SELECT FROM pg_proc WHERE proname='field_record_commercial'
           AND pronamespace='public'::regnamespace
           AND (proowner <> 'sahool_farm_ledger_owner'::regrole
                OR oid IS DISTINCT FROM to_regprocedure('public.field_record_commercial(uuid,text,uuid,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected commercial routine owner, privileges or overload';
    END IF;
END $install$;
GRANT CREATE ON SCHEMA public TO sahool_farm_ledger_owner;
GRANT SELECT, INSERT ON public.farm_commercial_records TO sahool_farm_ledger_owner;
SET LOCAL ROLE sahool_farm_ledger_owner;
CREATE OR REPLACE FUNCTION public.field_record_commercial(t uuid, farm text, command_id uuid, p jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
DECLARE
    actor text := NULLIF(btrim(current_setting('app.current_user_id',true)), '');
    caller text := current_setting('app.current_role',true);
    action text := p->>'kind';
    today date := (statement_timestamp() AT TIME ZONE 'UTC')::date;
    starts date;
    ends date;
    expected text[];
    parent public.farm_commercial_records%ROWTYPE;
    owner_id text;
BEGIN
    IF current_setting('role') IS DISTINCT FROM 'sahool_r27_call_platform'
       OR t IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
       OR coalesce(nullif(current_setting('app.tenant_id',true),''),t::text) <> t::text
       OR NOT row_security_active('public.farm_commercial_records'::regclass)
       OR actor IS NULL OR caller IS NULL OR command_id IS NULL
       OR jsonb_typeof(p) IS DISTINCT FROM 'object'
       OR NOT EXISTS (SELECT FROM public.farms f WHERE f.tenant_id=t AND f.farm_id=farm)
       OR (caller <> 'owner' AND (
            caller NOT IN ('worker','manager') OR action NOT IN ('finance_referral','withdraw_referral')
            OR NOT EXISTS (SELECT FROM public.farm_access_grants g WHERE g.tenant_id=t
                   AND g.user_id=actor AND g.farm_id=farm AND g.is_active)
       )) THEN
        RAISE EXCEPTION 'commercial scope mismatch' USING ERRCODE='42501';
    END IF;

    expected := ARRAY['kind','evidence_ref'] || CASE action
        WHEN 'membership' THEN ARRAY['farmer_id','cooperative_id','valid_from','valid_until']
        WHEN 'supply' THEN ARRAY['membership_id','factory_id','crop','valid_from','valid_until']
        WHEN 'brand_entitlement' THEN ARRAY['supply_id','harvest_lot_id','brand_id','brand_name',
                                             'brand_owner','valid_from','valid_until']
        WHEN 'finance_referral' THEN ARRAY['membership_id','provider_id','purpose','consent','valid_until']
        WHEN 'withdraw_referral' THEN ARRAY['referral_id']
        ELSE ARRAY[]::text[] END;
    IF NOT (p ?& expected) OR (p - expected) <> '{}'::jsonb
       OR EXISTS (SELECT FROM jsonb_each(p) WHERE key <> 'consent'
                    AND (jsonb_typeof(value)<>'string' OR btrim(p->>key)=''))
       OR (action='finance_referral' AND (p->'consent' IS DISTINCT FROM 'true'::jsonb
                OR p->>'purpose' NOT IN ('inputs','equipment','working_capital'))) THEN
        RAISE EXCEPTION 'invalid commercial command' USING ERRCODE='22023';
    END IF;
    starts := coalesce((p->>'valid_from')::date,today);
    ends := coalesce((p->>'valid_until')::date,today);
    IF NOT isfinite(starts) OR NOT isfinite(ends) OR starts>ends THEN
        RETURN 'outside_commercial_term';
    END IF;
    IF action <> 'membership' THEN
        SELECT * INTO parent FROM public.farm_commercial_records r WHERE r.tenant_id=t AND r.farm_id=farm
          AND r.record_id=coalesce(p->>'supply_id',p->>'membership_id',p->>'referral_id')::uuid
          AND r.kind=CASE action WHEN 'brand_entitlement' THEN 'supply'
                    WHEN 'withdraw_referral' THEN 'finance_referral' ELSE 'membership' END;
        IF NOT FOUND THEN RETURN 'commercial_record_not_found'; END IF;
        IF action<>'withdraw_referral' AND (starts<parent.valid_from OR ends>parent.valid_until) THEN
            RETURN 'outside_commercial_term';
        END IF;
        IF (action='finance_referral' AND parent.payload->>'farmer_id' IS DISTINCT FROM actor)
           OR (action='withdraw_referral' AND parent.actor_id IS DISTINCT FROM actor) THEN
            RETURN 'farmer_only';
        END IF;
    END IF;
    IF action='supply' THEN
        p := p || jsonb_build_object('farmer_id',parent.payload->>'farmer_id',
                                     'cooperative_id',parent.payload->>'cooperative_id');
    ELSIF action='brand_entitlement' THEN
        IF NOT EXISTS (SELECT FROM public.harvest_lots l JOIN public.fields f USING(tenant_id,field_id)
           JOIN public.seasons s USING(tenant_id,field_id,season_id)
           WHERE l.tenant_id=t AND f.farm_id=farm AND l.harvest_lot_id=p->>'harvest_lot_id'
             AND s.harvest_farm_id=f.farm_id AND s.harvest_digest IS NOT NULL AND l.crop=parent.payload->>'crop'
             AND l.harvest_date BETWEEN parent.valid_from AND parent.valid_until) THEN
            RETURN 'brand_requires_sealed_supply_lot';
        END IF;
        IF p->>'brand_owner' NOT IN ('farmer','cooperative','factory') THEN
            RETURN 'brand_identity_conflict';
        END IF;
        owner_id := parent.payload->>((p->>'brand_owner') || '_id');
        PERFORM pg_advisory_xact_lock(hashtextextended('brand:' || t::text || ':' || (p->>'brand_id'),0));
        IF owner_id IS NULL OR EXISTS (SELECT FROM public.farm_commercial_records r WHERE r.tenant_id=t
            AND r.kind='brand_entitlement' AND r.payload->>'brand_id'=p->>'brand_id'
            AND (r.payload->>'brand_owner',r.payload->>'brand_owner_id',r.payload->>'brand_name')
                IS DISTINCT FROM (p->>'brand_owner',owner_id,p->>'brand_name')) THEN
            RETURN 'brand_identity_conflict';
        END IF;
        p := p || jsonb_build_object('brand_owner_id',owner_id,'crop',parent.payload->>'crop');
    END IF;

    INSERT INTO public.farm_commercial_records
        (tenant_id,farm_id,record_id,kind,actor_id,valid_from,valid_until,payload)
        VALUES (t,farm,command_id,action,actor,starts,ends,p) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN RETURN 'duplicate_commercial_record'; END IF;
    RETURN command_id::text;
END $body$;
REVOKE ALL ON FUNCTION public.field_record_commercial(uuid,text,uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.field_record_commercial(uuid,text,uuid,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_farm_ledger_owner;
DO $verify$
BEGIN
    IF EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
                WHERE p.oid='public.field_record_commercial(uuid,text,uuid,jsonb)'::regprocedure
                  AND (a.grantee NOT IN ('sahool_farm_ledger_owner'::regrole,
                                         'sahool_r27_call_platform'::regrole) OR a.is_grantable)) THEN
        RAISE EXCEPTION 'unexpected commercial command grant';
    END IF;
END $verify$;
COMMIT;
