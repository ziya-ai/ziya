/**
 * The mode button beside Send (design/research-modes.md, "Composer mode
 * control").  The menu lists the named modes first; Customize ▸ shows the
 * four selectors in the same menu.  A choice is for the next question
 * unless "Keep for this conversation" is checked.  A restricted Action
 * (Look only, Propose) is kept by itself unless its own box is unchecked.
 */
import React, { useEffect, useState } from 'react';
import { Checkbox, Modal, Popover, Segmented } from 'antd';
import { useResearchMode } from '../hooks/useResearchMode';
import { chipText } from './ResearchComposerReminder';
import { ExhaustiveLimits, ResearchLimitRows } from './ResearchLimitRows';
import {
  PRESETS, PRESET_LABEL, SELECTOR_LABEL, VALUE_LABEL, actionBoxShown, isDefaultMode,
  keepBoxes, modeName, presetNameFor, withoutLimits,
  type ResearchLimits, type ResearchSelectors, type SelectorKey,
} from '../utils/researchMode';

const PRESET_HINT: Record<string, string> = {
  'Default': 'the usual',
  'Quick take': 'a fast judgement',
  'Explain it to me': 'teaches, cites sources',
  'Deep dive': 'closes every open item',
  'RCA': 'deep, strict evidence, a report',
};
const PRESET_COLOR: Record<string, string> = { 'Deep dive': '#722ed1', 'RCA': '#722ed1' };
const COLOR: Partial<Record<string, string>> = { deep: '#722ed1', exhaustive: '#cf1322' };

/** Three values per selector.  Exhaustive is a named mode; "Explain" is the
 *  Explain-it-to-me mode, not an Action value. */
export const CUSTOM_VALUES: Record<SelectorKey, string[]> = {
  rigor: ['quick', 'standard', 'deep'],
  evidence: ['off', 'cited', 'strict'],
  posture: ['investigate', 'propose', 'act'],
  output: ['brief', 'conversational', 'report'],
};

const row = (selected: boolean): React.CSSProperties => ({
  padding: '4px 12px', cursor: 'pointer', whiteSpace: 'nowrap',
  background: selected ? 'var(--ant-control-item-bg-active, #e6f4ff)' : undefined,
});
const muted: React.CSSProperties = { opacity: 0.6 };
const rule: React.CSSProperties = { borderTop: '1px solid rgba(128,128,128,0.2)', margin: '4px 0' };

