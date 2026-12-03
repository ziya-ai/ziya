/**
 * Missing display payloads must not throw or imply successful execution.
 * Exercise the event -> saved part -> display seam, not just the formatter.
 */
import { formatMCPOutput } from '../mcpFormatter';
import { renderToolPart, toolPartFromEvent } from '../renderToolPart';

const UNAVAILABLE = 'Tool result unavailable; execution outcome unknown.';
const tools = ['search', 'file_write', 'file_read', 'run_shell_command'];

describe.each(tools)('%s with missing output', toolName => {
  it.each([undefined, null])('renders %p explicitly, live and after serialization', result => {
    const input = { path: 'probe.txt', content: 'must not look written', command: 'echo probe' };
    const part = toolPartFromEvent(
      { tool_id: 'probe', tool_name: toolName, result },
      new Map([['probe', input]]),
    );
    const formatted = formatMCPOutput(toolName, result, input);
    expect(formatted).toMatchObject({
      content: UNAVAILABLE, type: 'error', collapsed: false,
    });
    const live = renderToolPart(part, '');
    expect(live.toolName).toBe(`mcp_${toolName}`);
    expect(live.display).toContain(UNAVAILABLE);
    expect(live.display).not.toContain(input.content);
    expect(renderToolPart(JSON.parse(JSON.stringify(part)), '')).toEqual(live);
  });
});

describe('shell output keeps its payload type through rendering', () => {
  const render = (result: unknown) => renderToolPart(toolPartFromEvent(
    { tool_id: 'shell', tool_name: 'run_shell_command', result },
    new Map([['shell', { command: 'echo probe' }]]),
  ), '').display;

  it.each([
    { error: true, message: 'permission denied' },
    JSON.stringify({ error: true, message: 'permission denied' }),
  ])('keeps structured errors visible: %p', result => {
    expect(render(result)).toContain('❌ Error: permission denied');
    expect(render(result)).not.toContain('[object Object]');
  });

  it('keeps successful structured output', () => {
    expect(render({ answer: 'probe-output' })).toContain('probe-output');
  });

  it('keeps ordinary and empty string output distinct from missing output', () => {
    expect(render('probe-output')).toContain('$ echo probe\nprobe-output');
    expect(render('')).toContain('$ echo probe\n');
    expect(render('')).not.toContain(UNAVAILABLE);
  });

  it('does not prepend a second command line', () => {
    const display = render('$ echo probe\nprobe-output');
    expect(display.split('$ echo probe').length - 1).toBe(1);
  });
});
