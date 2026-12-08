/**
 * The composer's one research chip (design/research-modes.md, "Composer
 * mode control").  It names the mode and how long it lasts; its tooltip
 * lists each selector not at its default and where it came from.  The ×
 * turns the mode off (onReset('mode')); on the Exhaustive strip it
 * disarms (onReset('armed')).  Renders nothing at the defaults.
 *
 *   Deep                 coloured border (researchBorder) and a purple chip
 *   Exhaustive (armed)   a strip across the top of the composer
 *   anything else        a grey chip
 */
import React from 'react';
import {
  SELECTOR_LABEL, SOURCE_LABEL, VALUE_LABEL, isDefaultMode, limitsText, modeLifetime, modeName,
  nonDefaultKeys, type ModeSource, type ResearchSelectors, type Rigor, type SelectorKey,
} from '../utils/researchMode';

export const DEEP = '#722ed1';
export const EXHAUSTIVE = '#cf1322';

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
const chip: React.CSSProperties = {
  display: 'inline-flex', alignItems: 'center', gap: 4, pointerEvents: 'auto', cursor: 'default',
};
const cross: React.CSSProperties = {
  all: 'unset', cursor: 'pointer', pointerEvents: 'auto', lineHeight: 1,
  padding: '0 3px', borderRadius: 3, opacity: 0.75, fontSize: 12,
};

export type ResearchResetKey = 'mode' | 'armed';

const ALL_DEFAULT = { rigor: 'default', evidence: 'default', posture: 'default', output: 'default' } as
  Record<SelectorKey, ModeSource>;

interface Props {
  mode: ResearchSelectors;
  /** Where each selector comes from (useResearchMode().sources). */
  sources?: Record<SelectorKey, ModeSource>;
  /** Turn the mode off, or disarm Exhaustive. */
  onReset?: (key: ResearchResetKey) => void;
}

/** "Deep · this question", "Look only · 📌 this conversation", ... */
export function chipText(mode: ResearchSelectors, sources: Record<SelectorKey, ModeSource>): string {
  const life = modeLifetime(mode, sources);
  return `${modeName(mode)} · ${life === 'conversation' ? '📌 ' : ''}${SOURCE_LABEL[life]}`;
}

export function chipDetails(mode: ResearchSelectors, sources: Record<SelectorKey, ModeSource>): string {
  const limits = limitsText(mode);
  return nonDefaultKeys(mode)
    .map(k => `${SELECTOR_LABEL[k]}: ${VALUE_LABEL[k][mode[k]]} (${SOURCE_LABEL[sources[k]]})`)
    .concat(limits ? [`Child conversations: ${limits}`] : [])
    .concat('× turns it off')
    .join('\n');
}

export const ResearchComposerReminder: React.FC<Props> = ({ mode, sources = ALL_DEFAULT, onReset }) => {
  if (isDefaultMode(mode)) return null;

  const off = (key: ResearchResetKey, label: string) => onReset && (
    <button type="button" data-testid={`research-reset-${key}`} style={cross}
      aria-label={`Turn off ${label}`} title={`Turn off ${label}`}
      onMouseDown={e => e.preventDefault()}
      onClick={e => { e.stopPropagation(); onReset(key); }}>×</button>
  );

  if (mode.rigor === 'exhaustive') {
    const rest = nonDefaultKeys(mode).filter(k => k !== 'rigor').map(k => VALUE_LABEL[k][mode[k]]);
    return (
      <div data-testid="research-reminder" data-rigor="exhaustive" style={{
        background: EXHAUSTIVE, color: '#ffffff', fontSize: 12,
        margin: '-10px -12px 8px -12px', padding: '4px 12px',
        borderRadius: '11px 11px 0 0', display: 'flex', alignItems: 'center', gap: 8,
      }}>
        <span style={{ flex: 1 }}>
          Exhaustive, next question only · every thread followed, alternatives excluded ·
          no time or compute limit{rest.length ? ` · ${rest.join(' · ')}` : ''}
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
      <span data-testid="research-chip" title={chipDetails(mode, sources)}
        style={{ ...(mode.rigor === 'deep' ? deep : grey), ...chip }}>
        {chipText(mode, sources)}{off('mode', modeName(mode))}
      </span>
    </span>
  );
};

export default ResearchComposerReminder;
