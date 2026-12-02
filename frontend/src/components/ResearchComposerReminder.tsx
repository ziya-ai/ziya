/**
 * Composer reminder for a non-default research mode
 * (design/research-modes.md).  The controls are the footer pulldown and the
 * settings dialog; the one thing done here is turning a selector off: each
 * chip has an × that calls onReset with its selector, and the Exhaustive
 * strip has one that calls onReset('armed').  Renders nothing at the
 * defaults.
 *
 *   Deep                 coloured border (researchBorder) and a corner tag
 *   Exhaustive (armed)   a strip across the top of the composer
 *   anything else        grey corner tags
 */
import React from 'react';
import {
  DEFAULTS, isDefaultMode, type ResearchSelectors, type Rigor, type SelectorKey,
} from '../utils/researchMode';

const DEEP = '#722ed1';
const EXHAUSTIVE = '#cf1322';

/** The composer border for a rigor, or undefined to keep the usual one. */
export function researchBorder(rigor: Rigor): string | undefined {
  if (rigor === 'deep') return `2px solid ${DEEP}`;
  if (rigor === 'exhaustive') return `1px solid ${EXHAUSTIVE}`;
  return undefined;
}

const grey: React.CSSProperties = {
  background: '#f0f0f0', color: '#262626', border: '1px solid #bfbfbf',
  borderRadius: 4, padding: '0 4px 0 8px',
};
const deep: React.CSSProperties = {
  background: DEEP, color: '#ffffff', borderRadius: 4, padding: '1px 4px 1px 8px',
};
const chip: React.CSSProperties = { display: 'inline-flex', alignItems: 'center', gap: 4 };
const cross: React.CSSProperties = {
  all: 'unset', cursor: 'pointer', pointerEvents: 'auto', lineHeight: 1,
  padding: '0 3px', borderRadius: 3, opacity: 0.75, fontSize: 12,
};

export type ResearchResetKey = SelectorKey | 'armed';

interface Props {
  mode: ResearchSelectors;
  /** Turn one selector back to its default, or disarm Exhaustive. */
  onReset?: (key: ResearchResetKey) => void;
}

export const ResearchComposerReminder: React.FC<Props> = ({ mode, onReset }) => {
  if (isDefaultMode(mode)) return null;
  const others = (['evidence', 'posture', 'output'] as const)
    .filter(k => mode[k] !== DEFAULTS[k])
    .map(k => ({ key: k as SelectorKey, label: String(mode[k]) }));

  const off = (key: ResearchResetKey, label: string) => onReset && (
    <button type="button" data-testid={`research-reset-${key}`} style={cross}
      aria-label={`Turn off ${label}`} title={`Turn off ${label}`}
      onMouseDown={e => e.preventDefault()}
      onClick={e => { e.stopPropagation(); onReset(key); }}>×</button>
  );

  if (mode.rigor === 'exhaustive') {
    return (
      <div data-testid="research-reminder" data-rigor="exhaustive" style={{
        background: EXHAUSTIVE, color: '#ffffff', fontSize: 12,
        margin: '-10px -12px 8px -12px', padding: '4px 12px',
        borderRadius: '11px 11px 0 0', display: 'flex', alignItems: 'center', gap: 8,
      }}>
        <span style={{ flex: 1 }}>
          Exhaustive, next question only · every thread followed, alternatives excluded ·
          no time or compute limit{others.length ? ` · ${others.map(o => o.label).join(' · ')}` : ''}
        </span>
        {off('armed', 'Exhaustive')}
      </div>
    );
  }

  return (
    <span data-testid="research-reminder" data-rigor={mode.rigor} style={{
      position: 'absolute', top: -10, right: 12, display: 'flex', gap: 4,
      fontSize: 11, whiteSpace: 'nowrap', pointerEvents: 'none',
    }}>
      {mode.rigor === 'deep' && (
        <span data-testid="research-chip-rigor" style={{ ...deep, ...chip }}>Deep{off('rigor', 'Deep')}</span>
      )}
      {mode.rigor === 'quick' && (
        <span data-testid="research-chip-rigor" style={{ ...grey, ...chip }}>Quick{off('rigor', 'Quick')}</span>
      )}
      {others.map(o => (
        <span key={o.key} data-testid={`research-chip-${o.key}`} style={{ ...grey, ...chip }}>
          {o.label}{off(o.key, o.label)}
        </span>
      ))}
    </span>
  );
};

export default ResearchComposerReminder;
