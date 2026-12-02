import { limaToday } from './dashboardPeriods.js';

export function fiscalVoidDateWindow(issuedAt, now = new Date()) {
  // Backend naive timestamps are Lima wall time, while aware timestamps are instants.
  const value = String(issuedAt || '');
  const aware = /(?:Z|[+-]\d{2}:\d{2})$/.test(value);
  const min = aware ? limaToday(new Date(value)) : value.slice(0, 10);
  return { min, max: limaToday(now) };
}

export function fiscalVoidDateError(value, issuedAt, now = new Date()) {
  if (!value) return null;
  const parsed = new Date(`${value}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== value) return 'La fecha de la baja no es válida.';
  const { min, max } = fiscalVoidDateWindow(issuedAt, now);
  if (value < min) return 'La fecha de la baja no puede ser anterior a la emisión del comprobante.';
  if (value > max) return 'La fecha de la baja no puede ser futura.';
  return null;
}

export function optionalVoidDate(value, now = new Date()) {
  return value && value !== limaToday(now) ? { fecha_baja: value } : {};
}
