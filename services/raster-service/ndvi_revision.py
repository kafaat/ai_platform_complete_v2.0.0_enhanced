"""One audited supersession edge; content digests have no chronological ordering.

Keep earlier rows addressable by asset ID. Do not mark historical images stale,
rewrite their provenance, or supersede other sources, scenes, or field geometries.
"""

from __future__ import annotations

PREFIX = "cdse-evalscript-sha256:"
LEGACY_NATIVE = PREFIX + "84c00a126afeca98ce81397ace61e2799217065d9f498c2aee2dcc968a83abe2"
SIGNED_NATIVE = PREFIX + "a2063d674a84d174a4d52d311989930e4d3a3116e64987722e5a871caf2976e0"


class NoReadyNativeAsset(LookupError):
    """The database answered successfully and found no eligible durable product."""


def is_native_layer(layer):
    return bool(
        layer
        and layer.get("index") == "ndvi"
        and layer.get("algorithm_version") in (LEGACY_NATIVE, SIGNED_NATIVE)
    )


def signed_receipt_sql(alias: str) -> str:
    """Trusted SQL aliases only. NULL evidence is never proof of a replacement."""
    if alias not in {"a", "successor"}:
        raise ValueError("unexpected raster table alias")
    q = f"{alias}.provenance #> '{{stats,cdse_native_qa}}'"
    return f"""COALESCE((
        {alias}.asset_status = 'ready' AND {alias}.valid_pixel_ratio > 0
        AND {alias}.algorithm_version = '{SIGNED_NATIVE}'
        AND {alias}.provenance ->> 'provider' = 'cdse'
        AND {alias}.provenance #> '{{stats,cloud_mask_applied}}' = 'true'::jsonb
        AND COALESCE({alias}.provenance #>> '{{observation_payload,field_id}}', {alias}.field_id) = {alias}.field_id
        AND {alias}.cog_uri <> '' AND {alias}.provenance ->> 'current_cog_uri' = {alias}.cog_uri
        AND {alias}.scene_id ~ '^cdse:sh:[0-9]+$'
        AND ({q}) ->> 'scene_id' = {alias}.scene_id
        AND ({q}) ->> 'algorithm_version' = {alias}.algorithm_version
        AND ({q}) ->> 'qa_mask_version' = {alias}.qa_mask_version
        AND {alias}.qa_mask_version IN ('cdse-native-scl-datamask/2', 'cdse-native-scl-datamask/3')
        AND left(({q}) ->> 'acquisition_datetime', 10) = {alias}.acquisition_date::text
        AND ({q}) ->> 'acquisition_datetime' ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]+)?(Z|[+]00:00)$'
        AND ({q}) ->> 'input_checksum' ~ '^[0-9a-f]{{64}}$'
        AND ({q}) ->> 'request_sha256' ~ '^[0-9a-f]{{64}}$'
        AND ({q}) ->> 'native_valid_pixels' ~ '^[1-9][0-9]*$'
    ), FALSE)"""


def serveable_sql(*, pinned: bool = False, exclude_missing: bool = False) -> str:
    # All interpolated identifiers and values below are fixed in this module.
    # An explicit ID keeps the audit path to the old, still-ready, original asset.
    binding = "($5::bigint IS NOT NULL) OR " if pinned else ""
    exclude = "AND a.cog_uri <> $6::text" if exclude_missing else ""
    other = "AND successor.cog_uri <> $6::text" if exclude_missing else ""
    return f"""(a.index_name <> 'ndvi' OR (
        COALESCE(a.provenance #>> '{{observation_payload,field_id}}', a.field_id) = a.field_id
        {exclude}
        AND (a.algorithm_version IS DISTINCT FROM '{SIGNED_NATIVE}' OR {signed_receipt_sql("a")})
        AND ({binding}a.algorithm_version IS DISTINCT FROM '{LEGACY_NATIVE}' OR NOT EXISTS (
            SELECT 1 FROM raster_assets successor
            WHERE successor.tenant_id = a.tenant_id AND successor.field_id = a.field_id
              AND successor.index_name = a.index_name AND successor.scene_id = a.scene_id
              AND successor.acquisition_date = a.acquisition_date
              AND successor.geometry_revision IS NOT DISTINCT FROM a.geometry_revision
              AND successor.field_geometry_hash IS NOT DISTINCT FROM a.field_geometry_hash
              AND (a.field_geometry_hash IS NOT NULL OR a.geometry_revision IS NOT NULL)
              {other}
              AND {signed_receipt_sql("successor")}
        ))
    ))"""


def scope(layer):
    """Same field and date are already enforced by the caller; missing AOI is not proof."""
    geom, revision = layer.get("field_geometry_hash"), layer.get("geometry_revision")
    if not layer.get("scene_id") or (geom is None and revision is None):
        return None
    return layer["scene_id"], geom, revision
