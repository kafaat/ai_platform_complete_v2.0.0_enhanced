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
