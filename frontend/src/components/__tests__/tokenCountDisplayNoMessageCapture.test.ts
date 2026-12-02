/**
 * TokenCountDisplay must not capture the active conversation's message
 * array in its render scope.
 *
 * Every closure created in one render shares one scope object, and a
 * memoised callback kept from an older render keeps that render's whole
 * scope alive.  The component has callbacks that are replaced at different
 * times, so old scopes form a chain, one link per replacement.  When any
 * closure names `currentMessages`, every link holds the message array of
 * the conversation that was open at the time.  A heap snapshot of a tab at
 * 3.2 GB showed such scopes 345 links from the root, each holding a
 * multi-megabyte message array.
 *
 * Closures read the array through `messagesRef` instead; the variable may
 * appear only where it is declared, where the ref is assigned, and in
 * dependency arrays (which are evaluated in the render body, not captured).
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.join(__dirname, '..', 'TokenCountDisplay.tsx'), 'utf8');
const lines = src.split('\n');

const isDeclaration = (l: string) => /=\s*useActiveChat\(\)/.test(l);
const isRefAssignment = (l: string) => /messagesRef(\.current)?\s*=|useRef\(currentMessages\)/.test(l);
const isDependencyArray = (l: string) => /^\s*\}, \[[^\]]*\]\);\s*$/.test(l);
const isComment = (l: string) => /^\s*(\/\/|\*|\/\*)/.test(l);

it('names currentMessages only in its declaration, the ref assignment and dependency arrays', () => {
    const offending = lines
        .map((text, i) => ({ text, n: i + 1 }))
        .filter(({ text }) => /\bcurrentMessages\b/.test(text))
        .filter(({ text }) => !(isDeclaration(text) || isRefAssignment(text) || isDependencyArray(text) || isComment(text)))
        .map(({ text, n }) => `${n}: ${text.trim()}`);
    expect(offending).toEqual([]);
});

it('still reads the messages, through the ref', () => {
    expect(src).toMatch(/const messagesRef = useRef\(currentMessages\);/);
    expect(src).toMatch(/^\s*messagesRef\.current = currentMessages;/m);
    // The token count, the change check and the mute signature all use it.
    expect(src).toMatch(/getTokenCountForMessages\(messages\)/);
    expect(src).toMatch(/hasMessagesChanged\(messages\)/);
    expect((src.match(/messagesRef\.current\b/g) || []).length).toBeGreaterThanOrEqual(5);
});
