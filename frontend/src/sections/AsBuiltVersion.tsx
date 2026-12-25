import { COMPARED, QUANTITY, RESULT, refused, shown, when, type AsBuilt } from '../lib/farmAssets';

/** A read that failed, why when the service said it, and the way to ask again. What failed is always
 *  named: beside a form, a refusal alone reads as that of the save. */
export function ReadFailed({ query, children }: {
  query: { error: unknown; isFetching: boolean; refetch: () => unknown }; children: string;
}) {
  return <p role="alert">{[children.replace(/\.$/, ''), refused(query.error)].filter(Boolean).join('. ')} <button type="button" className="underline"
    disabled={query.isFetching} onClick={() => void query.refetch()}>إعادة الجلب</button></p>;
}

export function Quantity({ name, unit }: { name: string; unit?: string | null }) {
  if (name === 'geometry') return <>الموقع</>;
  const known = QUANTITY[name];
  return known ? <>{known[0]} ({known[1]})</> : <><code dir="ltr" className="break-all">{name}</code>{unit && <> ({unit})</>}</>;
}

export function AsBuiltVersion({ version }: { version: AsBuilt }) {
  const { design_comparison: found } = version;
  return <div className="space-y-1">
    <p><strong>{RESULT[found.result] ?? 'نتيجة المقارنة غير معروفة.'}</strong> قورن {found.compared} من {found.measured} كميات قيست.</p>
    {version.newer_design_exists && <p role="status">سُجّل تصميم أحدث بعد هذه المقارنة.</p>}
    {version.design_relation === 'not_checkable' && <p role="status">لا سجل يثبت أن التصميم لحقل هذا الأصل.</p>}
    <div className="overflow-x-auto"><table className="text-right">
      <caption className="text-right">النسخة {version.version} · {when(version.recorded_at)} · سجّلها {version.recorded_by}</caption>
      <thead><tr>{['الكمية', 'التصميم', 'المركّب', 'النتيجة'].map(h => <th key={h} scope="col" className="px-1 sm:px-2">{h}</th>)}</tr></thead>
      <tbody>{version.comparison.map(row => <tr key={row.key} className="align-top">
        <th scope="row" className="px-1 font-normal sm:px-2"><Quantity name={row.key} unit={version.measurements[row.key]?.unit} /></th>
        <td className="px-1 sm:px-2" dir="ltr">{row.key === 'geometry' ? '' : shown(row.design)}</td>
        <td className="px-1 sm:px-2" dir="ltr">{row.key === 'geometry' ? '' : shown(row.as_built)}</td>
        <td className="px-1 sm:px-2">{COMPARED[row.status] ?? row.status}
          {row.difference !== undefined && <> · الفرق <span dir="ltr">{shown(row.difference)}</span>
            {row.difference_pct != null && <> (<span dir="ltr">{row.difference_pct.toFixed(1)}%</span>)</>}</>}
          {row.offset_m !== undefined && <> · يبعد {shown(row.offset_m)} م عن الموقع المسجل</>}</td>
      </tr>)}</tbody></table></div>
    {version.difference_reason && <p>سبب الاختلاف: {version.difference_reason}</p>}
  </div>;
}
