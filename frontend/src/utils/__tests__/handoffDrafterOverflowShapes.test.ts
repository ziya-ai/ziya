/**
 * The drafter fallback (HandoffDrawer.openDrafter) is taken only when
 * isContextOverflowError matches the error text the server relayed.  For a
 * BACKGROUND turn that text is the provider's own message: the executor
 * yields build_provider_error_chunk(message) ({type, content}, no tag) and
 * server.py relays {error: content, error_type: 'unknown'}, which
 * runBackgroundTurn throws as Error(content).  So the regex must accept
 * every overflow phrasing a provider can produce -- the set the server's
 * own classifier accepts (app/utils/context_debug._OVERFLOW_MARKERS, pinned
 * by tests/unit/test_context_debug_requests.py) plus the two texts the
 * Bedrock wrapper and the Anthropic pre-flight raise in place of them.
 *
 * design/context-overflow-recovery.md, "Tests that matter": error text that
 * is_context_overflow_error (server) accepts and OVERFLOW_RE (client) does
 * not, and the reverse.  FAILS against the regex of 2026-11-30.
 */
import { isContextOverflowError } from '../handoffDrafter';

// Every phrasing tests/unit/test_context_debug_requests.py says the server
// accepts.  A mismatch here means "Ask the model to draft it" ends in a red
// toast instead of the drafter conversation.
const SERVER_ACCEPTED = [
    'ValidationException: prompt is too long: 250000 tokens > 200000',
    'ValidationException: Input is too long for requested model.',
    // Bedrock Claude (app/utils/custom_bedrock.py:36): no "tokens >" and
    // no "context limit exceeded".
    'input length and `max_tokens` exceed context limit: 179563 + 64000 > 204698',
    // Bedrock / middleware (app/middleware/streaming.py:155).
    'Message exceeds the maximum number of tokens allowed',
    "This model's maximum context length is 128000 tokens",
    // OpenAI error code.
    'error code: context_length_exceeded',
    'Please reduce the length of the messages',
    // Gemini.
    'The input token count exceeds the maximum',
    // OpenAI Responses API; the server matches "context window".
    'Your input exceeds the context window of this model.',
];

// Raised by this repo's own code on an overflow, in place of the provider's
// text.  Neither side classified them before this test.
const ZIYA_RAISED = [
    // app/utils/custom_bedrock.py:293, after the extended-context retry is
    // refused too -- the normal shape for a Bedrock Claude model with
    // supports_extended_context on its first overflow.
    'Error: The selected content is too large even for extended context. Please reduce the number of files or select smaller files.',
    // app/providers/anthropic_direct.py:680, the pre-flight estimate.
    "Estimated input size (1,203,400 tokens) exceeds the model's effective limit (983,616 tokens = 1,000,000 context - 16,384 output). Try reducing the number of files in context or the number of MCP tools loaded.",
];

describe('isContextOverflowError accepts what the server relays for an overflow', () => {
    it('classifies on the relayed error_type before any text', () => {
        // The executor now tags a background turn's refusal context_size_error
        // (app/utils/provider_error_chunks.build_context_limit_chunk) and
        // runBackgroundTurn carries error_type as the thrown Error's code.
        const tagged = Object.assign(new Error('An error occurred (ValidationException)'), { code: 'context_size_error' });
        expect(isContextOverflowError(tagged)).toBe(true);
        // A tag that says something else is not an overflow, whatever the text.
        const memory = Object.assign(new Error('prompt is too long for the memory guard'), { code: 'model_memory_error' });
        expect(isContextOverflowError(memory)).toBe(false);
    });

    it.each(SERVER_ACCEPTED)('server-accepted phrasing: %s', (msg) => {
        expect(isContextOverflowError(new Error(msg))).toBe(true);
    });

    it.each(ZIYA_RAISED)('text Ziya itself raises on overflow: %s', (msg) => {
        expect(isContextOverflowError(new Error(msg))).toBe(true);
    });

    it('still refuses throttling, auth and unrelated failures (positive control for the gate)', () => {
        for (const msg of [
            'ThrottlingException: Too many tokens, please wait before trying again',
            'Too many requests, please wait before trying again',
            'ExpiredTokenException: credentials expired',
            'Background turn failed: 500',
            // A local model server's memory ceiling is not a context overflow
            // (app/utils/provider_error_chunks.py): different remedy.
            'oMLX prefill memory guard rejected this prompt: Prefill would require ~112 GB peak',
        ]) {
            expect(isContextOverflowError(new Error(msg))).toBe(false);
        }
    });
});