export const ResearchModeButton: React.FC = () => {
  const { mode, sources, armed, keptHere, choose, arm } = useResearchMode();
  const [open, setOpen] = useState(false);
  const [custom, setCustom] = useState(false);
  const [keepAll, setKeepAll] = useState(keptHere);
  const [keepAction, setKeepAction] = useState(true);
  useEffect(() => {
    if (!open) return;
    // The boxes open on what is kept now, not on "checked".
    const boxes = keepBoxes(mode, sources, keptHere);
    setKeepAll(boxes.keepAll);
    setKeepAction(boxes.keepAction);
    setCustom(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const apply = (next: ResearchSelectors, all = keepAll, action = keepAction) => choose(next, all, action);
  const current = presetNameFor(mode);

  const pickPreset = (name: string) => {
    apply({ ...PRESETS[name] });
    setOpen(false);
  };
  const pickExhaustive = () => {
    setOpen(false);
    if (armed) return;
    const picked: { limits: ResearchLimits } = { limits: {} };
    Modal.confirm({
      title: 'Run your next question at Exhaustive depth?',
      content: (
        <div style={{ lineHeight: 1.5 }}>
          The next question is split into child conversations, several levels
          deep, until no open thread is left. Every thread is followed and the
          alternatives are excluded with evidence before it answers. There is
          no time or compute limit. It applies to that one question.
          <ExhaustiveLimits onChange={limits => { picked.limits = limits; }} />
        </div>
      ),
      okText: 'Arm Exhaustive',
      okButtonProps: { danger: true },
      onOk: () => arm(true, picked.limits),
    });
  };

  const panel = (
    <div data-testid="research-mode-menu" style={{ width: 320, fontSize: 12, margin: '-8px -12px' }}>
      {!custom ? (
        <div style={{ padding: '6px 0' }}>
          {Object.keys(PRESETS).map(name => (
            <div key={name} role="menuitem" data-testid={`research-preset-${name}`}
              style={row(current === name && !armed)} onClick={() => pickPreset(name)}>
              {PRESET_COLOR[name] && <span style={{ color: PRESET_COLOR[name] }}>● </span>}
              <b>{PRESET_LABEL[name] ?? name}</b> <span style={muted}>· {PRESET_HINT[name]}</span>
            </div>
          ))}
          <div role="menuitem" data-testid="research-preset-exhaustive" style={row(armed)}
            onClick={pickExhaustive}>
            <span style={{ color: '#cf1322' }}>● </span><b>Exhaustive…</b>{' '}
            <span style={muted}>· every avenue, next question only</span>
          </div>
          <div style={rule} />
          <div role="menuitem" data-testid="research-customize" style={row(false)}
            onClick={() => setCustom(true)}>Customize ▸</div>
        </div>
      ) : (
        <div style={{ padding: '6px 12px' }}>
          <div style={{ ...muted, cursor: 'pointer', marginBottom: 6 }} onClick={() => setCustom(false)}>
            ◂ {modeName(mode)}
          </div>
          {(Object.keys(CUSTOM_VALUES) as SelectorKey[]).map(key => (
            <React.Fragment key={key}>
            <div style={{ display: 'grid', gridTemplateColumns: '64px 1fr', alignItems: 'center', marginBottom: 6 }}>
              <span>{SELECTOR_LABEL[key]}</span>
              <Segmented size="small" data-testid={`research-custom-${key}`}
                value={mode[key] === 'exhaustive' ? 'deep' : mode[key]}
                options={CUSTOM_VALUES[key].map(v => ({ value: v, label: VALUE_LABEL[key][v] }))}
                onChange={v => apply({
                  ...(key === 'rigor' && mode.rigor === 'exhaustive' ? withoutLimits(mode) : mode),
                  [key]: v as string,
                } as ResearchSelectors)} />
            </div>
            {/* How far a Deep question may fan out (design/research-modes.md, "Child limits") */}
            {key === 'rigor' && mode.rigor === 'deep' && (
              <ResearchLimitRows mode={mode} onChange={next => apply(next)} />
            )}
            </React.Fragment>
          ))}
        </div>
      )}
      <div style={rule} />
      <div style={{ padding: '4px 12px', display: 'flex', flexDirection: 'column', gap: 4 }}>
        {!isDefaultMode(mode) && (
          <span data-testid="research-mode-now" style={muted}>Now: {chipText(mode, sources)}</span>
        )}
        <Checkbox data-testid="research-keep" checked={keepAll}
          onChange={e => { setKeepAll(e.target.checked); apply(mode, e.target.checked, keepAction); }}>
          Keep for this conversation
        </Checkbox>
        {!keepAll && actionBoxShown(mode, sources) && (
          <Checkbox data-testid="research-keep-action" checked={keepAction}
            onChange={e => { setKeepAction(e.target.checked); apply(mode, false, e.target.checked); }}>
            Keep {VALUE_LABEL.posture[mode.posture]} for this conversation
          </Checkbox>
        )}
        <span style={muted}>Folder and project defaults: Settings</span>
      </div>
    </div>
  );

  const color = COLOR[mode.rigor];
  return (
    <Popover trigger="click" placement="topRight" open={open} onOpenChange={setOpen}
      content={panel} arrow={false}>
      <span data-testid="research-mode-button" role="button" tabIndex={0}
        style={{ cursor: 'pointer', fontSize: 12, whiteSpace: 'nowrap', color,
                 opacity: color ? 1 : 0.7, fontWeight: color ? 600 : undefined }}>
        {modeName(mode)} ▾
      </span>
    </Popover>
  );
};

export default ResearchModeButton;
