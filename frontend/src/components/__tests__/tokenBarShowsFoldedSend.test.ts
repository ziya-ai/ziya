/**
 * The token bar shows the conversation's size (it is what muting changes).
 * Past 80% the tributary fold sends a smaller prompt, and nothing on the bar
 * said so: a conversation read 111% and kept working, and an automatic
 * handoff reported 42% for a conversation the bar showed far higher.
 *
 * Seams, hop by hop: GET /handoff -> sentPressure state -> foldedSendRatio
 * -> the bar's mark, the total row's note and both tooltips; and the drawer.
 * foldedSendRatio and the mark itself are covered in
 * utils/__tests__/handoffPressure.test.ts and tokenBreakdownBar.test.tsx.
 *
 * Static: the component needs the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const read = (...p: string[]) => fs.readFileSync(path.resolve(__dirname, '..', ...p), 'utf8')
  .split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

const src = read('TokenCountDisplay.tsx');

describe('token bar: folded send', () => {
  it('the API type carries sentPressure', () => {
    expect(read('..', 'api', 'handoffApi.ts')).toMatch(/sentPressure\??: number \| null;/);
  });

  it('reads sentPressure from the handoff state and clears it with the conversation', () => {
    expect(src).toContain('setSentPressure(s.sentPressure ?? null);');
    const reset = src.match(/useEffect\(\(\) => \{[^}]*\}, \[currentConversationId\]\);/g) || [];
    expect(reset.some(r => r.includes('setSentPressure(null)'))).toBe(true);
  });

  it('derives one figure from the pair and uses it everywhere', () => {
    expect(src).toContain('const foldedSent = foldedSendRatio(serverPressure, sentPressure);');
    expect(src).toMatch(/import \{[^}]*foldedSendRatio[^}]*\} from '\.\.\/utils\/handoffPressure';/);
    expect(src).toContain('sentRatio={foldedSent}');
    expect(src).toContain('data-testid="token-sent-note"');
    // The note is the folded-map icon and the figure, not the word "sent".
    expect(src).toMatch(/import \{[^}]*FoldedMapIcon[^}]*\} from '\.\/TokenBreakdownBar';/);
    const n = src.indexOf('data-testid="token-sent-note"');
    expect(src.slice(n, n + 300)).toContain('<FoldedMapIcon />');
    expect(src.match(/\$\{zoneNote\}\$\{foldNote\}/g)).toHaveLength(2);
  });

  it('the note is drawn only when folding made the send smaller', () => {
    const i = src.indexOf('data-testid="token-sent-note"');
    expect(src.slice(i - 200, i)).toContain('foldedSent !== null &&');
    const j = src.indexOf('const foldNote =');
    expect(src.slice(j, j + 120)).toContain('foldedSent !== null');
  });

  it('the memo that renders the row re-renders when the figure changes', () => {
    const i = src.indexOf('data-testid="token-sent-note"');
    const deps = src.slice(i, i + 700);
    expect(deps).toMatch(/budgetTier, zoneNote, foldedSent, foldNote\]/);
  });

  it('each name is declared and imported once', () => {
    // A second copy of either is a redeclaration: the bundle does not compile.
    expect(src.match(/const foldedSent =/g)).toHaveLength(1);
    expect(src.match(/const foldNote =/g)).toHaveLength(1);
    expect(src.match(/foldedSendRatio[^;]*from '\.\.\/utils\/handoffPressure';/g)).toHaveLength(1);
  });

  it('the collapsed strip gets the same figure', () => {
    const i = src.indexOf('publishPanelStatus({ tokens: {');
    const block = src.slice(i, i + 700);
    expect(block).toContain('sentRatio: foldedSent,');
    expect(block).toMatch(/budgetTier, foldedSent\]\);/);
    expect(read('..', 'utils', 'panelStatus.ts')).toMatch(/sentRatio\?: number \| null;/);
  });

  it('the stylesheet has the hatch and no leftover tick', () => {
    const css = fs.readFileSync(path.resolve(__dirname, '..', '..', 'styles', 'theme-tokens.css'), 'utf8');
    expect(css).toContain('.ziya-tok-bar > .folded');
    expect(css).not.toContain('.sent-mark');
    expect(css.match(/\.ziya-tok-total \.pct \.sent \{/g)).toHaveLength(1);
  });

  it('the headline stays the conversation estimate', () => {
    const i = src.indexOf('data-testid="token-total-row"');
    expect(src.slice(i, i + 300)).toContain('fmtK(combinedTokenCount)');
  });

  it('the drawer shows the same pair', () => {
    const drawer = read('HandoffDrawer.tsx');
    expect(drawer).toContain('foldedSendRatio(state?.contextPressure, state?.sentPressure)');
    expect(drawer).toContain('after folding');
  });
});
