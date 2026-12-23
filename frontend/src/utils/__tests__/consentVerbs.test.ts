/**
 * The verb a path-scope rung offers (design/scope-consent.md D5): keep the
 * approval for creating new files only, or for any write.  Pure half:
 * which verb is in effect, which rule is shown, and what is POSTed.
 */
import { answerConsent, ruleFor, verbOf } from '../consentStore';
import type { ScopeRung, ToolCallPayload } from '../consentStore';

const dir: ScopeRung = {
  kind: 'dir', path: 'src', files: 3,
  rules: { conversation: 'CREATE conv', project: 'CREATE proj' },
  verbs: [
    { id: 'create', label: 'creating new files', rules: { conversation: 'CREATE conv', project: 'CREATE proj' } },
    { id: 'write', label: 'any write (create or change)', rules: { conversation: 'WRITE conv', project: 'WRITE proj' } },
  ],
};
const plain: ScopeRung = { kind: 'dir', path: 'src', rules: { conversation: 'PLAIN conv' } };
const payload: ToolCallPayload = {
  kind: 'tool_call', tool: 'file_write', op: '*', args: {}, preflight: null,
  op_rules: { conversation: 'OP conv' },
};

describe('verbOf', () => {
  it('defaults to the first (narrowest) verb the rung offers', () => {
    expect(verbOf(dir)?.id).toBe('create');
    expect(verbOf(dir, 'nonsense')?.id).toBe('create');
  });
  it('honours a verb the rung offers', () => {
    expect(verbOf(dir, 'write')?.id).toBe('write');
  });
  it('is undefined for a rung without verbs, whatever was chosen', () => {
    expect(verbOf(plain, 'write')).toBeUndefined();
    expect(verbOf(undefined, 'create')).toBeUndefined();
  });
});

describe('ruleFor with a verb', () => {
  it('shows the rule of the verb in effect', () => {
    expect(ruleFor(payload, dir, 'project')).toBe('CREATE proj');
    expect(ruleFor(payload, dir, 'project', 'write')).toBe('WRITE proj');
    expect(ruleFor(payload, dir, 'conversation', 'create')).toBe('CREATE conv');
  });
  it('still shows nothing for this call only', () => {
    expect(ruleFor(payload, dir, 'once', 'write')).toBeNull();
  });
  it('a rung without verbs keeps its own rule, then the op rule', () => {
    expect(ruleFor(payload, plain, 'conversation', 'write')).toBe('PLAIN conv');
    expect(ruleFor(payload, undefined, 'conversation', 'write')).toBe('OP conv');
  });
});

describe('answerConsent', () => {
  const sent = () => JSON.parse((global as any).fetch.mock.calls[0][1].body);
  beforeEach(() => {
    (global as any).fetch = jest.fn(async () => ({ ok: true, status: 200, json: async () => ({}) }));
  });
  it('sends the verb with an approval', async () => {
    await answerConsent('r1', 'approve', 'project', '', {}, '', 'create');
    expect(sent()).toEqual({ decision: 'approve', scope: 'project', answer: '', path_scope: '', verb: 'create' });
  });
  it('omits it when the rung offered none, and on a reject', async () => {
    await answerConsent('r1', 'approve', 'project', '', {}, 'src');
    expect(sent()).toEqual({ decision: 'approve', scope: 'project', answer: '', path_scope: 'src' });
    (global as any).fetch.mockClear();
    await answerConsent('r1', 'reject', 'project', 'no', {}, 'src', 'write');
    expect(sent()).toEqual({ decision: 'reject', scope: 'once', answer: 'no' });
  });
});
