/**
 * The chat gauge says what the largest in-flight turn is made of.
 * Death report of 2026-12-08: a turn grew to 40 MB and the trail could not
 * tell inline images from large tool text.
 */
import { chatGaugeValues, IMAGE_SCAN_MIN_CHARS } from '../chatFlightGauge';

const FENCE = '`'.repeat(4);
const block = (body: string) => `\n${FENCE}tool:mcp_x|h|text\n${body}\n${FENCE}\n`;

describe('breakdown of the largest in-flight turn', () => {
  it('tool text: many blocks, no images, short lines', () => {
    const body = Array.from({ length: 4000 }, (_, i) => `line ${i} of some output`).join('\n');
    const text = block(body).repeat(4);
    expect(text.length).toBeGreaterThan(IMAGE_SCAN_MIN_CHARS);          // control: it is scanned
    const g = chatGaugeValues([], 1, new Map([['a', 'small'], ['b', text]]));
    expect(g.streamMaxTools).toBe(4);
    expect(g.streamMaxImgs).toBe(0);
    expect(g.streamMaxLineKB).toBe(0);
  });

  it('inline images: counted, and the longest line is the image', () => {
    const img = `<img src="data:image/png;base64,${'A'.repeat(300 * 1024)}" />`;
    const g = chatGaugeValues([], 1, new Map([['a', block('ok') + img + '\n' + img]]));
    expect(g.streamMaxImgs).toBe(2);
    expect(g.streamMaxTools).toBe(1);
    expect(g.streamMaxLineKB).toBeGreaterThanOrEqual(300);
  });

  it('a small turn is not scanned', () => {
    const g = chatGaugeValues([], 1, new Map([['a', block('x') + 'src="data:image']]));
    expect(g).toMatchObject({ streamMaxImgs: 0, streamMaxTools: 0, streamMaxLineKB: 0 });
  });
});
