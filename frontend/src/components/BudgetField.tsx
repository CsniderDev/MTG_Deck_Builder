import React from 'react';

/** A dollar amount from the budget box, or undefined when it is blank or not a positive number. */
export function parseBudget(text: string): number | undefined {
  const cleaned = text.replace(/[$,\s]/g, '');
  if (!cleaned) return undefined;
  const value = Number(cleaned);
  return Number.isFinite(value) && value > 0 ? Math.round(value * 100) / 100 : undefined;
}

export interface BudgetFieldProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  label: string;
  /** What the budget covers, shown under the box. */
  hint: string;
  /** What happens when the box is left blank. */
  placeholder: string;
}

export default function BudgetField({ id, value, onChange, label, hint, placeholder }: BudgetFieldProps): React.ReactElement {
  /** A dollar input with a "$" prefix and a short description of what the budget covers. */
  const invalid = value.trim() !== '' && parseBudget(value) === undefined;
  return (
    <div className="field field--full">
      <label htmlFor={id}>{label}</label>
      <div className={invalid ? 'money-input money-input--invalid' : 'money-input'}>
        <span className="money-input__symbol" aria-hidden="true">$</span>
        <input
          id={id}
          type="text"
          inputMode="decimal"
          autoComplete="off"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
          aria-describedby={`${id}-hint`}
          aria-invalid={invalid || undefined}
        />
      </div>
      <small id={`${id}-hint`} className="field__hint">
        {invalid ? 'Enter an amount in dollars, e.g. 150.' : hint}
      </small>
    </div>
  );
}
