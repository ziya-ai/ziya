/**
 * Limits on child conversations at Deep and Exhaustive
 * (design/research-modes.md, "Child limits"): one stepper per limit, each
 * read as "up to N".  Levels are enforced by the server; children per round
 * and rounds are guidance to the model.  Steppers, not dropdowns: nothing
 * opens on top of the menu they sit in.
 */
import React, { useState } from 'react';
import {
  DEFAULTS, DEFAULT_LIMITS, LIMIT_KEYS, limitRange, limitsFor, withLimit,
  type LimitKey, type ResearchLimits, type ResearchSelectors,
} from '../utils/researchMode';

const LABEL: Record<LimitKey, string> = { levels: 'Levels', perRound: 'Per round', rounds: 'Rounds' };
const NOTE: Record<LimitKey, string> = { levels: 'enforced', perRound: 'guidance', rounds: 'guidance' };
const HELP: Record<LimitKey, string> = {
  levels: 'How many levels of child conversations may run below this one. A spawn past it is refused.',
  perRound: 'How many children the model is asked to start at a time. Not enforced.',
  rounds: 'How many times the model is asked to start children. Not enforced.',
};

/**
 * The next value in a direction, or null at the end.  Where 0 ("no limit")
 * is offered it sits above the highest number.
 */
export function stepLimit(value: number, dir: 1 | -1, [low, high]: [number, number]): number | null {
  if (low === 0) {
    if (value === 0) return dir < 0 ? high : null;
    if (dir > 0) return value >= high ? 0 : value + 1;
    return value > 1 ? value - 1 : null;
  }
  const next = value + dir;
  return next < low || next > high ? null : next;
}

export function levelsNote(levels: number): string {
  return levels <= 1
    ? 'Children report back and cannot start their own.'
    : `Children may start their own, up to ${levels} levels down.`;
}

const muted: React.CSSProperties = { opacity: 0.6 };
const stepButton = (disabled: boolean): React.CSSProperties => ({
  all: 'unset', boxSizing: 'border-box', width: 18, height: 18, lineHeight: '16px',
  textAlign: 'center', border: '1px solid rgba(128,128,128,0.45)', borderRadius: 3,
  cursor: disabled ? 'default' : 'pointer', opacity: disabled ? 0.3 : 1, userSelect: 'none',
});

interface Props {
  mode: ResearchSelectors;
  onChange: (next: ResearchSelectors) => void;
  title?: string;
}

export const ResearchLimitRows: React.FC<Props> = ({ mode, onChange, title = 'Child conversations' }) => {
  const limits = limitsFor(mode);
  const rigor = mode.rigor === 'exhaustive' ? 'exhaustive' : 'deep';
  const changed = LIMIT_KEYS.some(k => limits[k] !== DEFAULT_LIMITS[rigor][k]);
  const reset = () => onChange(
    LIMIT_KEYS.reduce((m, k) => withLimit(m, k, DEFAULT_LIMITS[rigor][k]), mode));

  const stepper = (key: LimitKey, dir: 1 | -1) => {
    const next = stepLimit(limits[key], dir, limitRange(mode, key));
    return (
      <button type="button" data-testid={`research-limit-${key}-${dir > 0 ? 'inc' : 'dec'}`}
        aria-label={`${dir > 0 ? 'Raise' : 'Lower'} ${LABEL[key].toLowerCase()}`}
        disabled={next === null} style={stepButton(next === null)}
        onMouseDown={e => e.preventDefault()}
        onClick={() => { if (next !== null) onChange(withLimit(mode, key, next)); }}>
        {dir > 0 ? '+' : '−'}
      </button>
    );
  };

  return (
    <div data-testid="research-limits" style={{
      margin: '0 0 8px 8px', padding: '4px 8px',
      borderLeft: `2px solid ${rigor === 'exhaustive' ? '#cf1322' : '#722ed1'}`,
    }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
        <b>{title}</b>
        {changed && (
          <span role="button" tabIndex={0} data-testid="research-limits-reset"
            style={{ ...muted, cursor: 'pointer', textDecoration: 'underline' }}
            onClick={reset}>Reset</span>
        )}
      </div>
      {LIMIT_KEYS.map(key => (
        <div key={key} data-testid={`research-limit-row-${key}`} title={HELP[key]} style={{
          display: 'grid', gridTemplateColumns: '62px 36px 18px 52px 18px 1fr',
          alignItems: 'center', columnGap: 4, marginBottom: 3,
        }}>
          <span>{LABEL[key]}</span>
          <span style={muted}>{limits[key] ? 'up to' : ''}</span>
          {stepper(key, -1)}
          <b data-testid={`research-limit-${key}`} style={{ textAlign: 'center' }}>
            {limits[key] || 'no limit'}
          </b>
          {stepper(key, 1)}
          <span style={{ ...muted, textAlign: 'right' }}>{NOTE[key]}</span>
        </div>
      ))}
      <div data-testid="research-limits-note" style={{ ...muted, marginTop: 4 }}>
        {levelsNote(limits.levels)}
      </div>
    </div>
  );
};

/** The limits in the Exhaustive confirmation.  Reports only what differs
 *  from the Exhaustive defaults. */
export const ExhaustiveLimits: React.FC<{ onChange: (limits: ResearchLimits) => void }> = ({ onChange }) => {
  const [mode, setMode] = useState<ResearchSelectors>({ ...DEFAULTS, rigor: 'exhaustive' });
  return (
    <div style={{ marginTop: 12, fontSize: 12 }}>
      <ResearchLimitRows mode={mode} title="Limits for this run" onChange={next => {
        setMode(next);
        const limits: ResearchLimits = {};
        for (const k of LIMIT_KEYS) if (next[k] !== undefined) limits[k] = next[k];
        onChange(limits);
      }} />
    </div>
  );
};

export default ResearchLimitRows;
