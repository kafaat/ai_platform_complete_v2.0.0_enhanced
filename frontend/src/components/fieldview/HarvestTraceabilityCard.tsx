import { useState } from 'react';
import { useAuthSessionQueryIdentity } from '../../hooks/useAuth';
import { PackageCheck, Link2, ClipboardList } from 'lucide-react';
import { useHarvestLots, useLotTraceability, useFieldInputTraceability } from '../../hooks/useApi';
import {
  chainStatusLabel,
  inputLedgerFacts,
  summarizeLots,
  EVENT_TYPE_AR,
} from '../../lib/fieldHarvestTraceability';
import { T } from '../ds';
import { canManage } from '../../lib/permissions';
import HarvestEntry from './HarvestEntry';

interface Props {
  fieldId?: string | null;
  seasonId?: string | null;
  enabled?: boolean;
}

/** تتبّع الحصاد والمدخلات: دفعات الحقل + سلسلة الحيازة (append-only، معيار اكتمال
 *  الخادم: حصاد ⇒ سوق) + دفتر مدخلات الإنتاج بتغطية كلفة مُعلَنة. صدق: «—» للمجهول،
 *  والكمّيّات المجموعة معروفة فقط. */
export default function HarvestTraceabilityCard({ fieldId, seasonId, enabled = true }: Props) {
  const identity = useAuthSessionQueryIdentity();
  if (!enabled || !fieldId || !identity) return null;
  // A new field, season or authenticated session must start with no selected lot.
  const auth = canManage(identity[2] ?? undefined) ? JSON.stringify([identity[0], String(identity[1])]) : null;
  return <ScopedHarvestTraceabilityCard key={JSON.stringify([identity, fieldId, seasonId ?? null])}
    fieldId={fieldId} seasonId={seasonId} auth={auth} />;
}

