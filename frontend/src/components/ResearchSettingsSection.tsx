/**
 * The research selectors in the settings dialog
 * (design/research-modes.md): preset, rigor, evidence, action, output,
 * and the Exhaustive switch.  Controlled; the dialog applies on Apply.
 *
 * The Exhaustive description is shown only while its switch is on.
 */
import React, { useState } from 'react';
import { Radio, Select, Switch, Typography } from 'antd';
import {
  DEFAULTS, PRESETS, SELECTORS, presetNameFor,
  type ResearchSelectors, type SelectorKey,
} from '../utils/researchMode';

const { Text } = Typography;

const ROWS: Array<{ key: SelectorKey; label: string; values: readonly string[] }> = [
  // Exhaustive is not a saved rigor; it has its own switch below.
  { key: 'rigor', label: 'Rigor', values: SELECTORS.rigor.filter(v => v !== 'exhaustive') },
  { key: 'evidence', label: 'Evidence', values: SELECTORS.evidence },
  { key: 'posture', label: 'Action', values: SELECTORS.posture },
  { key: 'output', label: 'Output', values: SELECTORS.output },
];

const RIGOR_HELP: Record<string, string> = {
  quick: 'A fast judgement from what is at hand. The answer is marked as not deep-vetted.',
  standard: 'Today\u2019s behaviour.',
  deep: 'Closes every open item it can before answering; the answer is checked for anything left inferred or unpursued.',
};

const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const rowStyle: React.CSSProperties = { display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 };
const labelStyle: React.CSSProperties = { width: 64, flex: 'none', opacity: 0.65 };

export interface ResearchSettingsSectionProps {
  value: ResearchSelectors;
  onChange: (next: ResearchSelectors) => void;
  armed: boolean;
  onArmedChange: (on: boolean) => void;
  /** Where Apply will save the selectors, e.g. "this conversation". */
  savedTo: string;
}

export const ResearchSettingsSection: React.FC<ResearchSettingsSectionProps> = ({
  value, onChange, armed, onArmedChange, savedTo,
}) => {
  const preset = presetNameFor(value);
  // Folded by default; open when Exhaustive is already armed.
  const [open, setOpen] = useState(armed);
  // What the folded header shows: the preset, else the non-default values.
  const summary = preset
    ?? ROWS.filter(r => value[r.key] !== DEFAULTS[r.key]).map(r => cap(value[r.key])).join(' · ');
  return (
    <div data-testid="research-settings" style={{ marginTop: 16 }}>
      <div
        role="button"
        aria-expanded={open}
        onClick={() => setOpen(o => !o)}
        style={{
          display: 'flex', justifyContent: 'space-between', alignItems: 'center',
          cursor: 'pointer', marginBottom: open ? 8 : 0,
        }}
      >
        <span style={{ fontWeight: 600 }}>{open ? '▾' : '▸'} Depth &amp; style</span>
        <span data-testid="research-settings-summary" style={{ opacity: 0.65, fontSize: 12 }}>
          {summary}{armed ? ' · Exhaustive next' : ''}
        </span>
      </div>
      <div style={{ display: open ? undefined : 'none' }}>
      <div style={rowStyle}>
        <span style={labelStyle}>Preset</span>
        <Select
          size="small" style={{ minWidth: 180 }}
          value={preset ?? 'Custom'}
          onChange={(name: string) => { if (PRESETS[name]) onChange({ ...PRESETS[name] }); }}
          options={[
            ...Object.keys(PRESETS).map(name => ({ value: name, label: name })),
            ...(preset ? [] : [{ value: 'Custom', label: 'Custom', disabled: true }]),
          ]}
        />
      </div>
      {ROWS.map(row => (
        <div key={row.key} style={rowStyle}>
          <span style={labelStyle}>{row.label}</span>
          <Radio.Group
            size="small" value={value[row.key]}
            onChange={(e) => onChange({ ...value, [row.key]: e.target.value } as ResearchSelectors)}
          >
            {row.values.map(v => <Radio.Button key={v} value={v}>{cap(v)}</Radio.Button>)}
          </Radio.Group>
        </div>
      ))}
      <Text type="secondary" style={{ display: 'block', fontSize: 11, marginLeft: 74 }}>
        {RIGOR_HELP[value.rigor]} Saved for {savedTo}.
      </Text>
      <div style={{
        marginTop: 10, padding: armed ? '8px 10px' : '4px 0', borderRadius: 6,
        background: armed ? '#fff1f0' : undefined, color: armed ? '#262626' : undefined,
      }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span style={armed ? { fontWeight: 600, color: '#cf1322' } : { opacity: 0.65 }}>
            Exhaustive, next question only
          </span>
          <Switch size="small" checked={armed} onChange={onArmedChange} />
        </div>
        {armed && (
          <div style={{ marginTop: 6, fontSize: 12, lineHeight: 1.5 }}>
            Your next question runs with no time or compute limit. Every open
            thread is followed, including ones nobody named, and the
            alternatives are excluded with evidence before it answers. Rigor
            returns to {cap(value.rigor)} afterwards.
          </div>
        )}
      </div>
      </div>
    </div>
  );
};

export default ResearchSettingsSection;
