/**
 * @jest-environment jsdom
 *
 * A plugin formatter that throws must not take the tool result with it.
 *
 * formatMCPOutput called the registered formatter unguarded.  A formatter
 * that built a RegExp from a search query threw on a query ending in "(",
 * the exception reached chatApi's tool_display handler ("Error parsing JSON
 * chunk"), and the event was dropped: the tool block never showed a result.
 */
import { formatMCPOutput } from '../mcpFormatter';

describe('formatMCPOutput: a plugin formatter that throws', () => {
  const saved = (window as any).FormatterRegistry;
  let errorSpy: jest.SpyInstance;

  beforeEach(() => {
    errorSpy = jest.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    (window as any).FormatterRegistry = saved;
    errorSpy.mockRestore();
  });

  const registry = (format: (...args: any[]) => any) => ({
    getFormatter: (name: string) => (name === 'mcp_InternalCodeSearch'
      ? { formatterId: 'amazon-builder', priority: 100, canFormat: () => true, format }
      : null),
  });

  it('falls back to generic formatting and names the formatter', () => {
    (window as any).FormatterRegistry = registry(() => {
      throw new SyntaxError('Invalid regular expression: /\\b(consume_events()\\b/gi: Unterminated group');
    });
    let out: any;
    expect(() => {
      out = formatMCPOutput(
        'mcp_InternalCodeSearch',
        { results: [{ filePath: 'src/consume.py' }] },
        { query: 'consume_events(' });
    }).not.toThrow();
    expect(typeof out.content).toBe('string');
    expect(JSON.stringify(out)).toContain('src/consume.py');
    expect(errorSpy).toHaveBeenCalled();
    expect(String(errorSpy.mock.calls[0][0])).toContain('amazon-builder');
  });

  it('control: a formatter that returns a result is still used', () => {
    (window as any).FormatterRegistry = registry(() => ({ content: 'FROM_PLUGIN', type: 'text' }));
    expect(formatMCPOutput('mcp_InternalCodeSearch', { results: [] }, {}).content).toBe('FROM_PLUGIN');
  });
});