function ScopedHarvestTraceabilityCard({ fieldId, seasonId, auth }: { fieldId: string; seasonId?: string | null; auth: string | null }) {
  const lotsQ = useHarvestLots(fieldId, true, seasonId);
  const ledgerQ = useFieldInputTraceability(fieldId, seasonId ?? null);
  const [selectedLotId, setLotId] = useState<string | null>(null);
  // Only current, owner-listed lots may drive the custody request or its display.
  const lotsUnavailable = lotsQ.isError || lotsQ.isPlaceholderData || !Array.isArray(lotsQ.data)
    || !lotsQ.data.every(l => l.field_id === fieldId && (seasonId == null || l.season_id === seasonId));
  const lots = lotsUnavailable ? [] : lotsQ.data ?? [];
  const lotId = selectedLotId && lots.some(l => l.harvest_lot_id === selectedLotId) ? selectedLotId : null;
  const traceQ = useLotTraceability(lotId);
  const trace = !traceQ.isError && !traceQ.isPlaceholderData && lotId
    && traceQ.data?.harvest_lot.harvest_lot_id === lotId
    && traceQ.data.harvest_lot.field_id === fieldId
    && (seasonId == null || traceQ.data.harvest_lot.season_id === seasonId)
    && (traceQ.data.origin.field_id == null || traceQ.data.origin.field_id === fieldId)
    ? traceQ.data : undefined;
  const overview = summarizeLots(lots);
  // The owner echoes field_id and season_id for both populated and empty ledgers.
  // Never present a cached/error/placeholder response as current seasonal evidence.
  const ledger = !ledgerQ.isError && !ledgerQ.isPlaceholderData
    && ledgerQ.data?.field_id === fieldId
    && (ledgerQ.data.season_id ?? null) === (seasonId ?? null)
    ? ledgerQ.data : undefined;
  const ledgerFacts = inputLedgerFacts(ledger);
  const ledgerUnavailable = ledgerQ.isError || ledgerQ.isPlaceholderData
    || (ledgerQ.data != null && !ledger);
  const chain = trace?.chain ?? null;
  const lastEvents = trace?.custody_chain?.slice(-3) ?? [];

  return (
    <section className="mb-3 rounded-2xl border p-3" style={{ borderColor: T.line, background: 'rgba(2,6,23,.35)' }} data-testid="harvest-traceability" aria-label="تتبّع الحصاد">
      <div className="flex items-center justify-between gap-2 mb-2">
        <span className="inline-flex items-center gap-2 text-sm font-bold" style={{ color: T.ink }}>
          <PackageCheck className="w-4 h-4 text-emerald-300" aria-hidden="true" /> {seasonId == null ? 'تتبّع حصاد الحقل' : 'تتبّع حصاد الموسم'} (أحدث 100 دفعة، مزرعة ⇒ سوق)
        </span>
        {overview.count > 0 && (
          <span className="text-[11px]" style={{ color: T.muted }}>
            {overview.count} دفعة ضمن الصفحة{overview.knownQuantityKg != null ? ` · ~${Math.round(overview.knownQuantityKg).toLocaleString('en-US')} كغ` : ''}
          </span>
        )}
      </div>

      {auth && <HarvestEntry fieldId={fieldId} seasonId={seasonId} auth={auth} />}

      {lotsQ.isLoading ? (
        <div className="text-[11px]" style={{ color: T.faint }}>جارٍ قراءة دفعات الحصاد…</div>
      ) : lotsUnavailable ? (
        <p role="status" className="text-[11px] text-amber-300">دليل دفعات الحصاد غير متاح للنطاق الحالي.</p>
      ) : lots.length === 0 ? (
        <div className="text-[11px]" style={{ color: T.muted }}>لا دفعات حصاد مسجّلة للنطاق الحالي.</div>
      ) : (
        <div className="flex flex-col gap-2">
          {/* دفعات الحقل */}
          <div className="flex flex-wrap gap-1.5">
            {lots.slice(0, 6).map((l) => (
              <button
                key={l.harvest_lot_id}
                type="button"
                onClick={() => setLotId(lotId === l.harvest_lot_id ? null : l.harvest_lot_id)}
                className="text-[10px] px-2 py-0.5 rounded-full font-semibold"
                style={{
                  border: `1px solid ${lotId === l.harvest_lot_id ? '#14532d' : T.line}`,
                  color: lotId === l.harvest_lot_id ? '#86efac' : T.muted,
                  background: lotId === l.harvest_lot_id ? 'rgba(20,83,45,.25)' : 'rgba(15,23,42,.45)',
                }}
              >
                {l.harvest_date ?? '—'} · {l.crop ?? '—'}
                {l.quantity_kg != null ? ` · ${Math.round(l.quantity_kg)} كغ` : ''}
              </button>
            ))}
            {lots.length > 6 && <span className="text-[10px]" style={{ color: T.faint }}>+{lots.length - 6}</span>}
          </div>

          {/* سلسلة الحيازة للدفعة المختارة */}
          {lotId && trace && (
            <div className="flex flex-col gap-1 rounded-xl border p-2" style={{ borderColor: T.line, background: 'rgba(15,23,42,.35)' }}>
              <div className="flex items-center gap-1.5 text-[11px]" style={{ color: chain?.complete ? '#86efac' : '#fdba74' }}>
                <Link2 className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                <span className="font-bold">{chainStatusLabel(chain)}</span>
                {chain && <span style={{ color: T.faint }}>· {chain.event_count} حدثاً</span>}
              </div>
              {lastEvents.length > 0 && (
                <div className="text-[11px] leading-5" style={{ color: T.muted }}>
                  {lastEvents.map((e) => `${(e.occurred_at ?? '').slice(0, 10)} ${EVENT_TYPE_AR[e.event_type] ?? e.event_type}${e.location_name ? ` (${e.location_name})` : ''}`).join(' ← ')}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* دفتر مدخلات الإنتاج (بذرة ⇒ حصاد) */}
      {ledgerFacts.length > 0 && (
        <div className="mt-2 flex flex-col gap-1">
          <span className="inline-flex items-center gap-1.5 text-[11px] font-bold" style={{ color: T.ink }}>
            <ClipboardList className="w-3.5 h-3.5 text-sky-300" aria-hidden="true" /> دفتر المدخلات
          </span>
          <div className="flex flex-wrap gap-1.5">
            {ledgerFacts.map((f) => (
              <span key={f.label} className="text-[11px] px-2 py-0.5 rounded-full" style={{ border: `1px solid ${T.line}`, color: T.ink }}>
                <span style={{ color: T.faint }}>{f.label}:</span> {f.value}
              </span>
            ))}
          </div>
        </div>
      )}
      {ledgerUnavailable && (
        <p role="status" className="mt-2 text-[10px] text-amber-300">دليل دفتر المدخلات غير متاح للنطاق الحالي.</p>
      )}
      {ledger?.state === 'no_inputs' && (
        <div className="mt-2 text-[10px]" style={{ color: T.faint }}>{ledger.reason_ar ?? 'لا مدخلات مسجّلة بعد.'}</div>
      )}
    </section>
  );
}
