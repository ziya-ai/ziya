/**
 * ChatProvider must not capture streamedContentMap in its render scope.
 *
 * Every closure of one render shares one scope, and memoised callbacks kept
 * from older renders chain those scopes together.  streamedContentMap is
 * replaced on every stream flush (about seven times a second) and holds the
 * full accumulated text of each streaming conversation, so a scope that
 * captures it pins one generation of that text per link.  A heap snapshot of
 * a tab at 3.2 GB showed ChatProvider scopes 144 links from the root, each
 * retaining a 5.6 MB streamedContentMap.
 *
 * Closures read it through streamedContentMapRef.  The variable may appear
 * only where it is declared, where the ref is assigned, as the JSX prop in
 * the render body, and in comments.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');

const allowed = (l: string) =>
    /^\s*(\/\/|\*|\/\*)/.test(l)                                   // comment
    || /\[streamedContentMap, setStreamedContentMap\]\s*=\s*useState/.test(l)
    || /streamedContentMapRef(\.current)?\s*=|useRef\(streamedContentMap\)/.test(l)
    || /^\s*streamedContentMap=\{streamedContentMap\}\s*$/.test(l); // JSX prop

it('names streamedContentMap only in its declaration, the ref assignment and the JSX prop', () => {
    const offending = src.split('\n')
        .map((text, i) => ({ text, n: i + 1 }))
        .filter(({ text }) => /\bstreamedContentMap\b/.test(text) && !allowed(text))
        .map(({ text, n }) => `${n}: ${text.trim()}`);
    expect(offending).toEqual([]);
});

it('scrollToBottom still checks for streamed content, through the ref', () => {
    const at = src.indexOf('const scrollToBottom = useCallback(');
    expect(at).toBeGreaterThan(-1);
    const body = src.slice(at, src.indexOf('// STEP 3', at));
    expect(body).toMatch(/streamedContentMapRef\.current\.get\(currentConversationId\)/);
});
