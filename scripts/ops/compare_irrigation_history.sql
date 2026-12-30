-- Run inside the operator's read-only transaction with app.current_tenant set.
-- No row means no tenant context. No write, no promotion, no asset identifiers.
WITH scope AS (
  SELECT NULLIF(current_setting('app.current_tenant',true),'')::uuid AS tenant_id
), graphs AS (
  SELECT g.* FROM canonical_irrigation_capability_graphs g JOIN scope USING (tenant_id)
), differences AS (
  SELECT g.capability_id, g.payload->>'capability_digest' IS DISTINCT FROM
           g.capability_digest::text AS digest_mismatch,
         (SELECT count(*) FROM irrigation_capability_graph_nodes n
           WHERE (n.tenant_id,n.capability_id)=(g.tenant_id,g.capability_id)) AS nodes,
         (SELECT count(*) FROM irrigation_capability_graph_edges e
           WHERE (e.tenant_id,e.capability_id)=(g.tenant_id,g.capability_id)) AS edges
  FROM graphs g
), prior AS (
  SELECT c.* FROM irrigation_commissioning_certifications c JOIN scope USING (tenant_id)
), recent AS (
  SELECT c.* FROM irrigation_commissioning_certificates_v2 c JOIN scope USING (tenant_id)
)
SELECT (SELECT count(*) FROM graphs) AS graphs,
       (SELECT count(*) FROM differences WHERE digest_mismatch) AS payload_mismatches,
       (SELECT count(*) FROM differences WHERE nodes=0 AND edges=0) AS graph_only,
       (SELECT count(*) FROM differences WHERE nodes<>6 AND nodes+edges>0) AS incomplete_nodes,
       (SELECT coalesce(sum(nodes),0) FROM differences) AS nodes,
       (SELECT coalesce(sum(edges),0) FROM differences) AS edges,
       (SELECT count(*) FROM prior) AS prior_certificates,
       (SELECT count(*) FROM recent) AS v2_certificates,
       (SELECT count(*) FROM prior p WHERE NOT EXISTS (
          SELECT 1 FROM recent r
          WHERE (r.tenant_id,r.field_id,r.season_id,r.machine_id,r.capability_graph_digest)
              = (p.tenant_id,p.field_id::text,p.season_id::text,p.machine_id::text,p.irrigation_capability_digest)
        )) AS prior_without_matching_v2,
       (SELECT count(*) FROM recent r WHERE NOT EXISTS (
          SELECT 1 FROM graphs g
          WHERE (g.tenant_id,g.field_id,g.season_id,g.machine_id::text,g.capability_digest)
              = (r.tenant_id,r.field_id,r.season_id,r.machine_id,r.capability_graph_digest)
        )) AS v2_without_matching_graph
FROM scope WHERE tenant_id IS NOT NULL;
