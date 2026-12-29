"""RAG owns the metadata receipt. This does not admit a document into search."""


from shared.owner_calls import owner_db


async def register(
    conn,
    *,
    tenant: str,
    doc_id: str,
    category: str,
    field_id: str | None,
    title: str,
    storage_ref: str,
    content_type: str | None,
    size_bytes: int | None,
    uploaded_by: str,
) -> None:
    await owner_db(conn).execute(
        """INSERT INTO documents
            (doc_id, tenant_id, category, field_id, title, storage_ref,
             content_type, size_bytes, uploaded_by)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9)""",
        doc_id,
        tenant,
        category,
        field_id,
        title,
        storage_ref,
        content_type,
        size_bytes,
        uploaded_by,
    )
