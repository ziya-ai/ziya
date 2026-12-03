/** @jest-environment jsdom */
import { renderToolPart, toolPartFromEvent } from '../renderToolPart';

const receipt = { handle: 'tr-' + 'a'.repeat(32), total_chars: 120000,
  sha256: 'b'.repeat(64), notice: '[Retained normalized tool text: tr-' + 'a'.repeat(32) + ']\n' };

test('event receipt survives browser part serialization and a long shell echo', () => {
  const event = { tool_id: 't', tool_name: 'run_shell_command', result: receipt.notice + 'PREVIEW', retained_result: receipt };
  const part = toolPartFromEvent(event, new Map([['t', { command: 'echo ' + 'x'.repeat(15000) }]]));
  // JSON serialization is the same loss boundary as IndexedDB and chat sync.
  const reloaded = JSON.parse(JSON.stringify(part));
  const rendered = renderToolPart(reloaded, '').display;
  expect(rendered).toContain('tool:mcp_run_shell_command');
  expect(reloaded.retainedResult).toEqual(receipt);
  expect(rendered.indexOf(receipt.handle)).toBeLessThan(1000);
  expect(rendered).toContain('PREVIEW');
  expect(rendered.length).toBeLessThan(10000);
});

test('reader JSON pages remain exact rather than pretty-printed or URL-rewritten', () => {
  const body = JSON.stringify({ text: 'http://example.com/x ' + '\\"'.repeat(1000), next_offset: 2000, eof: false });
  const part = toolPartFromEvent({ tool_id: 'r', tool_name: 'tool_result_read', result: body }, new Map());
  expect(renderToolPart(part, '').display).toContain(body);
});

test('saved projection caps a full medium live result without losing its receipt', () => {
  const source = 'word value. '.repeat(2000) + 'MEDIUM_TAIL';
  const live = receipt.notice + source;
  const part = toolPartFromEvent({ tool_id: 'medium', tool_name: 'probe', result: live, retained_result: receipt }, new Map());
  const displayed = renderToolPart(JSON.parse(JSON.stringify(part)), '').display;
  expect(part.result).toBe(live);
  expect(displayed).toContain(receipt.handle);
  expect(displayed).not.toContain('MEDIUM_TAIL');
  expect(displayed.length).toBeLessThan(10300);
});

test('a retained result keeps its syntax hint, except a diff or a reader page', () => {
  const fenceInfo = (event: any) =>
    renderToolPart(toolPartFromEvent(event, new Map()), '').display.split('\n').find(l => l.includes('tool:'));
  const retained = { tool_id: 'p', tool_name: 'file_read', retained_result: receipt,
    result: receipt.notice + 'def f():\n    return 1\n' };
  expect(fenceInfo({ ...retained, syntax: 'python' })).toMatch(/tool:mcp_file_read\|[^|]*\|python$/);
  expect(fenceInfo({ ...retained, syntax: 'diff' })).toMatch(/\|text$/);
  expect(fenceInfo(retained)).toMatch(/\|text$/);
  expect(fenceInfo({ tool_id: 'r', tool_name: 'tool_result_read', syntax: 'json',
    result: '{"text":"x","eof":true}' })).toMatch(/tool:mcp_tool_result_read\|[^|]*\|text$/);
});

test('small ordinary output keeps existing formatting and gains no receipt', () => {
  const part = toolPartFromEvent({ tool_id: 'small', tool_name: 'file_read', result: 'hello' }, new Map());
  const displayed = renderToolPart(JSON.parse(JSON.stringify(part)), '').display;
  expect(displayed).toContain('\nhello\n');
  expect(displayed).not.toContain('tr-');
  expect((part as any).retainedResult).toBeUndefined();
});

test('a user-only document body never acquires retention metadata', () => {
  const body = '<!-- ziya:show_document report.md -->\nPRIVATE_BODY ' + 'private clause. '.repeat(1000);
  const part = toolPartFromEvent({ tool_id: 'doc', tool_name: 'show_document', result: body }, new Map());
  const displayed = renderToolPart(JSON.parse(JSON.stringify(part)), '').display;
  expect(displayed).toContain('PRIVATE_BODY');
  expect(displayed).not.toContain('tr-');
  expect((part as any).retainedResult).toBeUndefined();
});
