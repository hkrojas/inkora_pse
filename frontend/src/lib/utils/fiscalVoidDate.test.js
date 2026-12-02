import assert from 'node:assert/strict';
import test from 'node:test';
import { fiscalVoidDateError, fiscalVoidDateWindow, optionalVoidDate } from './fiscalVoidDate.js';

const now = new Date('2026-12-01T04:59:00Z'); // Still November 30 in Lima.

test('void date bounds use Lima for aware timestamps and wall time for naive ones', () => {
  assert.deepEqual(fiscalVoidDateWindow('2026-11-28T02:00:00Z', now), { min: '2026-11-27', max: '2026-11-30' });
  assert.deepEqual(fiscalVoidDateWindow('2026-11-28T02:00:00', now), { min: '2026-11-28', max: '2026-11-30' });
});

test('optional void date accepts boundaries and rejects invalid dates', () => {
  const issued = '2026-11-28T12:00:00-05:00';
  for (const date of ['', '2026-11-28', '2026-11-29', '2026-11-30']) assert.equal(fiscalVoidDateError(date, issued, now), null);
  assert.match(fiscalVoidDateError('2026-11-27', issued, now), /anterior/);
  assert.match(fiscalVoidDateError('2026-12-01', issued, now), /futura/);
  assert.match(fiscalVoidDateError('2026-02-30', issued, now), /válida/);
});

test('only a date different from today is sent', () => {
  assert.deepEqual(optionalVoidDate('', now), {});
  assert.deepEqual(optionalVoidDate('2026-11-30', now), {});
  assert.deepEqual(optionalVoidDate('2026-11-29', now), { fecha_baja: '2026-11-29' });
});
