import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import FieldEconomicsCard from './FieldEconomicsCard';

const card = (mm: number | null, scope = 'tenant-a:field-a:season-a') =>
  <FieldEconomicsCard key={scope} areaHa={50} currency="USD" irrigationMm={mm} />;

function edit(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
const irrigation = () => screen.getByLabelText('تكلفة الريّ (USD)') as HTMLInputElement;

function setup() {
  const view = render(card(120));
  fireEvent.click(screen.getByRole('button', { name: /تكلفة وربحيّة الحقل/ }));
  edit('سعر المتر المكعّب (USD)', '0.5');
  fireEvent.click(screen.getByRole('button', { name: 'استخدم في تكلفة الريّ' }));
  edit('تكلفة العمالة (USD)', '100');
  edit('إنتاج طن/هكتار', '4');
  edit('سعر الطن (USD)', '500');
  return view;
}

describe('FieldEconomicsCard owner water evidence', () => {
  it('updates the chosen estimate and distinguishes measured zero from missing evidence', () => {
    const { rerender } = setup();
    expect(irrigation().value).toBe('30000');
    rerender(card(100));
    expect(irrigation().value).toBe('25000');
    rerender(card(null));
    expect(irrigation().value).toBe('');
    expect(screen.getByRole('status')).toHaveTextContent('تقدير الريّ غير متاح');
    expect(screen.getByText('صافي الربح').parentElement).toHaveTextContent('—');
    expect(screen.getByText('التكلفة الكلّيّة').parentElement).toHaveTextContent('—');
    rerender(card(0));
    expect(irrigation().value).toBe('0');
    expect(screen.queryByRole('status')).toBeNull();
    rerender(card(80));
    expect(irrigation().value).toBe('20000');
  });

  it('keeps an explicit manual override distinct from the ledger estimate', () => {
    const { rerender } = setup();
    edit('تكلفة الريّ (USD)', '200');
    rerender(card(null));
    expect(irrigation().value).toBe('200');
    expect(screen.getByText('التكلفة الكلّيّة').parentElement).toHaveTextContent('300 USD');
  });

  it('withholds costs when the operator clears the unit price', () => {
    setup();
    edit('سعر المتر المكعّب (USD)', '');
    expect(irrigation().value).toBe('');
    expect(screen.getByText('صافي الربح').parentElement).toHaveTextContent('—');
  });

  it('does not retain estimates or manual inputs across a scope-key remount', () => {
    const { rerender } = setup();
    rerender(card(120, 'tenant-b:field-b:season-b'));
    fireEvent.click(screen.getByRole('button', { name: /تكلفة وربحيّة الحقل/ }));
    expect(irrigation().value).toBe('');
    expect((screen.getByLabelText('تكلفة العمالة (USD)') as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText('سعر المتر المكعّب (USD)') as HTMLInputElement).value).toBe('');
  });
});
