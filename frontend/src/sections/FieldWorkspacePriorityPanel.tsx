import { useFieldPriorityQueue } from '../hooks/useFieldPriorityQueue';
import { ListChecks } from 'lucide-react';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { DegradedState } from '../components/product/DegradedState';

function apiStatus(error: unknown): number | undefined {
  return (error as { response?: { status?: number } } | null | undefined)?.response?.status;
}

function PriorityState({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const status = apiStatus(error);
  if (status === 502 || status === 503 || status === 504) {
    return <DegradedState title="أولوية الحقل تعمل في وضع متدهور" detail="مصدر ترتيب الأولويات غير متاح. لا يتم ترتيب عناصر مصطنعة." onRetry={onRetry} />;
  }
  if (status === 404) return <EmptyState title="أولوية الحقل غير مربوطة بعد" hint="endpoint غير متاح في هذه البيئة." />;
  if (status === 401 || status === 403) return <ErrorState title="لا تملك صلاحية عرض أولوية الحقل" />;
  return <ErrorState title="تعذّر تحميل أولوية الحقل" detail="لم يتم عرض أولويات بديلة غير موثقة." onRetry={onRetry} />;
}

export default function FieldWorkspacePriorityPanel({ fieldId }: { fieldId: string }) {
  const { query, enabled } = useFieldPriorityQueue(fieldId);
  const current = enabled && !query.isError && !query.isPlaceholderData ? query.data : undefined;
  // Only a transient failure fetching the next page can retain confirmed rows.
  // Never fall back to an earlier field, revoked access, or an unconfirmed page.
  const failedPage = enabled && !query.isPlaceholderData && query.isFetchNextPageError
    && [502, 503, 504].includes(apiStatus(query.error) ?? 0) && !!query.data;
  const retained = failedPage ? query.data : undefined;
  const data = query.isPaused ? undefined : current ?? retained;

  return (
    <section className="rounded-2xl border border-slate-800 bg-slate-950/70 p-5" dir="rtl" aria-label="أولوية الحقل">
      <div className="mb-4 flex items-center gap-2">
        <ListChecks className="h-5 w-5 text-emerald-300" aria-hidden="true" />
        <h2 className="text-base font-bold text-slate-100">أولوية الحقل</h2>
        {data && <span className="text-xs text-slate-400">العناصر المعروضة {data.items.length}</span>}
      </div>

      {!enabled && <EmptyState title="أولوية الحقل غير متاحة" hint="تحقّق من الجلسة والحقل المحدد." />}
      {query.isLoading && <LoadingState message="جارٍ تحميل أولوية الحقل…" />}
      {enabled && query.isPaused && <p role="status">الاتصال متوقف. ستُحدّث أولويات الحقل عند عودته.</p>}
      {enabled && query.isError && !query.isPaused && !failedPage && <PriorityState error={query.error} onRetry={() => query.refetch()} />}
      {data && (
        <div className="space-y-3">
          {data.degraded && <DegradedState title="أولوية الحقل متدهورة" detail={data.warning_ar ?? 'الخادم أعاد حالة متدهورة.'} />}
          {data.items?.length ? (
            <ol className="space-y-2">
              {data.items.map((item) => (
                <li key={item.type + ':' + item.id} data-priority-id={item.id} className="rounded-xl border border-slate-800 bg-slate-950/50 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="text-sm font-semibold text-slate-100">{item.title_ar}</p>
                    {item.severity && <span className="rounded-full border border-slate-700 px-2 py-0.5 text-[11px] text-slate-400">{item.severity}</span>}
                  </div>
                  {item.reasons?.length ? <p className="mt-1 text-xs text-slate-400">{item.reasons.join(' · ')}</p> : null}
                </li>
              ))}
            </ol>
          ) : data.degraded ? null : (
            <EmptyState title="لا توجد أولويات محفوظة" hint="لا يتم إنشاء قائمة أولويات وهمية داخل مساحة العمل." />
          )}
          {failedPage && <p role="alert">تعذّر تحميل المزيد. تظهر فقط الأولويات التي جُلبت سابقًا.</p>}
          {query.hasNextPage && (
            <button type="button" className="rounded-xl border px-4 py-2 text-sm text-slate-100"
              disabled={query.isFetching} onClick={() => void query.fetchNextPage({ cancelRefetch: false })}>
              {query.isFetchingNextPage ? 'جارٍ تحميل الأولويات…' : failedPage ? 'إعادة تحميل الصفحة التالية' : 'عرض المزيد من الأولويات'}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
