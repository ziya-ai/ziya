/**
 * The one-line server description in the External MCP Servers header must
 * not set the header's minimum width.
 *
 * 2026-12-11: slack_mcp_server's long description widened its header past
 * the card, so the tags on the right ("sent deferred \u00b7 87.8K") were drawn
 * outside it, while a server with a short description was laid out
 * correctly.  jsdom does no layout, so this pins the style that keeps the
 * text out of the intrinsic width (width 0, min-width 100%).
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.resolve(__dirname, '..', 'MCPStatusModal.tsx'), 'utf8');

describe('MCP server header description', () => {
  const at = src.indexOf('const headline = getServerHeadline(name);');
  const text = src.slice(at, src.indexOf('{headline}', at));

  it('is the ellipsis line under the server name', () => {
    expect(at).toBeGreaterThan(-1);
    expect(text).toContain('ellipsis={{ tooltip: headline }}');
  });

  it('fills the header without widening it', () => {
    expect(text).toMatch(/width: 0\b/);
    expect(text).toContain("minWidth: '100%'");
    // The left padding must stay inside that 100%.
    expect(text).toContain("boxSizing: 'border-box'");
  });
});
