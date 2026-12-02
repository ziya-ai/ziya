/**
 * Model effort levels for the footer pulldown (utils/effortLevels.ts).
 *
 * DIRECTION: the module does not exist before this change.
 */
import {
  EFFORT_GUIDANCE, EFFORT_HINT, EFFORT_LABEL, EFFORT_ORDER, effortSettingsBody, orderEfforts,
} from '../effortLevels';

describe('levels', () => {
  it('every level has a label, a short hint and the full guidance', () => {
    for (const level of EFFORT_ORDER) {
      expect(EFFORT_LABEL[level]).toBeTruthy();
      expect(EFFORT_HINT[level]).toBeTruthy();
      expect(EFFORT_GUIDANCE[level].length).toBeGreaterThan(EFFORT_HINT[level].length);
    }
  });

  it('the short hints say what the published guidance says', () => {
    // 2026-11-23: an earlier draft gave coding to High; the guidance gives
    // agentic work, coding included, to Medium.
    expect(EFFORT_HINT.medium).toMatch(/agentic/);
    expect(EFFORT_GUIDANCE.medium).toMatch(/balance of speed, cost, and performance/);
    expect(EFFORT_HINT.high).not.toMatch(/^coding/);
    expect(EFFORT_GUIDANCE.xhigh).toMatch(/over 30 minutes/);
  });

  it('keeps only known levels, in ladder order', () => {
    expect(orderEfforts(['max', 'none', 'low', 'xhigh', 'medium'])).toEqual(['low', 'medium', 'xhigh', 'max']);
    expect(orderEfforts(undefined)).toEqual([]);
  });
});

describe('the settings body', () => {
  const current = {
    temperature: 0.3, top_k: 15, max_output_tokens: 32000, max_input_tokens: 200000,
    thinking_mode: true, family: 'claude', supported_efforts: ['low'], thinking_display: 'bogus',
  };

  it('carries the current settings with only the effort changed', () => {
    expect(effortSettingsBody(current, 'high')).toEqual({
      temperature: 0.3, top_k: 15, max_output_tokens: 32000, max_input_tokens: 200000,
      thinking_mode: true, thinking_effort: 'high',
    });
  });

  it('is refused when a setting the route would default is missing', () => {
    // The route defaults temperature, max_output_tokens and thinking_mode;
    // a body without them would reset them.
    for (const key of ['temperature', 'max_output_tokens', 'thinking_mode']) {
      const partial: Record<string, unknown> = { ...current };
      delete partial[key];
      expect(effortSettingsBody(partial, 'high')).toBeNull();
    }
    expect(effortSettingsBody(null, 'high')).toBeNull();
  });
});
