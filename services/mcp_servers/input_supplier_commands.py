"""Market-owned supplier approval commands using the calling tenant transaction."""


async def review_input_supplier(
    conn,
    tenant,
    actor,
    *,
    supplier_id,
    expected_revision,
    approval_ref,
    approved_from,
    approved_until,
):
    return await conn.fetchval(
        """UPDATE market_suppliers SET input_approval_ref=$4,input_approved_from=$5,
             input_approved_until=$6, input_approved_by=$7,
             input_approval_revision=input_approval_revision+1,updated_at=clock_timestamp()
           WHERE tenant_id=$1::uuid AND supplier_id=$2 AND input_approval_revision=$3
               AND (($4::text IS NOT NULL AND active AND $6::date>=CURRENT_DATE)
                 OR ($4 IS NULL AND input_approval_ref IS NOT NULL))
           RETURNING input_approval_revision""",
        tenant,
        supplier_id,
        expected_revision,
        approval_ref,
        approved_from,
        approved_until,
        actor,
    )


async def lock_input_supplier(conn, tenant, supplier_id):
    return await conn.fetchrow(
        """SELECT active,name,input_approval_ref,input_approved_from,
               input_approved_until,input_approved_by,input_approval_revision,CURRENT_DATE AS checked_on
               FROM market_suppliers WHERE tenant_id=$1::uuid AND supplier_id=$2 FOR SHARE""",
        tenant,
        supplier_id,
    )


async def lock_matching_input_product(conn, tenant, product_id, category, name):
    """Bind the import to the active market record until its tenant transaction ends."""
    return await conn.fetchval(
        """SELECT 1 FROM market_products
                       WHERE tenant_id=$1::uuid AND product_id=$2::uuid AND active
                         AND category=$3 AND btrim($4::text) <> ''
                         AND lower(btrim($4::text)) IN
                           (lower(btrim(product_name)), lower(btrim(product_name_ar)))
                       FOR SHARE""",
        tenant,
        product_id,
        category,
        name,
    )


async def input_supplier_exists(conn, tenant, supplier_id):
    """Read within the caller's repeatable read snapshot, without a row lock."""
    return await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM market_suppliers
                          WHERE tenant_id=$1::uuid AND supplier_id=$2::uuid)""",
        tenant,
        supplier_id,
    )


async def commercial_identity(conn, tenant: str, term: str) -> dict:
    """Resolve SKU, market UUID, Odoo number or either label. Never pick the first alias."""
    rows = await conn.fetch(
        """SELECT product_id, odoo_product_id, sku, category, active
             FROM market_products
            WHERE tenant_id=$1::uuid AND (
                product_id::text=lower($2) OR odoo_product_id::text=$2 OR
                lower(btrim(sku))=lower($2) OR lower(btrim(product_name))=lower($2)
                OR lower(btrim(product_name_ar))=lower($2))
            ORDER BY product_id LIMIT 2""",
        tenant,
        term,
    )
    if not rows:
        return {"status": "unknown"}
    if len(rows) != 1:
        return {"status": "ambiguous"}
    row = rows[0]
    if not row["active"]:
        return {"status": "inactive"}
    return {
        "status": "matched",
        "product_id": str(row["product_id"]),
        "odoo_product_id": row["odoo_product_id"],
        "category": row["category"],
        "sku": row["sku"],
    }
