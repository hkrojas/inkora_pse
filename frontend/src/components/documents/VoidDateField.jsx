import { useId } from 'react';
import { fiscalVoidDateError, fiscalVoidDateWindow } from '../../lib/utils/fiscalVoidDate';

export default function VoidDateField({ value, onChange, issuedAt, disabled = false }) {
  const id = useId();
  const { min, max } = fiscalVoidDateWindow(issuedAt);
  const error = fiscalVoidDateError(value, issuedAt);
  return <div className="mt-4">
    <label className="label" htmlFor={id}>Fecha de la baja</label>
    <input id={id} className="input" type="date" value={value} min={min} max={max}
      disabled={disabled} onChange={(event) => onChange(event.target.value)}
      aria-invalid={Boolean(error)} aria-describedby={`${id}-help${error ? ` ${id}-error` : ''}`} />
    <p id={`${id}-help`} className="mt-2">Por defecto es hoy. Puedes usar una fecha anterior, nunca anterior a la emisión.</p>
    {error && <p id={`${id}-error`} role="alert">{error}</p>}
  </div>;
}
