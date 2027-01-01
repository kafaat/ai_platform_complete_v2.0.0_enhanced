"""Lab release checks shared between available stock and ledger consumption."""

LAB_STORAGE_DIGEST_SQL = "encode(sha256(convert_to(storage_ref, 'UTF8')), 'hex')"


def current_lab_release_sql(*, lock: bool = False) -> str:
    """Test batch b against its latest report. Legacy reports only recorded ID and version.

    During consumption, lock the document after the batch, in the same order as release.
    """
    return f"""(b.lab_reports = '[]'::jsonb OR EXISTS (
        SELECT 1 FROM documents d
        WHERE d.tenant_id = b.tenant_id AND d.category = 'lab_result' AND d.field_id IS NULL
          AND d.doc_id = b.lab_reports -> -1 -> 'evidence' ->> 'doc_id'
          AND d.version::text = b.lab_reports -> -1 -> 'evidence' ->> 'version'
          AND b.lab_reports -> -1 -> 'evidence' ->> 'result' = 'pass'
          AND d.storage_ref ~ '[^[:space:]]'
          AND (b.lab_reports -> -1 ->> 'storage_digest' IS NULL
               OR b.lab_reports -> -1 ->> 'storage_digest' = {LAB_STORAGE_DIGEST_SQL})
        {"FOR SHARE" if lock else ""}
    ))"""
