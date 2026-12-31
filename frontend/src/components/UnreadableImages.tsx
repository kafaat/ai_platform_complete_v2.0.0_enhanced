/** The days whose image exists and cannot be read: a gap in the series, not a day without imagery. */
const SHOWN = 5;

/**
 * ``dates``: the lists of every series beside the note, since either one may be the drawn one.
 * ``drawn``: the points of the chart. The two answers have different ages, and a day with a value is
 * no gap; a day on the chart's axis without one still is.
 */
export default function UnreadableImages(
  { dates, drawn = [] }: { dates: unknown; drawn?: readonly { date: string; value?: number | null }[] },
) {
  const valued = new Set(drawn.filter((p) => Number.isFinite(p.value)).map((p) => p.date.slice(0, 10)));
  const named = (Array.isArray(dates) ? dates.flat() : [])
    .filter((d): d is string => typeof d === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(d) && !valued.has(d));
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
