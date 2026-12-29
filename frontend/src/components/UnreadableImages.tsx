/** The days whose image exists and cannot be read: a gap in the series, not a day without imagery. */
const SHOWN = 5;

/** ``dates``: the lists of every series beside the note, since either one may be the drawn one. */
export default function UnreadableImages({ dates }: { dates: unknown }) {
  const named = (Array.isArray(dates) ? dates.flat() : [])
    .filter((d): d is string => typeof d === 'string' && d !== '');
  const days = [...new Set(named)].sort();
  if (days.length === 0) return null;
  const rest = days.length - SHOWN;
  return (
    <p data-testid="unreadable-images" role="note" className="text-[11px] text-ops-warning mt-2">
      صور تعذّرت قراءتها، وقيمها ليست في السلسلة: {days.slice(-SHOWN).join('، ')}
      {rest > 0 ? ` و${rest} غيرها أقدم` : ''}
    </p>
  );
}
