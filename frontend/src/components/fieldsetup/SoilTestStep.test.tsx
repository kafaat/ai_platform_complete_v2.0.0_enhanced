// R3 FM-01: POST /api/v1/fields/{id}/soil-lab-tests is frozen (410, W1-03). The canonical
// path (POST /api/v1/lab/samples, then /api/v1/lab/soil-results) needs collection coordinates
// and depths this wizard does not collect, so the step must not offer a save it cannot make.
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';

const post = vi.hoisted(() => vi.fn());
vi.mock('../../services/api', async (orig) => {
  const real = await orig<typeof import('../../services/api')>();
  return { ...real, kongApi: { ...real.kongApi, post } };
});

import SoilTestStep from './SoilTestStep';

const CTX = { fieldId: 'fld_1', fieldName: 'حقل', crop: 'قمح', areaHa: 2 };

beforeEach(() => { cleanup(); post.mockReset(); });

describe('SoilTestStep after the legacy soil-lab-tests freeze', () => {
  it('offers no lab-value inputs and never calls the retired POST', async () => {
    const onNext = vi.fn();
    render(
      <SoilTestStep ctx={CTX} onNext={onNext} onSkip={vi.fn()} onBack={vi.fn()}
        canGoBack stepIndex={2} stepTotal={4} />,
    );
    expect(screen.queryAllByRole('spinbutton')).toHaveLength(0);
    expect(screen.queryByText('حفظ ومتابعة')).toBeNull();
    await act(async () => { fireEvent.click(screen.getByText('متابعة')); });
    expect(post).not.toHaveBeenCalled();
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it('says where soil results are recorded now', () => {
    render(
      <SoilTestStep ctx={CTX} onNext={vi.fn()} onSkip={vi.fn()} onBack={vi.fn()}
        canGoBack stepIndex={2} stepTotal={4} />,
    );
    expect(screen.getByText(/عينات وتحاليل التربة والمياه/)).toBeInTheDocument();
    expect(screen.getByText(/لا تحفظ هذه الخطوة/)).toBeInTheDocument();
  });
});
