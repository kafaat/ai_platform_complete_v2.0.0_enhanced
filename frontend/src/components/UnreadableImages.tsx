/** The days whose image exists and cannot be read: a gap in the series, not a day without imagery. */
const SHOWN = 5;

export default function UnreadableImages({ dates }: { dates: unknown }) {
  const days = Array.from(new Set((Array.isArray(dates) ? dates : [])
    .filter((d): d is string => typeof d === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(d))))
    .sort();
  if (days.length === 0) return null;
  const rest = days.length - SHOWN;
  return (
    <p data-testid="unreadable-images" role="note" className="text-[11px] text-ops-warning mt-2">
      صور تعذّرت قراءتها، وقيمها ليست في السلسلة: {days.slice(-SHOWN).join('، ')}
      {rest > 0 ? ` و${rest} غيرها أقدم` : ''}
    </p>
  );
}
