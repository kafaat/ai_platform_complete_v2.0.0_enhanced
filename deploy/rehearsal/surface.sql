-- What the copy lets happen, one line each: names, types and digests, never a value from a row.
-- Compared before and after the migrations; %ROLE% is the application, %JOBS% the background jobs.
WITH t AS (SELECT c.oid, n.nspname || '.' || c.relname AS name, c.relrowsecurity, c.relforcerowsecurity
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p') AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\_%'
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'))
SELECT format('column %s %s %s', t.name, a.attname, replace(format_type(a.atttypid, a.atttypmod), ' ', '_') || CASE WHEN a.attnotnull THEN '_not_null' ELSE '' END)
  FROM t JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT format('trigger %s %s %s', t.name, g.tgname, md5(pg_get_triggerdef(g.oid) || g.tgenabled::text))
  FROM t JOIN pg_trigger g ON g.tgrelid = t.oid AND NOT g.tgisinternal
UNION ALL
SELECT format('policy %s %s %s', t.name, p.polname, md5(concat_ws('|', p.polcmd, p.polpermissive,
         (SELECT string_agg(coalesce(r.rolname, 'public'), ',' ORDER BY r.rolname) FROM unnest(p.polroles) x LEFT JOIN pg_roles r ON r.oid = x),
         pg_get_expr(p.polqual, p.polrelid), '|', pg_get_expr(p.polwithcheck, p.polrelid))))
  FROM t JOIN pg_policy p ON p.polrelid = t.oid
UNION ALL  -- a function a policy asks decides as much as the policy
SELECT DISTINCT format('policyfunction %s %s', f.oid::regprocedure::text, md5(pg_get_functiondef(f.oid)))
  FROM pg_depend d JOIN pg_proc f ON f.oid = d.refobjid
 WHERE d.classid = 'pg_policy'::regclass AND d.refclassid = 'pg_proc'::regclass AND f.oid >= 16384 AND f.prokind = 'f'
UNION ALL
SELECT format('rowsecurity %s enabled=%s forced=%s', t.name, t.relrowsecurity, t.relforcerowsecurity) FROM t
UNION ALL
SELECT format('right %s %s %s', r.label, t.name, v.p)
  FROM t CROSS JOIN (VALUES ('app', '%ROLE%'), ('jobs', '%JOBS%')) r(label, role)
         CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) v(p)
 WHERE has_table_privilege(r.role, t.oid, v.p)
UNION ALL
SELECT DISTINCT format('right public %s %s', t.name, x.privilege_type)
  FROM t JOIN pg_class c ON c.oid = t.oid CROSS JOIN aclexplode(c.relacl) x WHERE x.grantee = 0
UNION ALL
SELECT format('constraint %s %s %s', t.name, k.conname, md5(pg_get_constraintdef(k.oid)))
  FROM t JOIN pg_constraint k ON k.conrelid = t.oid
UNION ALL
SELECT format('uniqueindex %s %s %s', t.name, i.relname, md5(pg_get_indexdef(i.oid)))
  FROM t JOIN pg_index x ON x.indrelid = t.oid AND x.indisunique JOIN pg_class i ON i.oid = x.indexrelid
UNION ALL
SELECT DISTINCT format('triggerfunction %s %s %s', t.name, g.tgfoid::regprocedure::text, md5(pg_get_functiondef(g.tgfoid)))
  FROM t JOIN pg_trigger g ON g.tgrelid = t.oid AND NOT g.tgisinternal
UNION ALL
SELECT format('default %s %s %s', t.name, a.attname, md5(pg_get_expr(d.adbin, d.adrelid)))
  FROM t JOIN pg_attrdef d ON d.adrelid = t.oid JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.adnum
UNION ALL
SELECT DISTINCT format('columnright %s.%s %s %s', t.name, a.attname,
       CASE WHEN x.grantee = 0 THEN 'public' WHEN pg_get_userbyid(x.grantee)::text = r.role::text THEN r.label ELSE pg_get_userbyid(x.grantee)::text END, x.privilege_type)
  FROM t JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
  CROSS JOIN aclexplode(a.attacl) x
  LEFT JOIN (VALUES ('%ROLE%', 'app'), ('%JOBS%', 'jobs')) r(role, label) ON pg_get_userbyid(x.grantee)::text = r.role::text;
