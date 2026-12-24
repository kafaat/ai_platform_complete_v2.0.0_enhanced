-- The water-ledger route's write as main 97817335 had it, before past days were carried
-- (LEDGER_UPSERT_SQL of services/sahool-platform/api/water_ledger_compute.py, line breaks added).
INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm,  irrigation_mm, soil_moisture_pct, depletion_mm, deficit_mm,  stage, decision, confidence, created_by, irrigation_reported_by, created_at, updated_at)
VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,  $13, $14, $15, $16, now(), now())
ON CONFLICT (field_id, ledger_date) DO UPDATE SET
  et0_mm = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN EXCLUDED.et0_mm ELSE water_ledger.et0_mm END,
  kc = CASE WHEN 'kc' = ANY($17::text[]) THEN EXCLUDED.kc ELSE water_ledger.kc END,
  etc_mm = CASE WHEN 'etc_mm' = ANY($17::text[]) THEN EXCLUDED.etc_mm ELSE water_ledger.etc_mm END,
  rain_mm = CASE WHEN 'rain_mm' = ANY($17::text[]) THEN EXCLUDED.rain_mm ELSE water_ledger.rain_mm END,
  irrigation_mm = CASE WHEN 'irrigation_mm' = ANY($17::text[]) THEN EXCLUDED.irrigation_mm ELSE water_ledger.irrigation_mm END,
  soil_moisture_pct = CASE WHEN 'soil_moisture_pct' = ANY($17::text[]) THEN EXCLUDED.soil_moisture_pct ELSE water_ledger.soil_moisture_pct END,
  depletion_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN EXCLUDED.depletion_mm ELSE water_ledger.depletion_mm END,
  deficit_mm = CASE WHEN 'deficit_mm' = ANY($17::text[]) THEN EXCLUDED.deficit_mm ELSE water_ledger.deficit_mm END,
  stage = CASE WHEN 'stage' = ANY($17::text[]) THEN EXCLUDED.stage ELSE water_ledger.stage END,
  decision = CASE WHEN 'decision' = ANY($17::text[]) THEN EXCLUDED.decision ELSE water_ledger.decision END,
  confidence = CASE WHEN 'confidence' = ANY($17::text[]) THEN EXCLUDED.confidence ELSE water_ledger.confidence END,
  et0_method = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.et0_method END,
  et0_quality = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.et0_quality END,
  weather_snapshot_id = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.weather_snapshot_id END,
  rain_source = CASE WHEN 'rain_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.rain_source END,
  rain_provenance = CASE WHEN 'rain_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.rain_provenance END,
  taw_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.taw_mm END,
  raw_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.raw_mm END,
  created_by = CASE WHEN $16::text IS NULL AND (water_ledger.created_by = $18 AND water_ledger.decision IS NULL) THEN $19 ELSE water_ledger.created_by END,
  irrigation_reported_by = CASE WHEN $16::text IS NOT NULL AND water_ledger.created_by = $18 THEN $16 WHEN $16::text IS NOT NULL THEN water_ledger.irrigation_reported_by WHEN (water_ledger.created_by = $18 AND water_ledger.decision IS NULL) THEN NULL WHEN 'irrigation_mm' = ANY($17::text[]) AND water_ledger.created_by = $18 THEN CASE WHEN EXCLUDED.irrigation_mm IS NULL THEN NULL ELSE $19 END ELSE water_ledger.irrigation_reported_by END,
  irrigation_source = CASE WHEN 'irrigation_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.irrigation_source END, updated_at = now()
