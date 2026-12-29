import { useSearchParams } from 'react-router';
import { useSeasons } from '../hooks/useApi';

export default function ImagerySeasonPicker({ fieldId }: { fieldId: string }) {
  const [params, change] = useSearchParams();
  const seasons = useSeasons(fieldId);
  if (seasons.isError) return <p>تعذر تحميل قائمة المواسم.</p>;
  const rows = seasons.data?.filter(row => row.field_id === fieldId) ?? [];
  const current = params.get('season_id') ?? params.get('seasonId') ?? '';
  return (
    <label className="block text-sm text-slate-300">
      موسم المشاهدات
      <select value={current} className="mx-2 rounded bg-slate-800 p-2"
        onChange={e => {
          const next = new URLSearchParams(params);
          next.delete('seasonId');
          if (e.target.value) next.set('season_id', e.target.value);
          else next.delete('season_id');
          change(next);
        }}>
        <option value="">{seasons.isLoading ? 'جارٍ التحميل…' : rows.length ? 'اختر الموسم' : 'لا توجد مواسم متاحة'}</option>
        {rows.map(row => <option key={row.season_id} value={row.season_id}>
          {row.crops.join('، ')} · {row.sowing_date ?? 'بلا تاريخ بذر'} · {row.season_id}
        </option>)}
      </select>
    </label>
  );
}
