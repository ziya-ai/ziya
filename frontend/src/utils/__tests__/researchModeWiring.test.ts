/**
 * Seams between the research-mode store and the code that must use it
 * (design/research-modes.md, "Where the controls are").  Static, like the
 * other wiring tests: the components need the full context stack to render.
 *
 * Each hop: record -> hook -> send -> request body, and the three places
 * a mode is shown or set (footer pulldown, composer, settings dialog).
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

describe('a selected mode reaches the request', () => {
  const api = read('apis/chatApi.ts');

  it('the request body carries it beside the model pin, and only when set', () => {
    const at = api.indexOf('const payload = {');
    const payload = api.slice(at, api.indexOf("return fetch('/api/chat'", at));
    expect(payload).toContain('modelSelection: { model: modelPin.model }');   // control
    expect(payload).toContain('...(researchMode ? { researchMode } : {})');
  });

  it('the request body carries the last answer\'s stamp, except on a background turn', () => {
    const at = api.indexOf('const payload = {');
    const payload = api.slice(at, api.indexOf("return fetch('/api/chat'", at));
    expect(payload).toContain('...(previousTurnMode ? { previousTurnMode } : {})');
    expect(api).toContain('const previousTurnMode = background ? null : lastTurnStamp(messages, messages.length);');
    expect(api).toContain("import { lastTurnStamp } from '../utils/researchMode';");
  });

  it('sendPayload passes it to the first request and to the 503 retry', () => {
    expect(api.match(/resolvedModelPin, false, researchMode\)/g)?.length).toBe(2);
  });

  it('a background turn is given none', () => {
    const at = api.indexOf('export async function runBackgroundTurn');
    const body = api.slice(at, api.indexOf('async function getApiResponse', at));
    expect(body).not.toContain('researchMode');
  });

  it('useSendPayload sends the saved mode with the next question\'s choice on top, once', () => {
    const hook = read('hooks/useSendPayload.ts');
    expect(hook).toContain('useResearchMode()');
    expect(hook).toMatch(/const held = options\.reattach \? null : takeOverlay\(conversationId\);/);
    expect(hook).toMatch(/requestMode\(\{ \.\.\.saved, \.\.\.\(held \?\? \{\}\) \}\)/);
    // A reattach rejoins a running turn; it sends no request of its own.
    expect(hook).toMatch(/options\.reattach \? null : requestMode\(/);
    expect(hook).not.toContain('takeArmed(');
  });
});

describe('a saved preference survives the round trip', () => {
  it('the conversation setter saves like the model preference does', () => {
    const ctx = read('context/ChatContext.tsx');
    const at = ctx.indexOf('const setConversationResearchPreference = useCallback(');
    expect(at).toBeGreaterThan(-1);
    const body = ctx.slice(at, ctx.indexOf('const toggleMessageMute = useCallback(', at));
    expect(body).toContain('researchPreference: preference');
    expect(body).toContain('queueSave(updated, { changedIds: [conversationId] })');
    expect(ctx.match(/^\s+setConversationResearchPreference,$/gm)?.length).toBe(2);
  });

  it('folders read from the server keep the field', () => {
    const sync = read('api/folderSyncApi.ts');
    expect(sync.match(/modelPreference: g\.modelPreference \?\? null,/g)?.length).toBe(2);   // control
    expect(sync.match(/researchPreference: g\.researchPreference \?\? null,/g)?.length).toBe(2);
  });

  it('the record types declare it', () => {
    expect(read('utils/types.ts').match(/researchPreference\?:/g)?.length).toBe(2);
    expect(read('types/project.ts')).toMatch(/researchPreference\?:/);
  });
});

describe('where a mode is set and shown', () => {
  it('the footer shows effort and depth as two labelled pulldowns on their own line', () => {
    // 2026-11-23: a bare word after the model name read as the model's
    // effort setting.  Both are shown, each with its label and heading.
    const tree = read('components/FolderTree.tsx');
    expect(tree).not.toContain('RigorPulldown');
    expect(fs.existsSync(path.join(SRC, 'components/RigorPulldown.tsx'))).toBe(false);
    expect(tree.split('<FooterModePulldowns />').length - 1).toBe(1);
    // Below the model row, above the token bar.
    expect(tree.indexOf('<FooterModePulldowns />')).toBeGreaterThan(tree.indexOf('<ModelConfigButton modelId={modelId} />'));
    expect(tree.indexOf('<FooterModePulldowns />')).toBeLessThan(tree.indexOf('<TokenCountDisplay />'));
    const foot = read('components/FooterModePulldowns.tsx');
    expect(foot).toContain('Effort:');
    expect(foot).toContain('Depth:');
    expect(foot).toContain('Model effort · all conversations');
    expect(foot).toContain('Ziya research depth · next question');
  });

  it('depth offers four levels; Exhaustive is confirmed before it is armed', () => {
    const foot = read('components/FooterModePulldowns.tsx');
    expect(foot).toMatch(/const DEPTHS: Rigor\[\] = \['quick', 'standard', 'deep', 'exhaustive'\];/);
    const at = foot.indexOf('const pickDepth');
    const pick = foot.slice(at, foot.indexOf('const pickEffort', at));
    expect(pick).toContain('Modal.confirm(');
    expect(pick).toMatch(/onOk: \(\) => arm\(true\)/);
    // The other levels are for the next question (2026-12-04: a Quick
    // picked here stayed on for the conversation).
    expect(pick).toContain('void setRigor(level)');
    expect(foot).not.toContain('saveAt(');
    const hook = read('hooks/useResearchMode.ts');
    const at2 = hook.indexOf('const setRigor = useCallback(');
    const setRigor = hook.slice(at2, hook.indexOf('return {', at2));
    expect(setRigor).toContain('armOverlay(cid, held)');
    expect(setRigor).not.toMatch(/saveAt\(|setConversationResearchPreference\(/);
  });

  it('effort is shown only for a model that has it and is saved with the other settings', () => {
    const foot = read('components/FooterModePulldowns.tsx');
    expect(foot).toContain('supports_adaptive_thinking');
    expect(foot).toContain('effortSettingsBody(');
    expect(foot).toContain("fetch('/api/model-settings'");
    expect(foot).toMatch(/efforts\.length > 0 && \(/);
  });

  it('the composer shows one chip whose only control turns the mode off', () => {
    const box = read('components/SendChatContainer.tsx');
    expect(box).toContain('<ResearchComposerReminder mode={researchMode} sources={researchSources} onReset={resetResearch} />');
    expect(box).toContain('researchBorder(researchMode.rigor)');
    expect(box).toContain('{sendLabel(researchMode.rigor)}');
    // The ×: disarm, or the mode off wherever it comes from.  2026-12-04:
    // it wrote "standard" on this conversation only, so a project's Quick
    // stayed on in every conversation that inherits it.
    const at = box.indexOf('const resetResearch =');
    const reset = box.slice(at, at + 300);
    expect(reset).toContain('armResearch(false)');
    expect(reset).toContain('void turnResearchOff()');
    expect(reset).not.toContain("saveResearchAt('conversation'");
    const hook = read('hooks/useResearchMode.ts');
    const at2 = hook.indexOf('const turnOff = useCallback(');
    const off = hook.slice(at2, hook.indexOf('const setRigor = useCallback(', at2));
    for (const layer of ['l.conversation', 'l.folderPref', 'l.project']) {
      expect(off).toContain(`withoutKeys(${layer}, keys)`);
    }
    expect(off).toContain('armOverlay(cid, null)');
    const reminder = read('components/ResearchComposerReminder.tsx');
    expect(reminder).not.toMatch(/onChange|<select|Dropdown/);
    expect(reminder).toContain('onReset(key)');
    expect(reminder).toContain('isDefaultMode(mode)');
  });

  it('the mode button sits beside Send and chooses through the hook', () => {
    const box = read('components/SendChatContainer.tsx');
    const button = box.indexOf('<ResearchModeButton />');
    expect(button).toBeGreaterThan(box.indexOf('<ResearchComposerReminder'));
    expect(button).toBeLessThan(box.indexOf('{sendLabel(researchMode.rigor)}'));
    const menu = read('components/ResearchModeButton.tsx');
    expect(menu).toContain('choose(next, all, action)');
    expect(menu).toContain('Object.keys(PRESETS)');
    expect(menu).toContain('Customize ▸');
    expect(menu).toContain('Keep for this conversation');
    const hook = read('hooks/useResearchMode.ts');
    expect(hook).toMatch(/const plan = planChoice\(next, keepAll, keepAction,/);
    expect(hook).toContain('armOverlay(cid, plan.overlay)');
  });

  it('the dialog applies the selectors at the chosen scope and arms on Apply', () => {
    const modal = read('components/ModelConfigModal.tsx');
    expect(modal).toContain('<ResearchSettingsSection');
    const at = modal.indexOf('const handleApply = async () => {');
    const apply = modal.slice(at, modal.indexOf('onClose(); // Only close on successful save', at));
    expect(apply).toMatch(/await research\.onApply\(researchSel, researchScope, armExhaustiveNext\)/);
    // 2026-12-07: with the scope left on "Server default" a depth was saved
    // on the project and followed every new conversation.
    expect(modal).toContain("const researchScope: ModelScope = pinScope === 'server' ? 'conversation' : pinScope;");
    expect(modal).toMatch(/savedTo=\{researchScope === 'conversation'/);
    expect(read('components/SendChatContainer.tsx')).not.toContain('!shouldSendAsFeedback && <ResearchModeButton');
    expect(modal).toContain("'Apply and arm Exhaustive'");
    const button = read('components/ModelConfigButton.tsx');
    expect(button).toMatch(/await research\.saveAt\(scope, next\)/);
    expect(button).toMatch(/research\.arm\(arm\)/);
  });

  it('each piece is mounted or spread exactly once', () => {
    // 2026-11-23: the dialog showed the Research section twice and the
    // request payload spread researchMode twice (a diff applied twice).
    const count = (f: string, needle: string) => read(f).split(needle).length - 1;
    expect(count('components/ModelConfigModal.tsx', '<ResearchSettingsSection')).toBe(1);
    expect(count('apis/chatApi.ts', '...(researchMode ? { researchMode } : {})')).toBe(1);
    expect(count('components/SendChatContainer.tsx', '<ResearchComposerReminder')).toBe(1);
    expect(count('components/SendChatContainer.tsx', '<ResearchModeButton />')).toBe(1);
  });

  it('the section is last in the dialog, folded, and not headed "Research"', () => {
    // 2026-11-23: it sat above the endpoint and model fields, open.
    const modal = read('components/ModelConfigModal.tsx');
    const at = modal.indexOf('<ResearchSettingsSection');
    expect(at).toBeGreaterThan(modal.indexOf('Usage &amp; cost'));
    expect(at).toBeGreaterThan(modal.indexOf('name="max_input_tokens"'));
    expect(at).toBeLessThan(modal.indexOf('</Form>'));
    const section = read('components/ResearchSettingsSection.tsx');
    expect(section).toMatch(/const \[open, setOpen\] = useState\(armed\);/);
    expect(section).toContain("display: open ? undefined : 'none'");
    expect(section).toContain('Depth &amp; style');
    expect(section).not.toMatch(/>Research</);
    // Folded, the header still says what is selected.
    expect(section).toContain('data-testid="research-settings-summary"');
  });

  it('the Exhaustive description is shown only while its switch is on', () => {
    const section = read('components/ResearchSettingsSection.tsx');
    expect(section).toMatch(/\{armed && \(/);
    expect(section).toContain('Exhaustive, next question only');
  });
});

describe('the mode a turn ran at reaches its answer, the transcript and the composer', () => {
  it('useSendPayload stamps the messages it saves and notes the running turn', () => {
    const hook = read('hooks/useSendPayload.ts');
    expect(hook).toMatch(/const stamp = options\.reattach \? null : turnStamp\(\{ \.\.\.saved, \.\.\.\(held \?\? \{\}\) \}, held\);/);
    expect(hook).toContain('ac.addMessageToConversation(stampTurnMode(m, stamp), c, nonCurrent)');
    // sendPayload is given the stamping function, not the context's own.
    const at = hook.indexOf('await sendPayload(');
    const call = hook.slice(at, hook.indexOf('} finally {', at));
    expect(call).toMatch(/^\s+addMessage,$/m);
    expect(call).not.toMatch(/^\s+ac\.addMessageToConversation,$/m);
    // Noted before the send, cleared however it ends.
    expect(hook.indexOf('noteRunningTurn(conversationId, stamp)')).toBeLessThan(at);
    expect(hook.slice(hook.indexOf('} finally {', at))).toContain('noteRunningTurn(conversationId, null)');
  });

  it('the push to the server keeps every message field', () => {
    const sync = read('api/conversationSyncApi.ts');
    const at = sync.indexOf('export function conversationToServerChat');
    // To the end of the function: the next export after it.
    const body = sync.slice(at, sync.indexOf('\nexport ', at + 1));
    expect(body).toMatch(/messages: \(conv\.messages \|\| \[\]\)\.map\(\(m: any\) => \(\{\s+\.\.\.m,/);
  });

  it('a saved answer and the streaming one show the pill', () => {
    const conv = read('components/Conversation.tsx');
    expect(conv.split('<TurnModeMark mark={turnMarkFor(currentMessages, actualIndex)} />').length - 1).toBe(1);
    expect(read('components/StreamedContent.tsx'))
      .toContain('<TurnModeMark mark={liveTurn(currentMessages, currentConversationId).mark} />');
  });

  it('the note is mounted once, above the composer box', () => {
    const box = read('components/SendChatContainer.tsx');
    const note = '<TurnModeNote note={composerNote(currentMessages, currentConversationId, researchMode)} />';
    expect(box.split(note).length - 1).toBe(1);
    expect(box.indexOf(note)).toBeLessThan(box.indexOf('<ResearchComposerReminder'));
  });

  it('the transcript is not restyled by the composer\'s mode', () => {
    // 2026-12-07: an edge that came and went with the composer's depth was
    // rejected as distracting.  The comparison lives in the note alone.
    for (const f of ['components/Conversation.tsx', 'components/StreamedContent.tsx']) {
      expect(read(f)).not.toMatch(/turnEdge|composerNote|researchNow/);
    }
    const mark = read('components/TurnModeMark.tsx');
    expect(mark).not.toMatch(/borderLeft|paddingLeft/);
    expect(mark).toContain("import { DEEP, EXHAUSTIVE } from './ResearchComposerReminder';");
    expect(read('components/ResearchComposerReminder.tsx')).toMatch(/export const DEEP = /);
  });
});
