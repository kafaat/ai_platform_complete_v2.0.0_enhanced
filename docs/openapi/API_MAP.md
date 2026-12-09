# خريطة واجهات SAHOOL (فهرس مسارات ساكن)

> **لقطة تاريخيّة (2026-09-30، `c1044010b`) — ليست الجرد الحاليّ.** الجرد الحاليّ:
> `route_inventory.generated.json` في جذر المستودع. انظر `docs/openapi/README.md`.

مُولّد آليّاً بفحص `@app.route` في كلّ خدمة (offline). للمواصفات الكاملة
(schemas/parameters/responses) شغّل `export_openapi.py` في بيئتك.
**الإجمالي: 123 مسار مباشر · 14 خدمة FastAPI**


## actuator-service — 5 مسار
- `GET /commands`
- `GET /health`
- `GET /healthz`
- `GET /readyz`
- `POST /command`

## agriai-engine — 5 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `POST /v1/recommend`

## auth — 16 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `GET /v1/auth/me`
- `GET /v1/auth/users`
- `GET /v1/auth/verify`
- `PATCH /v1/auth/users/{user_id}/deactivate`
- `PATCH /v1/auth/users/{user_id}/role`
- `POST /v1/auth/change-password`
- `POST /v1/auth/login`
- `POST /v1/auth/logout`
- `POST /v1/auth/password-reset/confirm`
- `POST /v1/auth/password-reset/request`
- `POST /v1/auth/refresh`
- `POST /v1/auth/register`

## edge-inference — 5 مسار
- `GET /healthz`
- `GET /readyz`
- `POST /v1/inference/pest-detect`
- `POST /v1/inference/yield-estimate`
- `POST /v1/sync/trigger`

## guardrails-engine — 7 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `GET /workflow/{workflow_id}`
- `POST /approve/{workflow_id}`
- `POST /validate`

## local-ai-rag — 5 مسار
- `GET /health`
- `GET /healthz`
- `GET /readyz`
- `POST /ingest`
- `POST /query`

## odoo-bridge — 10 مسار
- `GET /health`
- `GET /healthz`
- `GET /readyz`
- `GET /v1/config`
- `GET /v1/erp/provider`
- `GET /v1/logs`
- `GET /v1/products`
- `GET /v1/suppliers`
- `POST /v1/sync`
- `POST /v1/webhook/odoo`

## raster-service — 31 مسار
- `GET /v1/cog/validate`
- `GET /healthz`
- `GET /v1/imagery/best`
- `GET /v1/imagery/dem`
- `GET /v1/imagery/search/landsat`
- `GET /v1/imagery/search/radar`
- `GET /v1/imagery/search/recent`
- `GET /v1/imagery/search/season`
- `GET /v1/imagery/timeseries`
- `GET /v1/info/{layer_id}`
- `GET /v1/jobs/{job_id}`
- `GET /v1/jobs/{job_id}/result`
- `GET /v1/layers/{layer_id}/tilejson`
- `GET /metrics`
- `GET /v1/offline/packs`
- `GET /v1/offline/packs/{pack_name}`
- `GET /readyz`
- `GET /v1/storage/stats`
- `GET /v1/tiles/{layer_id}/{z}/{x}/{y}.png`
- `POST /v1/imagery/search`
- `POST /v1/imagery/timeseries/analyze`
- `POST /v1/imagery/timeseries/parallel`
- `POST /v1/process`
- `POST /v1/process/batch`
- `POST /v1/salinity/calibrate`
- `POST /v1/salinity/classify`
- `POST /v1/storage/cleanup`
- `POST /v1/terrain/slope`
- `POST /v1/upload/drone`
- `POST /v1/upload/raster`
- `POST /v1/zones/classify`

## soil-service — 6 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `GET /v1/soil/readings/{field_id}`
- `POST /v1/soil/ingest`

## supervisor-agent — 8 مسار
- `GET /agent/actuator-audit`
- `GET /agent/journal/{invocation_id}`
- `GET /agent/tools`
- `GET /health`
- `GET /healthz`
- `GET /readyz`
- `POST /agent/optimize`
- `POST /agent/query`

## tts-service — 7 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `GET /tts/voices`
- `POST /tts/stream`
- `POST /tts/synthesize`

## vegetation-analysis-service — 6 مسار
- `GET /health`
- `GET /healthz`
- `GET /metrics`
- `GET /readyz`
- `GET /v1/analyze`
- `GET /v1/timeseries/{field_id}`

## video-processor — 8 مسار
- `GET /health`
- `GET /healthz`
- `GET /readyz`
- `DELETE /v1/streams/{stream_id}`
- `GET /v1/streams`
- `GET /v1/streams/{stream_id}`
- `POST /v1/streams`
- `POST /v1/streams/{stream_id}/snapshot`

## weather-service — 4 مسار
- `GET /`
- `GET /healthz`
- `GET /readyz`
- `GET /weather/{path:path}`
