-- Read-only checks before migrations v313..v351 and decision 040..043. Counts only, no rows leave the database.
-- Every "blocker" line must read 0. The other lines are sizes and facts for the receipt.
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL row_security = off;  -- fails loudly rather than counting a filtered view

SELECT 'fact: server ' || current_setting('server_version') || ', role superuser or bypassrls: '
       || (SELECT (rolsuper OR rolbypassrls)::text FROM pg_roles WHERE rolname = current_user);
SELECT 'blocker: v330 needs an all-tenant role: '
       || (SELECT CASE WHEN rolsuper OR rolbypassrls THEN 0 ELSE 1 END FROM pg_roles WHERE rolname = current_user);

-- Constraints that existing rows must already satisfy
SELECT 'blocker: activities with a status v319 refuses: ' || count(*) FROM activities
 WHERE status NOT IN ('planned', 'in_progress', 'done', 'skipped', 'cancelled');
SELECT 'blocker: as-applied observations with a type v316 refuses: ' || count(*)
  FROM as_applied_irrigation_observations
 WHERE observation_type NOT IN ('flow', 'pressure', 'runtime', 'position', 'meter_volume');
SELECT 'blocker: commissioning tests with an outcome v321 refuses: ' || count(*)
  FROM irrigation_commissioning_tests_v2
 WHERE outcome NOT IN ('pass', 'degraded', 'fail', 'not_graded');
SELECT 'blocker: duplicate (tenant, farm) for v320: ' || count(*) FROM (
  SELECT 1 FROM farms GROUP BY tenant_id, farm_id HAVING count(*) > 1) d;
SELECT 'blocker: duplicate (tenant, specification) for v320: ' || count(*) FROM (
  SELECT 1 FROM irrigation_system_specifications
   GROUP BY tenant_id, specification_id HAVING count(*) > 1) d;

-- Objects this batch creates: none may exist yet (a partial earlier run would show here)
SELECT 'blocker: objects of this batch already present: ' || count(*)
  FROM unnest(ARRAY['auth_audit_log', 'field_task_event_outbox', 'user_specialty_events',
                    'corrective_findings', 'corrective_finding_events', 'farm_assets',
                    'farm_asset_revisions', 'asset_as_built_versions',
                    'season_learning_refresh_requests', 'season_learning_event_aliases',
                    'harvest_outcome_links',
      'drone_quality_events', 'field_measurement_events', 'extension_events', 'nursery_events', 'decision_automatic_irrigation_runs']) t(name)
 WHERE to_regclass('public.' || t.name) IS NOT NULL;

-- What v318 rewrites and the tables it and v319 lock
SELECT 'fact: outbox rows v318 updates: ' || count(*) FROM event_outbox WHERE status IN ('pending', 'failed');
SELECT 'fact: ' || relname || ' about ' || greatest(reltuples, 0)::bigint || ' rows, '
       || pg_size_pretty(pg_total_relation_size(oid))
  FROM pg_class
 WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
   AND relname IN ('events', 'event_outbox', 'activities', 'farm_revenue_records', 'seasons', 'farms',
                   'harvest_lots', 'notification_delivery', 'device_telemetry', 'field_lifecycle', 'weather_observations',
                   'decision_execution_requests', 'decision_learning_runs', 'recommendation_outcomes')
 ORDER BY relname;
SELECT 'fact: transactions open longer than 15 s: ' || count(*) FROM pg_stat_activity
 WHERE datname = current_database() AND xact_start < now() - interval '15 seconds' AND pid <> pg_backend_pid();
ROLLBACK;
