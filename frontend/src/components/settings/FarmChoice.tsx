// اختيار المزرعة في تبويبات الإعدادات. مزرعة واحدة تُختار وحدها.
import { useState, type ReactNode } from 'react';
import { Loader2 } from 'lucide-react';
import { T } from '../ds/tokens';
import { useFarms } from '../../hooks/useApi';

export const inputStyle: React.CSSProperties = {
  background: T.card, border: `1px solid ${T.line}`, color: T.ink, outline: 'none',
};

export default function FarmChoice({ children }: { children: (farmId: string) => ReactNode }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  if (farms.isError && !farms.data) return <p role="alert" style={{ color: T.danger }}>تعذّر جلب المزارع</p>;
  if (!farms.data) return <Loader2 aria-label="جارٍ التحميل" className="w-5 h-5 animate-spin" style={{ color: T.green }} />;
  if (farms.data.length === 0) return <p style={{ color: T.muted }}>لا مزارع مسجّلة.</p>;

  const farmId = chosen || (farms.data.length === 1 ? farms.data[0].farm_id : '');
  return (
    <>
      <label className="block" style={{ fontSize: 13, color: T.ink }}>
        المزرعة
        <select value={farmId} onChange={(e) => setChosen(e.target.value)} className="w-full px-3 py-2 rounded-lg text-sm" style={inputStyle}>
          <option value="">اختر المزرعة</option>
          {farms.data.map((farm) => <option key={farm.farm_id} value={farm.farm_id}>{farm.name}</option>)}
        </select>
      </label>
      {farmId && children(farmId)}
    </>
  );
}
