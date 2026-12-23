/**
 * Loading the Plotly library (plotlyPlugin.ts, loadPlotly).
 *
 * The defect (2026-12-21): a Plotly diagram showed "Failed to load Plotly
 * from CDN".  The server was serving the plotly chunk; the bundled import had
 * missed a 5 s limit (or failed once), the loader then asked cdn.plot.ly,
 * which the Content-Security-Policy blocks (script-src 'self' + jsdelivr),
 * and the rejected promise stayed in window.__plotlyLoading, so every later
 * Plotly diagram of the tab failed the same way until a reload.
 *
 * What must hold:
 *  - a failed import asks no CDN and names the real cause;
 *  - a failed import is forgotten: the next render tries again and succeeds;
 *  - a successful load is reused.
 */
const mockPlotly = { attempts: 0, fail: true, lib: { newPlot: () => undefined } };

jest.mock('plotly.js-dist-min', () => {
  mockPlotly.attempts += 1;
  if (mockPlotly.fail) throw new Error('simulated import failure');
  return { __esModule: true, default: mockPlotly.lib };
});

// eslint-disable-next-line import/first
import * as plugin from '../plotlyPlugin';

const loadPlotly: () => Promise<any> = (plugin as any).loadPlotly;
const w = window as any;

beforeEach(() => {
  // Jest keeps a mocked module once its factory has returned; without this
  // an import after an earlier test's success would not be counted.
  jest.resetModules();
  mockPlotly.attempts = 0;
  mockPlotly.fail = true;
  delete w.Plotly;
  delete w.__plotlyLoaded;
  delete w.__plotlyLoading;
  document.head.querySelectorAll('script').forEach(s => s.remove());
  jest.spyOn(console, 'error').mockImplementation(() => undefined);
  jest.spyOn(console, 'warn').mockImplementation(() => undefined);
  jest.spyOn(console, 'log').mockImplementation(() => undefined);
});
afterEach(() => jest.restoreAllMocks());

describe('loadPlotly', () => {
  it('is exported for this test', () => {
    expect(typeof loadPlotly).toBe('function');
  });

  it('a failed import asks no CDN and reports the real cause', async () => {
    const err: Error = await loadPlotly().then(() => { throw new Error('resolved'); }, e => e);
    expect(mockPlotly.attempts).toBe(1);               // the import ran
    expect(err.message).toContain('simulated import failure');
    expect(err.message).not.toMatch(/CDN/i);
    const scripts = Array.from(document.head.querySelectorAll('script')).map(s => s.src);
    expect(scripts.filter(s => /plot\.ly/.test(s))).toEqual([]);
  });

  it('a failed import is forgotten, so the next render loads the library', async () => {
    await expect(loadPlotly()).rejects.toThrow();
    expect(w.__plotlyLoading).toBeUndefined();
    mockPlotly.fail = false;
    const lib = await loadPlotly();
    expect(lib).toBe(mockPlotly.lib);
    expect(w.Plotly).toBe(mockPlotly.lib);
    expect(mockPlotly.attempts).toBe(2);               // a second import, not the cached rejection
  });

  it('a loaded library is reused without importing again', async () => {
    mockPlotly.fail = false;
    const a = await loadPlotly();
    const b = await loadPlotly();
    expect(a).toBe(b);
    expect(mockPlotly.attempts).toBe(1);
  });

  it('concurrent renders share one import', async () => {
    mockPlotly.fail = false;
    const [a, b] = await Promise.all([loadPlotly(), loadPlotly()]);
    expect(a).toBe(b);
    expect(mockPlotly.attempts).toBe(1);
  });
});

describe('the loader source', () => {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const src: string = require('fs').readFileSync(
    require('path').join(__dirname, '..', 'plotlyPlugin.ts'), 'utf8');

  it('names no script on cdn.plot.ly (the CSP blocks it)', () => {
    expect(src).not.toMatch(/cdn\.plot\.ly\/plotly/);
  });

  it('still points geo figures at the bundled topojson', () => {
    expect(src).toContain('PLOTLY_TOPOJSON_URL');
  });
});
