/**
 * The line under the model name in the left-panel footer:
 *
 *   Effort: Medium ▾   Depth: Standard ▾
 *
 * Effort is the model's effort level (server-wide, as in the settings
 * dialog); shown only for a model that has one.  Depth is Ziya's research
 * rigor for the next question (design/research-modes.md); "×1" marks a
 * depth picked for it.  Each menu opens
 * with a heading naming the setting and its scope, so the two are not
 * mistaken for each other.
 *
 * Exhaustive is confirmed before it is armed for the next question.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { Dropdown, Modal, Tooltip, message } from 'antd';
import { useResearchMode } from '../hooks/useResearchMode';
import { RIGOR_LABEL, type Rigor } from '../utils/researchMode';
import {
  EFFORT_GUIDANCE, EFFORT_HINT, EFFORT_LABEL, effortSettingsBody, orderEfforts,
  type Effort,
} from '../utils/effortLevels';

const DEPTHS: Rigor[] = ['quick', 'standard', 'deep', 'exhaustive'];

const DEPTH_HINT: Record<Rigor, string> = {
  quick: 'fast judgement',
  standard: 'default',
  deep: 'closes every open item',
  exhaustive: 'next question only',
};

const DEPTH_GUIDANCE: Record<Rigor, string> = {
  quick: 'A fast judgement from what is at hand. The answer is marked as not deep-vetted.',
  standard: 'Investigates as needed. The answer is not checked afterwards.',
  deep: 'Closes every open item it can. Before the answer is shown it is checked for anything left inferred or unpursued.',
  exhaustive: 'One question with no time or compute limit: child conversations several levels deep, every thread followed, alternatives excluded with evidence. Asks for confirmation.',
};

const DEPTH_COLOR: Partial<Record<Rigor, string>> = { deep: '#722ed1', exhaustive: '#cf1322' };

const muted: React.CSSProperties = { opacity: 0.6 };
const heading = (text: string) => <span style={{ fontSize: 11 }}>{text}</span>;

function item(label: string, hint: string, guidance: string) {
  return (
    <Tooltip title={guidance} placement="right" mouseEnterDelay={0.4}>
      <span style={{ display: 'block', whiteSpace: 'nowrap' }}>
        {label} <span style={muted}>· {hint}</span>
      </span>
    </Tooltip>
  );
}

export const FooterModePulldowns: React.FC = () => {
  const { mode, sources, armed, setRigor, arm } = useResearchMode();
  // Server-wide model settings and the running model's capabilities.
  const [settings, setSettings] = useState<Record<string, unknown> | null>(null);
  const [caps, setCaps] = useState<Record<string, any> | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      const [current, capabilities] = await Promise.all([
        fetch('/api/current-model').then(r => (r.ok ? r.json() : null)),
        fetch('/api/model-capabilities').then(r => (r.ok ? r.json() : null)),
      ]);
      setSettings(current?.settings ?? null);
      setCaps(capabilities && !capabilities.error ? capabilities : null);
    } catch {
      // Keep what is shown; the next model event reloads.
    }
  }, []);

  useEffect(() => {
    void load();
    const onChange = () => { void load(); };
    window.addEventListener('modelChanged', onChange);
    window.addEventListener('modelSettingsChanged', onChange);
    return () => {
      window.removeEventListener('modelChanged', onChange);
      window.removeEventListener('modelSettingsChanged', onChange);
    };
  }, [load]);

  const efforts: Effort[] = caps?.supports_adaptive_thinking ? orderEfforts(caps.supported_efforts) : [];
  const effort = (caps?.thinking_effort ?? caps?.thinking_effort_default) as Effort | undefined;
  const effortDefault = caps?.thinking_effort_default as Effort | undefined;

  const pickDepth = (level: Rigor) => {
    if (level === 'exhaustive') {
      if (armed) return;
      Modal.confirm({
        title: 'Run your next question at Exhaustive depth?',
        content: (
          <div style={{ lineHeight: 1.5 }}>
            The next question is split into child conversations, several
            levels deep, until no open thread is left. Every thread is
            followed, including ones nobody named, and the alternatives are
            excluded with evidence before it answers. There is no time or
            compute limit. Depth returns to {RIGOR_LABEL[mode.rigor === 'exhaustive' ? 'standard' : mode.rigor]} afterwards.
          </div>
        ),
        okText: 'Arm Exhaustive',
        okButtonProps: { danger: true },
        onOk: () => arm(true),
      });
      return;
    }
    // For the next question; nothing is saved.  Keeping a depth is done
    // with the mode button beside Send.  Replaces an armed Exhaustive.
    void setRigor(level);
  };

  const pickEffort = async (level: Effort) => {
    if (saving || level === effort) return;
    const body = effortSettingsBody(settings, level);
    if (!body) {
      message.error('Could not read the current model settings. Change effort in the settings dialog.');
      return;
    }
    setSaving(true);
    try {
      const res = await fetch('/api/model-settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      // Reloads this line and tells the other model displays.
      window.dispatchEvent(new CustomEvent('modelSettingsChanged', {
        detail: { settings: body, capabilities: caps },
      }));
    } catch {
      message.error('Could not change the model effort.');
    } finally {
      setSaving(false);
    }
  };

  const depthColor = DEPTH_COLOR[mode.rigor];
  const label: React.CSSProperties = { opacity: 0.6 };
  const trigger: React.CSSProperties = { cursor: 'pointer', whiteSpace: 'nowrap' };

  return (
    <div data-testid="footer-modes" style={{ display: 'flex', gap: 14, fontSize: 12, padding: '2px 0 4px' }}>
      {efforts.length > 0 && (
        <Dropdown
          trigger={['click']}
          menu={{
            selectedKeys: effort ? [effort] : [],
            onClick: ({ key }) => { void pickEffort(key as Effort); },
            items: [{
              key: 'effort-heading', type: 'group',
              label: heading('Model effort · all conversations'),
              children: efforts.map(level => ({
                key: level,
                label: item(
                  EFFORT_LABEL[level],
                  EFFORT_HINT[level] + (level === effortDefault ? ' (model default)' : ''),
                  EFFORT_GUIDANCE[level] + ' (Anthropic guidance)'),
              })),
            }],
          }}
        >
          <span data-testid="effort-pulldown" style={{ ...trigger, opacity: saving ? 0.5 : 1 }}>
            <span style={label}>Effort:</span> {effort ? EFFORT_LABEL[effort] : '—'} ▾
          </span>
        </Dropdown>
      )}
      <Dropdown
        trigger={['click']}
        menu={{
          selectedKeys: [mode.rigor],
          onClick: ({ key }) => pickDepth(key as Rigor),
          items: [{
            key: 'depth-heading', type: 'group',
            label: heading('Ziya research depth · next question'),
            children: DEPTHS.map(level => ({
              key: level,
              label: item(RIGOR_LABEL[level], DEPTH_HINT[level], DEPTH_GUIDANCE[level]),
            })),
          }],
        }}
      >
        <span data-testid="depth-pulldown" style={trigger}>
          <span style={label}>Depth:</span>{' '}
          <span style={{ color: depthColor, fontWeight: depthColor ? 600 : undefined }}>
            {RIGOR_LABEL[mode.rigor]}{sources.rigor === 'question' ? ' ×1' : ''}
          </span> ▾
        </span>
      </Dropdown>
    </div>
  );
};

export default FooterModePulldowns;
