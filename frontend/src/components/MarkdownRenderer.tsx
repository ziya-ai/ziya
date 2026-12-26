import React, { useState, useEffect, memo, useMemo, useCallback, useRef, useId, useLayoutEffect } from 'react';
import { useClaimCitations } from '../utils/claimCitations';
import { DOCUMENT_CAPTION_PREFIX, parseDocumentCaption } from '../utils/renderToolPart';
import { lazyWithRetry } from '../utils/lazyWithRetry';
import { d3TypeForFenceLang } from '../utils/d3FenceLang';
import { marked, Tokens } from 'marked';
import { isLatexFenceLang, latexProfileForLang } from '../constants/latexProfiles';
import { Alert, Button, message, notification, Tooltip, Collapse } from 'antd';
import { parseDiff } from 'react-diff-view';
import 'react-diff-view/style/index.css';
import { DiffLine } from './DiffLine';
import { useActiveChat } from '../context/ActiveChatContext';
import { useStreamedContent } from '../context/StreamedContentContext';
import { parseToolCall, formatToolCallForDisplay } from '../utils/toolCallParser';
import { removeThinkingTags } from '../utils/thinkingParser';
import { stripBeadRecords } from '../utils/beadRecordStrip';
import { THINKING_MARKER_RE } from '../utils/thinkingBlocks';
import type { ThinkingBlockData } from '../utils/thinkingBlocks';import { useFolderContext } from '../context/FolderContext';
import {
    SplitCellsOutlined, NumberOutlined, EyeOutlined, FileTextOutlined,
    CheckCircleOutlined, CloseCircleOutlined, CheckOutlined, UndoOutlined, DownloadOutlined,
    ExpandAltOutlined, ShrinkOutlined
} from '@ant-design/icons';
import {
    INLINE_FULL_MAX_BYTES, changedSinceShown, countLines, downloadDocument,
    fetchWholeDocument, fullDocumentMarkdown, isPartialDocument,
} from '../utils/documentDownload';
import { loadPrismLanguage, type PrismStatic } from '../utils/prismLoader';
import { useTheme } from '../context/ThemeContext';
import { sanitizeModelHtml, sanitizeMathMl, safeLinkHref } from '../utils/domSanitize';
import { escapeHtml } from '../utils/htmlSanitize';
import { remediateInlineStyleContrast } from '../utils/inlineStyleContrast';
import { coalesceInlineHtmlTokens } from '../utils/inlineHtmlCoalesce';
import { detectFileOperationSyntax, renderFileOperationSafely } from '../utils/fileOperationParser';
import { FileOperationRenderer } from './FileOperationRenderer';
import { parseMockupFence } from '../utils/mockupFence';
import { blockquoteTheme } from '../utils/blockquoteTheme';
import { repairNearMissTableSeparator } from '../utils/tableSeparatorRepair';
import { SortableTable } from './SortableTable';
import { FailedHunkList } from './FailedHunkList';
import { FileDragChip, FileDragIcon, FilePathLink, filePathFromHeader } from './FileDragChip';
import { DocumentViewer } from './DocumentViewer';
import { viewerKind } from '../utils/documentViewer';
import { fileLinkPath } from '../utils/fileLinks';
import { isDebugLoggingEnabled, debugLog } from '../utils/logUtils';
import 'katex/dist/katex.min.css';
// D-014: horizontal-overflow affordances for markdown sub-surfaces (long code
// lines, unbreakable prose/inline-code tokens, wide tables). index.css styles
// .message .message-content but sets no overflow/wrap affordance; this adds the
// missing, theme-independent rules. See styles/messageContentOverflow.css.
import '../styles/messageContentOverflow.css';
// D-015: visual affordance (left rule + muted, theme-resolved colour) for
// blockquotes inside chat messages. index.css gives blockquotes no boundary
// stroke at all, so quoted text is indistinguishable from an indented
// paragraph. See styles/blockquoteAffordance.css.
import '../styles/blockquoteAffordance.css';
// D-323: light-theme Prism token colours below the 4.5:1 text floor. The
// `.token.variable` (#e36209=3.28:1) and `.token.atrule` (#cc99cd=2.19:1)
// tokens are illegible on the light code surface; index.css/prism-tomorrow.css
// are out of scope so the corrected light values live in a writable stylesheet.
import '../styles/prismLightTokenContrast.css';
import '../styles/toolDiffApplied.css';
// D-022 (unblocks D-013/D-014 on w2-11/w2-14/w2-15): markdown table gridline
// contrast. index.css sets no border rule for `.message .message-content`
// markdown tables, so light gridlines fall to a faint UA default (~1.45:1,
// below the 3:1 boundary floor). This adds theme-resolved gridline colours
// (#6e7681 light, #8b949e dark) in a writable stylesheet.
import '../styles/messageTableGridlineContrast.css';
// The LaTeX normalisation and KaTeX options live in a dependency-free
// CommonJS module because the HTML exporter's Node subprocess requires the
// same file (see app/utils/conversation_exporter.py).  Sharing the file is
// what keeps an exported document byte-identical to what was on screen.
import {
    sanitizeMathForKatex,
    KATEX_RENDER_OPTIONS,
    katexRenderOptions,
} from '../utils/mathSanitizer';
import {
    restartStreamWithEnhancedContext,
    applyDiff,
    undoDiff,
    parseHunkStatuses
} from '../apis/chatApi';
import { extractAllFilesFromDiff, checkFilesInContext, findSupersededDiffParts, findRejectedDiffIndices, isDiffRejectedMarkerBlock } from '../utils/diffUtils';
import { formatMCPOutput, parsePythonLiteral, MEMORY_TOOL_NAMES } from '../utils/mcpFormatter';
import { MemoryCard } from './MemoryCard';
import { digestToolResult } from '../utils/toolDigest';
import { DigestPreview, ToolResultViewer, chooseBody } from './ToolDigestView';
import { TerminalPane } from './TerminalPane';
import { buildTerminalPaneModel, isTerminalTool } from '../utils/terminalPane';
import { looksLikeBlockedCommand, blockedCommandMessage, looksLikeMcpError } from '../utils/blockedCommand';
import { useShadowPresence, markShadowUsed } from '../utils/shadowPresence';
import { parseWaitStart, RUNNING_SENTINEL } from '../utils/toolWaitTimer';
import { ToolWaitElapsed } from './ToolWaitElapsed';
import { useProject } from '../context/ProjectContext';
import { useSendPayload } from '../hooks/useSendPayload';
import { useStreamingContext } from '../context/StreamingContext';
import { parseD3Spec } from '../utils/d3SpecParser';
import { escapeNestedBacktickFences, stripBareProseFences, matchFenceOpen, applyOutsideFences, applyOutsideCodeSpans, splitJsonSpecTrailingContent, upgradeNestedFences, repairAtomicFenceRuns, repairGluedFenceOpeners, isPreformattedTextToken, isFenceClosed, reabsorbLeakedTailContent, classifyFenceLines, findCodeSpans } from './fenceScanner';
import { convertLatexDelimiterDialects } from '../utils/latexDelimiterDialects';
import { convertMarkdownDialects } from '../utils/markdownDialects';
import {
    processInlineMath,
    createMathPlaceholderStore,
    decodeInlineMathMarker,
    isInlineMathMarker,
    MATH_INLINE_MARKER_PREFIX,
    MATH_INLINE_MARKER_SPLIT_RE,
} from '../utils/inlineMathClassifier';
import { protectThinkingMath, restoreThinkingMath, hasThinkingMathMarkers } from '../utils/thinkingMath';
import { THINKING_MARKED_OPTIONS } from '../utils/thinkingHtml';
import { isRawCodeRow } from '../utils/hierarchicalRowKind';
import { CompactHierarchicalList } from './CompactHierarchicalList';
import type { HierarchicalRow } from '../utils/hierarchicalGroups';
import { applyMusicDarkTheme, applyMusicLightTheme, VALID_DURATION_BASES, MIN_OCTAVE, MAX_OCTAVE } from '../utils/d3Plugins/musicPlugin';
import { groupToolTokens, groupMemberProgress, type ToolGroupToken } from '../utils/toolGroupTokens';
import { ToolGroup } from './ToolGroup';

/**
 * Split a text run into literal text and rendered inline-math, decoding each
 * base64 marker payload.
 *
 * Four call sites (paragraph, two html-token paths, text token) previously
 * duplicated this split/slice logic, and each did its own `.slice(prefix, -1)`
 * with a `.trim()`. Centralising it is what makes the encoding swappable: the
 * marker format is now known in exactly one place per direction.
 *
 * A marker whose payload fails to decode falls through to literal text rather
 * than rendering an empty MathRenderer, so corruption stays visible.
 */
const renderWithInlineMath = (text: string): React.ReactNode[] =>
    text.split(MATH_INLINE_MARKER_SPLIT_RE).map((part, i) => {
        if (part && isInlineMathMarker(part)) {
            const latex = decodeInlineMathMarker(part);
            if (latex !== null) {
                return <MathRenderer key={i} math={latex} displayMode={false} />;
            }
        }
        return part || null;
    });
/**
 * Determine whether a diff for the given language should soft-wrap long lines
 * instead of horizontal-scroll.  Wrapping is appropriate for prose
 * (markdown, plain text) where whitespace isn't load-bearing; code stays
 * `pre` so indentation and alignment remain meaningful.
 */
export function shouldWrapForLanguage(language: string | undefined): boolean {
    if (!language) return true;  // unknown extensions → treat as plain text
    const lang = language.toLowerCase();
    return lang === 'markdown' || lang === 'plaintext' || lang === 'text';
}

/**
 * Wrapper around the per-hunk horizontal-scroll container that preserves
 * the user's `scrollLeft` across re-renders.
 *
 * During streaming the inner table briefly narrows when a partial line
 * arrives — at that moment the browser clamps `scrollLeft` to the new
 * (smaller) `scrollWidth - clientWidth`.  When the table widens again
 * the next render, the clamp is permanent: the user's right-scroll is
 * gone.  We restore it by:
 *
 * 1. Recording the user's intended scroll position from real \`scroll\` events
 *    (which fire for both user input and browser-clamping; we filter the
 *    clamping case by checking that the change isn't a strict shrink).
 * 2. Watching the inner content size with a ResizeObserver and, whenever
 *    \`scrollWidth\` grows back, restoring \`scrollLeft\` to the recorded value.
 */
const HunkScrollContainer: React.FC<{
    style?: React.CSSProperties;
    overflowX?: 'auto' | 'visible';
    children?: React.ReactNode;
}> = React.memo(({ style, overflowX = 'auto', children }) => {
    const containerRef = useRef<HTMLDivElement | null>(null);
    // The scroll position the user actually intended.  Preserved across
    // re-renders so we can restore it after the browser clamps.
    const userScrollLeftRef = useRef<number>(0);

    const handleScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
        const el = e.currentTarget;
        const maxScroll = Math.max(0, el.scrollWidth - el.clientWidth);
        // Only treat this as user-intent if the position isn't pinned at
        // the new (clamped) maximum.  When the browser clamps during a
        // shrink it leaves scrollLeft === maxScroll; an actual user scroll
        // is usually < maxScroll.  Either way, recording max-equal values
        // is also safe — they'll just be re-restored on the next grow.
        if (el.scrollLeft <= maxScroll) {
            userScrollLeftRef.current = el.scrollLeft;
        }
    }, []);

    useLayoutEffect(() => {
        const el = containerRef.current;
        if (!el || typeof ResizeObserver === 'undefined') return;
        const ro = new ResizeObserver(() => {
            const wanted = userScrollLeftRef.current;
            if (wanted <= 0) return;
            const maxScroll = Math.max(0, el.scrollWidth - el.clientWidth);
            const target = Math.min(wanted, maxScroll);
            if (el.scrollLeft < target) {
                el.scrollLeft = target;
            }
        });
        // Observe the container itself; scrollWidth changes when its
        // children's intrinsic width changes, and that's reflected as a
        // size change on the scroll viewport.
        ro.observe(el);
        return () => ro.disconnect();
    }, []);

    return (
        <div
            ref={containerRef}
            className="hunk-scroll-container"
            style={{ ...style, overflowX }}
            onScroll={handleScroll}
        >
            {children}
        </div>
    );
});

// Lazy-load heavy diagram and mockup renderers.
// mermaid + vega + d3 + graphviz + drawio together account for ~4 MB of JS that most
// conversations never need.  Deferring until first diagram cuts initial parse time
// by 2-4 seconds on average connections.
const D3Renderer = lazyWithRetry(() => import('./D3Renderer').then(m => ({ default: m.D3Renderer })));
const HTMLMockupRenderer = lazyWithRetry(() => import('./HTMLMockupRenderer').then(m => ({ default: m.HTMLMockupRenderer })));
const SlidecastRenderer = lazyWithRetry(() => import('./SlidecastRenderer').then(m => ({ default: m.SlidecastRenderer })));

// Global render queue — diagrams in a conversation register here and
// wait their turn.  Processing one diagram at a time via requestIdleCallback
// keeps the UI responsive when a single assistant message contains many
// heavyweight visualizations (Vega-Lite, DrawIO, Graphviz, Mermaid, etc.).
// Streaming renders bypass the queue so live output still feels immediate.
const __diagramRenderQueue: Array<() => void> = [];
let __diagramQueueProcessing = false;
const __rIC: (cb: () => void, opts?: { timeout: number }) => number =
    (window as any).requestIdleCallback
        ? (window as any).requestIdleCallback.bind(window)
        : ((cb: () => void) => window.setTimeout(cb, 16) as unknown as number);
const __processDiagramQueue = () => {
    if (__diagramQueueProcessing) return;
    if (__diagramRenderQueue.length === 0) return;
    __diagramQueueProcessing = true;
    __rIC(() => {
        const cb = __diagramRenderQueue.shift();
        __diagramQueueProcessing = false;
        if (cb) {
            try { cb(); } catch (e) { console.warn('deferred diagram render threw:', e); }
        }
        // Yield between heavy diagram mounts (mermaid layout, vega-embed,
        // drawio parse) so scroll/input handlers can run between renders.
        if (__diagramRenderQueue.length > 0) setTimeout(__processDiagramQueue, 50);
    }, { timeout: 2000 });
};

// A diagram must never wait on unrelated startup work.  requestIdleCallback
// only fires when the main thread is IDLE, and its `timeout` option guarantees
// the callback is *scheduled*, not that it preempts running JavaScript.  During
// startup the thread is not idle for many seconds (rehydrating hundreds of
// conversations, the background folder scan), so a queued diagram would sit
// unrendered showing "Diagram queued for render…" the whole time even though
// its own work is unrelated and already complete.
//
// This deadline is the escape hatch: a plain timer fires regardless of idle
// state, so the diagram renders on schedule and only *coordination* with other
// diagrams is best-effort.  Kept above one animation frame so the common
// idle-thread case still drains through the queue in priority order.
const DIAGRAM_RENDER_DEADLINE_MS = 300;

const LazyD3Renderer = (props: React.ComponentProps<typeof D3Renderer>) => {
    const streaming = (props as any)?.isStreaming === true;
    const [ready, setReady] = React.useState<boolean>(streaming);
    React.useEffect(() => {
        if (streaming) { setReady(true); return; }
        let cancelled = false;
        let done = false;
        // Idempotent: whichever of the queue or the deadline wins, the other
        // becomes a no-op rather than a redundant state update.
        const task = () => {
            if (cancelled || done) return;
            done = true;
            setReady(true);
        };
        __diagramRenderQueue.push(task);
        __processDiagramQueue();
        const deadline = window.setTimeout(() => {
            const idx = __diagramRenderQueue.indexOf(task);
            if (idx >= 0) __diagramRenderQueue.splice(idx, 1);
            task();
        }, DIAGRAM_RENDER_DEADLINE_MS);
        return () => {
            cancelled = true;
            window.clearTimeout(deadline);
            const idx = __diagramRenderQueue.indexOf(task);
            if (idx >= 0) __diagramRenderQueue.splice(idx, 1);
        };
    }, [streaming]);
    if (!ready) {
        return (
            <div style={{
                padding: '1em', opacity: 0.6, fontSize: '0.9em',
                border: '1px dashed rgba(128,128,128,0.3)', borderRadius: 4,
                margin: '0.5em 0'
            }}>
                Diagram queued for render…
            </div>
        );
    }
    return (
        <React.Suspense fallback={<div style={{ padding: '1em', opacity: 0.5 }}>Loading diagram…</div>}>
            <D3Renderer {...props} />
        </React.Suspense>
    );
};

const DelegateLaunchButton = lazyWithRetry(() => import('./DelegateLaunchButton'));
const TaskCardLaunchButton = lazyWithRetry(() => import('./TaskCardLaunchButton'));
const { Panel } = Collapse;

// Helper function to make "Shell Configuration settings" clickable in security error messages
const makeShellConfigLinkClickable = (message: string | React.ReactNode, onOpenShellConfig?: () => void): React.ReactNode => {
    // If message is already a React node, return it as is
    if (typeof message !== 'string') {
        return message;
    }

    if (!message.includes('Shell Configuration settings')) {
        return message;
    }

    const parts = message.split('Shell Configuration settings');

    return (
        <>
            {parts[0]}
            <a
                onClick={(e) => {
                    e.preventDefault();
                    onOpenShellConfig?.();
                }}
                style={{ cursor: 'pointer', textDecoration: 'underline', color: '#1890ff', fontWeight: 500 }}
            >
                Shell Configuration settings
            </a>
            {parts[1]}
        </>
    );
};

// Thinking component for DeepSeek reasoning content
const ThinkingBlock: React.FC<{ children: React.ReactNode; isDarkMode: boolean; isStreaming?: boolean }> = ({ children, isDarkMode, isStreaming = false }) => {
    // Start expanded during streaming, collapsed when done
    const [isExpanded, setIsExpanded] = useState(isStreaming);
    const [htmlContent, setHtmlContent] = useState('');
    const contentRef = useRef<HTMLDivElement>(null);

    // Parse markdown in children if it's a string
    const isString = typeof children === 'string';

    useEffect(() => {
        if (!isString) return;
        let cancelled = false;
        const parse = async () => {
            // Unescape any escaped backticks before parsing
            const unescapedContent = (children as string).replace(/\\`\\`\\`/g, '```');
            // Lift math spans out before the markdown parser sees them.  This
            // component bypasses MarkdownRenderer's preprocessing, so without
            // this pass reasoning content rendered `$...$` as literal text.
            const { source, displayMath } = protectThinkingMath(unescapedContent);
            // walkTokens neutralises raw HTML tokens: unknown tags (a model
            // reasoning in DrawIO XML, say) are escaped so they read as
            // literal markup and stay stable between partial and complete
            // states while streaming, instead of flashing in and out of the
            // DOM on every delta.  See utils/thinkingHtml.ts.
            const result = marked.parse(source, THINKING_MARKED_OPTIONS);
            const parsed = typeof result === 'string' ? result : await result;
            const withMath = await renderThinkingMathHtml(parsed, displayMath);
            if (!cancelled) setHtmlContent(withMath);
        };
        parse();
        return () => { cancelled = true; };
    }, [children, isString]);

    // Apply Prism syntax highlighting to code blocks after HTML is rendered
    useEffect(() => {
        if (!htmlContent || !contentRef.current || !isExpanded) return;
        const codeBlocks = contentRef.current.querySelectorAll('pre > code');
        if (codeBlocks.length === 0) return;

        const highlightAll = async () => {
            for (const el of Array.from(codeBlocks)) {
                const langClass = Array.from(el.classList).find(c => c.startsWith('language-'));
                const lang = langClass ? langClass.replace('language-', '') : 'plaintext';
                try {
                    await loadPrismLanguage(lang);
                    const prism = window.Prism;
                    if (prism && prism.languages[lang]) {
                        prism.highlightElement(el);
                    }
                } catch (e) {
                    // Language not available — leave as plain text
                }
            }
        };
        highlightAll();
    }, [htmlContent, isExpanded]);

    return (
        <div className={`thinking-block ${isDarkMode ? 'dark' : 'light'}`} style={{
            border: `1px solid ${isDarkMode ? '#444' : '#ddd'}`,
            borderRadius: '8px',
            margin: '12px 0',
            backgroundColor: isDarkMode ? '#1a1a1a' : '#f8f9fa'
        }}>
            <div
                onClick={() => setIsExpanded(!isExpanded)}
                style={{
                    padding: '8px 12px',
                    cursor: 'pointer',
                    borderBottom: isExpanded ? `1px solid ${isDarkMode ? '#444' : '#ddd'}` : 'none',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '8px',
                    fontSize: '14px',
                    color: isDarkMode ? '#888' : '#666'
                }}
            >
                <span>{isExpanded ? '▼' : '▶'}</span>
                <span>🤔 Thinking...</span>
            </div>
            {isExpanded && (
                <div
                    style={{
                        padding: '12px',
                        fontSize: '13px',
                        color: isDarkMode ? '#ccc' : '#555'
                    }}
                    ref={contentRef}
                    {...(isString ? { dangerouslySetInnerHTML: { __html: htmlContent } } : { children: children })}
                />
            )}
        </div>
    );
};

// Define the status interface
interface HunkStatus {
    applied: boolean;
    alreadyApplied?: boolean;
    reason: string;
}

// Define the status type returned from the API
interface ApiHunkStatus {
    status: 'succeeded' | 'failed' | 'already_applied';
    stage?: string;
    error_details?: any;
}

// Create a global event bus for hunk status updates
const hunkStatusEventBus = new EventTarget();
const HUNK_STATUS_EVENT = 'hunkStatusUpdate';
// Add a global set to track processed window events
const processedWindowEvents = new Set<string>();
const PROCESSED_EVENTS_MAX = 200;

// Add a map to track which request ID corresponds to which diff element
const diffRequestMap = new Map<string, string>();
const DIFF_REQUEST_MAP_MAX = 500;

/**
 * Prune module-level caches to prevent unbounded memory growth.
 * Called when the active conversation changes.
 */
export function pruneRendererCaches(): void {
    processedWindowEvents.clear();
    diffRequestMap.clear();

    // Prune diffElementPaths — maps diff element IDs to file paths on each Apply click
    if (window.diffElementPaths && window.diffElementPaths.size > 500) {
        const entries = Array.from(window.diffElementPaths.entries());
        window.diffElementPaths = new Map(entries.slice(-200));
    }
    // Cap window-level registries — keep the most recent entries
    if (window.hunkStatusRegistry && window.hunkStatusRegistry.size > 500) {
        const entries = Array.from(window.hunkStatusRegistry.entries());
        window.hunkStatusRegistry = new Map(entries.slice(-200));
    }
    if (window.appliedDiffsRegistry && window.appliedDiffsRegistry.size > 500) {
        const entries = Array.from(window.appliedDiffsRegistry);
        window.appliedDiffsRegistry = new Set(entries.slice(-200));
    }
}

/**
 * Generate a stable, deterministic ID from diff content.
 * Same diff content always produces the same ID, so applied-state
 * survives component unmount/remount cycles.
 */
function stableDiffId(diffContent: string): string {
    // djb2 hash — fast and collision-resistant enough for UI keys
    let hash = 5381;
    const str = diffContent.slice(0, 2000); // cap input for performance
    for (let i = 0; i < str.length; i++) {
        hash = ((hash << 5) + hash + str.charCodeAt(i)) | 0;
    }
    // Unsigned hex for a compact, URL-safe string
    return `diff-${(hash >>> 0).toString(36)}`;
}

/**
 * Generate a stable React key for a marked token based on its type and
 * content.  Avoids index-based keys that shift when tokens are inserted
 * during streaming — which would unmount stateful components like
 * DiffToken and lose hunk-application state.
 *
 * @param dupCount disambiguation suffix for tokens with identical hashes
 */
function stableTokenKey(
    token: Tokens.Generic | TokenWithText,
    dupCount: number,
): string {
    const t = token as TokenWithText;
    const sample = (t.text || t.raw || '').slice(0, 120);
    let hash = 5381;
    for (let i = 0; i < sample.length; i++) {
        hash = ((hash << 5) + hash + sample.charCodeAt(i)) | 0;
    }
    const base = `${token.type || 'u'}-${(hash >>> 0).toString(36)}`;
    return dupCount > 0 ? `${base}-${dupCount}` : base;
}

interface ApplyChangesButtonProps {
    diff: string;
    filePath: string;
    fileIndex: number;
    diffElementId: string;
    enabled: boolean;
    isStreaming?: boolean;
    setHunkStatuses?: (updater: (prev: Map<string, HunkStatus>) => Map<string, HunkStatus>) => void;
}

interface ToolBlockProps {
    toolName: string;
    content: string;
    isDarkMode: boolean;
    toolInput?: any;
    onOpenShellConfig?: () => void;
    verified?: boolean;  // Security verification status
    verificationError?: string;  // Verification error message if failed
    /** Shown at the right of the header (the wait tools' elapsed timer). */
    headerExtra?: React.ReactNode;
}

// Diff preview for tool-block bodies (file_write patch results).
//
// Renders through the SAME path as a chat diff fence (DiffViewWrapper ->
// DiffView -> DiffLine): file header, unified/split and line-number
// controls, Prism syntax highlighting inside the add/remove colouring.  The
// earlier react-diff-view <Diff>/<Hunk> rendering drew removed and added
// lines interleaved, struck through and uncoloured, which read worse than
// the proposal diff it was meant to echo.  Every diff shown here has ALREADY
// been written to disk, so the one difference from a chat diff is the
// caption and the absence of an Apply button (readOnly).
const ToolDiffPreview: React.FC<{ diff: string; isDarkMode: boolean }> = ({ diff, isDarkMode }) => {
    // Content-addressed so hunk/element registries stay stable across
    // remounts, and distinct from any chat diff of the same text.
    const elementId = `tool-${stableDiffId(diff)}`;
    return (
        <div className="tool-diff-applied" data-testid="tool-diff-preview" style={{ padding: '8px', overflow: 'auto' }}>
            <div className="tool-diff-applied-caption">
                ✓ already written to disk — shown for review, nothing to apply
            </div>
            <ReadOnlyDiffView diff={diff} elementId={elementId} />
        </div>
    );
};

/**
 * A file shown with show_document: rendered markdown, expanded, under a
 * caption naming the path, line range, size and SHA-256.  The model never
 * saw this text (app/utils/show_document.py).  Download saves the whole
 * file; a partial range can be expanded to the whole file in place.  Both
 * read the file as it is now (utils/documentDownload.ts).
 */
const DocumentBlock: React.FC<{ content: string; isDarkMode: boolean; header: string }> = ({
    content, isDarkMode, header,
}) => {
    const { fields, body } = parseDocumentCaption(content);
    const partial = isPartialDocument(fields);
    const [full, setFull] = useState<{ markdown: string; lines: number; bytes: number; changed: boolean } | null>(null);
    const [showFull, setShowFull] = useState(false);
    const [loadingFull, setLoadingFull] = useState(false);
    const [downloading, setDownloading] = useState(false);

    const toggleFull = async () => {
        if (showFull) { setShowFull(false); return; }
        if (full) { setShowFull(true); return; }
        if (!fields.path) return;
        setLoadingFull(true);
        try {
            const doc = await fetchWholeDocument(fields.path);
            if (doc.bytes.length > INLINE_FULL_MAX_BYTES) {
                message.warning(`${fields.path} is ${doc.bytes.length.toLocaleString()} bytes, too large to show inline; use Download.`);
                return;
            }
            setFull({
                markdown: fullDocumentMarkdown(doc.text, body),
                lines: countLines(doc.text),
                bytes: doc.bytes.length,
                changed: changedSinceShown(doc, fields),
            });
            setShowFull(true);
        } catch (e) {
            message.error(`Could not read ${fields.path}: ${e instanceof Error ? e.message : String(e)}`);
        } finally {
            setLoadingFull(false);
        }
    };

    const onDownload = async () => {
        setDownloading(true);
        try {
            const r = await downloadDocument(body, fields);
            if (r.kind === 'changed') {
                message.info('The file changed since it was shown; downloaded its current contents.');
            } else if (r.kind === 'shown' && r.reason) {
                message.warning(`Could not read ${fields.path} (${r.reason}); downloaded the shown ${partial ? 'lines' : 'text'} instead.`);
            }
        } finally {
            setDownloading(false);
        }
    };

    const meta = showFull && full ? [
        `whole file, ${full.lines.toLocaleString()} lines`,
        `${full.bytes.toLocaleString()} bytes`,
    ].join(' · ') : [
        fields.lines && fields.total_lines ? `lines ${fields.lines} of ${fields.total_lines}` : '',
        fields.bytes ? `${Number(fields.bytes).toLocaleString()} bytes` : '',
        fields.sha256 ? `sha256 ${fields.sha256.slice(0, 12)}` : '',
    ].filter(Boolean).join(' · ');
    const toggleLabel = showFull ? `Show lines ${fields.lines}` : 'Show whole file';
    return (
        <div className="show-document" data-testid="show-document" data-showing={showFull ? 'full' : 'shown'} style={{
            border: `1px solid ${isDarkMode ? '#30363d' : '#d0d7de'}`,
            borderRadius: 6, margin: '8px 0',
        }}>
            <div style={{
                padding: '4px 10px', fontSize: 12, opacity: 0.85,
                borderBottom: `1px solid ${isDarkMode ? '#30363d' : '#d0d7de'}`,
                display: 'flex', alignItems: 'center', gap: 4,
            }}>
                <span style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                    {fields.path ? <FileDragIcon path={fields.path} /> : '📄 '}
                    <strong>{fields.path || header}</strong>{meta ? ` — ${meta}` : ''}
                </span>
                <span style={{ marginLeft: 'auto', flexShrink: 0, display: 'flex', gap: 2 }}>
                    {partial && fields.path && (
                        <Button type="text" size="small" aria-label={toggleLabel}
                            data-testid="show-document-toggle" loading={loadingFull}
                            icon={showFull ? <ShrinkOutlined /> : <ExpandAltOutlined />}
                            onClick={() => { void toggleFull(); }}>
                            {toggleLabel}
                        </Button>
                    )}
                    <Tooltip title={fields.path ? 'Download the whole file as it is on disk now' : 'Download the shown text'}>
                        <Button type="text" size="small" icon={<DownloadOutlined />}
                            aria-label="Download file" data-testid="show-document-download"
                            loading={downloading} onClick={() => { void onDownload(); }} />
                    </Tooltip>
                </span>
            </div>
            {showFull && full?.changed && (
                <div data-testid="show-document-changed" style={{ padding: '4px 12px', fontSize: 12, color: '#d48806' }}>
                    ⚠ This file has changed since it was shown; this is its current contents.
                </div>
            )}
            <div style={{ padding: '4px 12px' }}>
                <MarkdownRenderer markdown={showFull && full ? full.markdown : body}
                    enableCodeApply={false} isStreaming={false} isSubRender={true} />
            </div>
        </div>
    );
};

// Tools whose formatter already produces a purpose-built body (file text,
// memory cards, AST trees) keep it; the shape digest is for everything else.
const DIGEST_EXEMPT_TOOLS = new Set([
    'file_read', 'mcp_file_read', 'file_write', 'mcp_file_write', 'file_list', 'mcp_file_list',
    'ast_get_tree', 'mcp_ast_get_tree', 'ast_search', 'mcp_ast_search', 'ast_references', 'mcp_ast_references',
    'memory_propose', 'mcp_memory_propose', 'memory_save', 'mcp_memory_save',
    'show_document', 'mcp_show_document', 'get_current_time', 'mcp_get_current_time',
    'sequentialthinking', 'mcp_sequentialthinking',
]);

/**
 * Dispatches show_document to DocumentBlock and the terminal tools (shell,
 * shadow_send / wait / read) to TerminalPane; every other tool is unchanged.
 */
const ToolBlockBody: React.FC<ToolBlockProps> = (props) => {
    const [name, ...rest] = props.toolName.split('|');
    // A blocked command keeps the generic block (its security Alert), and a
    // shadow result that is not ok:true keeps the generic error rendering.
    const paneModel = useMemo(() => (
        isTerminalTool(name) && !looksLikeBlockedCommand(props.content) && !looksLikeMcpError(props.content)
            ? buildTerminalPaneModel(name, props.content, rest) : null
        // eslint-disable-next-line react-hooks/exhaustive-deps
    ), [props.toolName, props.content]);
    const shadow = useShadowPresence();
    const isRemotePane = paneModel?.kind === 'remote';
    useEffect(() => {
        if (isRemotePane) markShadowUsed(shadow.key);
    }, [isRemotePane, shadow.key]);

    if (name.replace(/^mcp_/, '') === 'show_document'
        && props.content.startsWith(DOCUMENT_CAPTION_PREFIX)) {
        const header = rest.length > 1 ? rest.slice(0, -1).join('|') : (rest[0] || '');
        // A PDF or a whole HTML file is shown as the document it is.
        const shown = parseDocumentCaption(props.content);
        const viewer = viewerKind(shown.fields);
        if (viewer) {
            return <DocumentViewer kind={viewer} fields={shown.fields} body={shown.body}
                                   isDarkMode={props.isDarkMode} />;
        }
        return <DocumentBlock content={props.content} isDarkMode={props.isDarkMode} header={header} />;
    }
    if (paneModel) {
        return <TerminalPane model={paneModel} isDarkMode={props.isDarkMode} verified={props.verified}
                             showLocalBadge={shadow.inPlay} />;
    }
    // job_wait / shadow_wait in flight: the placeholder carries when the call
    // began (utils/toolWaitTimer.ts).  The body stays the plain sentinel and
    // the header shows the time waited so far.
    const waitStart = parseWaitStart(name, props.content);
    if (waitStart !== null) {
        return <GenericToolBlock {...props} content={RUNNING_SENTINEL}
                                 headerExtra={<ToolWaitElapsed startMs={waitStart} />} />;
    }
    return <GenericToolBlock {...props} />;
};

/**
 * Every tool block, whatever draws it, inside one element marked
 * data-tool-block: the browser-print PDF export removes these when tool
 * calls are excluded (utils/pdfExport.ts).  display: contents, so the
 * wrapper has no box and the block lays out as before.
 */
const ToolBlock: React.FC<ToolBlockProps> = (props) => (
    <div data-tool-block="" style={{ display: 'contents' }}><ToolBlockBody {...props} /></div>
);
export { ToolBlock };

const GenericToolBlock: React.FC<ToolBlockProps> = ({
    toolName, content, isDarkMode, toolInput, onOpenShellConfig,
    verified: verifiedProp,
    verificationError: verificationErrorProp,
    headerExtra
}) => {
    const [isExpanded, setIsExpanded] = useState(false);
    const { ansiToHtml, containsAnsi } = useMemo(() => require('../utils/ansiToHtml'), []);
    const [renderedHtml, setRenderedHtml] = useState('');
    const [renderedHeaderHtml, setRenderedHeaderHtml] = useState('');
    const [highlightedShellOutput, setHighlightedShellOutput] = useState('');
    const [isShellHighlightLoaded, setIsShellHighlightLoaded] = useState(false);

    // Extract command/query and language from toolName if it contains encoded information
    // Format: mcp_run_shell_command|displayHeader|sh
    // Display headers for shell commands may contain pipe characters (e.g. "Shell: $ cat file | head -200"),
    // so the language hint is always the LAST segment, and we validate it looks like an actual language ID.
    const toolParts = toolName.split('|');
    const actualToolName = toolParts[0];
    // Language hint candidate is the last segment (if we have 3+ parts)
    const langCandidate = toolParts.length > 2 ? toolParts[toolParts.length - 1].trim() : '';
    // Only accept it as a language if it's a short alphanumeric identifier (e.g. "sh", "python", "json")
    // This prevents shell fragments like "-head--200" or "from-logging" from being treated as languages
    const VALID_LANG_RE = /^[a-zA-Z][a-zA-Z0-9]{0,19}$/;
    const contentLanguage = (langCandidate && VALID_LANG_RE.test(langCandidate)) ? langCandidate : '';
    // Reconstruct the display header from all middle segments (preserves pipes in shell commands)
    const encodedCommand = toolParts.length > 2
        ? toolParts.slice(1, contentLanguage ? -1 : undefined).join('|')
        : (toolParts[1] || '');

    // Define cleanToolName early for use in header
    const cleanToolName = actualToolName.replace('mcp_', '').replace(/_/g, ' ');

    // Extract query from content if this is a search tool
    const isSearchTool = actualToolName === 'mcp_InternalSearch' ||
        actualToolName === 'mcp_WorkspaceSearch' ||
        actualToolName === 'WorkspaceSearch';
    const isShellCommand = actualToolName === 'mcp_run_shell_command';

    // Load Prism highlighting for any tool that has a language hint.  Capped
    // by size: a 300 KB `cat` highlighted to ~100K spans blocked the main
    // thread for over 30 s and then sat in every layout pass of the stream.
    // Above the cap the result is shown as plain text.
    const TOOL_HIGHLIGHT_MAX_CHARS = 150_000;
    const hasSyntaxHighlighting = contentLanguage
        && contentLanguage !== 'text'
        && contentLanguage !== 'markdown'
        && content.length <= TOOL_HIGHLIGHT_MAX_CHARS;
    const queryMatch = isSearchTool && content.match(/Query:\s*\*?\*?"([^"]+)"\*?\*?/);
    const searchQuery = queryMatch ? queryMatch[1] : '';

    // Try to format the content intelligently
    const formattedOutput = useMemo(() => {
        try {
            // Check if this is already a structured tool result from the formatter
            if (content.trim().startsWith('{')) {
                const parsed = JSON.parse(content);
                if (parsed._isStructuredToolResult && parsed.hierarchicalResults) {
                    // This is already formatted with hierarchical results - use it directly
                    // Also extract verification status if present
                    return {
                        content: parsed.summary || content,
                        type: parsed.type || 'search_results',
                        collapsed: true,
                        summary: parsed.summary,
                        hierarchicalResults: parsed.hierarchicalResults,
                        layout: parsed.layout,
                        verified: parsed._verified,
                        verificationError: parsed._verificationError
                    };
                }
            }
        } catch (e) {
            // Not structured JSON, continue with regular processing
        }

        try {
            // Parse if it looks like JSON
            if (content.trim().startsWith('{') || content.trim().startsWith('[')) {
                let parsed: any;
                try {
                    parsed = JSON.parse(content);
                } catch (_jsonErr) {
                    // Backend returns Python dict repr with single quotes for
                    // file_read/file_write/file_list results.  Naive quote
                    // replacement breaks when content contains quotes (code),
                    // so extract the known fields positionally instead.
                    const pyDict = content.trim();
                    const metaDelim = "', 'metadata': '";
                    const pathDelim = "', 'path': '";
                    const metaIdx = pyDict.lastIndexOf(metaDelim);
                    const pathIdx = pyDict.lastIndexOf(pathDelim);
                    if (metaIdx > 0 && pathIdx > metaIdx) {
                        const fileContent = pyDict.substring("{'content': '".length, metaIdx);
                        const metadata = pyDict.substring(metaIdx + metaDelim.length, pathIdx);
                        const path = pyDict.substring(pathIdx + pathDelim.length, pyDict.length - 2); // strip '}
                        parsed = { content: fileContent.replace(/\\n/g, '\n'), metadata, path };
                    } else if (pyDict.startsWith("{'content': '") && pyDict.endsWith("'}")) {
                        // file_list returns only {content: ...} without metadata/path
                        const fileContent = pyDict.substring("{'content': '".length, pyDict.length - 2);
                        parsed = { content: fileContent.replace(/\\n/g, '\n') };
                    } else {
                        // Parse the Python repr properly first.  The quote-swap
                        // below silently corrupts any string value containing a
                        // quote or the words True/False/None (e.g. memory prose).
                        try {
                            parsed = parsePythonLiteral(pyDict);
                        } catch (_) { /* not a Python literal — try the legacy swap */ }
                        // Legacy fallback: general single-quote-to-double-quote approach
                        // for non-file tool results that use simple Python dicts
                        try {
                            if (!parsed) parsed = JSON.parse(content
                                .replace(/'/g, '"')
                                .replace(/True/g, 'true')
                                .replace(/False/g, 'false')
                                .replace(/None/g, 'null'));
                        } catch (_) { /* give up — fall through to plain text */ }
                    }
                }
                if (parsed) return formatMCPOutput(actualToolName, parsed, toolInput, {
                    defaultCollapsed: true,
                    maxLength: 10000
                });
            }
        } catch (e) {
            // Not JSON, continue with regular processing
        }

        // Builtin tools (file_*, ast_*, memory_propose/save) may return
        // text the parse above could not handle.  Route through
        // formatMCPOutput so tool-specific formatters build a proper summary
        // (or memory card) instead of the generic fallback.
        const FILE_TOOL_NAMES = new Set([
            'file_read', 'mcp_file_read', 'file_write', 'mcp_file_write',
            'file_list', 'mcp_file_list', 'ast_get_tree', 'mcp_ast_get_tree',
            'ast_search', 'mcp_ast_search', 'ast_references', 'mcp_ast_references',
            'memory_propose', 'mcp_memory_propose', 'memory_save', 'mcp_memory_save',
        ]);
        if (FILE_TOOL_NAMES.has(actualToolName)) {
            return formatMCPOutput(actualToolName, content, toolInput, {
                defaultCollapsed: true,
                maxLength: 10000
            });
        }

        // For non-JSON content, create a simple formatted output
        const shouldCollapse = content.length > 500 || content.split('\n').length > 15;
        return {
            content,
            type: 'text' as const,
            collapsed: shouldCollapse,
            summary: shouldCollapse ? `Output (${content.length} chars, ${content.split('\n').length} lines)` : undefined
        };
    }, [toolName, content]);

    // Extract verification status from formatted output or use props (AFTER formattedOutput is defined)
    const verified = verifiedProp !== undefined ? verifiedProp : formattedOutput.verified;
    const verificationError = verificationErrorProp || formattedOutput.verificationError;

    // Whether the raw body is on screen.  A collapsed block shows only the
    // digest preview, so the highlight and markdown effects below wait for
    // the first expand.  They used to run on mount for every tool result in
    // history and keep the full HTML string in state, unseen.
    const shouldShowCollapsed = formattedOutput.collapsed !== false
        && (formattedOutput.summary || formattedOutput.content.length > 500);
    const bodyShown = !shouldShowCollapsed || isExpanded;

    // Check if content should be rendered as markdown (contains markdown formatting)
    const shouldRenderAsMarkdown = useMemo(() => {
        // Serialized JSON (a tool result like a Slack/conversation dump) must
        // never be markdown-parsed. Such a blob starts with '[' or '{' and can
        // contain a substring that triggers catastrophic backtracking in
        // marked's inline link tokenizer (link.exec() never returns, pegging
        // the main thread — an unrecoverable UX freeze). '[' alone is a poor
        // "is markdown" signal precisely because every JSON array matches it.
        const trimmed = content.trimStart();
        if (trimmed.startsWith('[') || trimmed.startsWith('{')) {
            try {
                JSON.parse(content);
                return false; // valid JSON → render as plain/structured text, not markdown
            } catch {
                // Not parseable JSON (e.g. truncated); fall through, but the
                // size cap below still protects against a large hostile blob.
            }
        }
        // Hard size cap: never hand an oversized blob to the markdown lexer.
        if (content.length > 50000) return false;
        // ReDoS guard. marked's `link` and `reflink` inline rules backtrack
        // exponentially only when THREE conditions hold together: a paragraph
        // has a '[' that never completes as '](' or '][', it has runs of 3+
        // backticks, and it has enough of them. Measured lex times with a
        // dangling '[' present, by run width and run count n:
        //   width 1: flat 0-6ms through n=24 (codespans tokenize cleanly)
        //   width 3: n=12 3ms, n=20 3656ms, n=24 129456ms
        //   width 6: n=8 44ms, n=12 33443ms
        // With no dangling '[' every width is flat at any n. So single-backtick
        // spans are irrelevant and must NOT be counted -- doing so flags
        // ordinary prose (e.g. "[1, 2, 3]" beside a few code spans) and
        // needlessly demotes it to plain text. A cap of 8 runs of 3+ backticks
        // sits below the cliff for both width 3 and width 6.
        const MIN_WIDE_BACKTICK_RUNS = 8;
        const WELL_FORMED_LINK = /!?\[[^\[\]\n]*\](\([^\s)]*\)|\[[^\]\n]*\])/g;
        for (const para of content.split(/\n\s*\n/)) {
            if (!para.includes('[')) continue;
            const wideRuns = para.match(/`{3,}/g);
            if (!wideRuns || wideRuns.length < MIN_WIDE_BACKTICK_RUNS) continue;
            // Strip complete links; a '[' left over cannot close, which is
            // the state that makes the tokenizer backtrack exponentially.
            if (para.replace(WELL_FORMED_LINK, '').includes('[')) return false;
        }
        return content.includes('**') || content.includes('[') || content.includes('###') || content.includes('<a href');
    }, [content]);

    // Render markdown content to HTML
    useEffect(() => {
        if (shouldRenderAsMarkdown && bodyShown) {
            const result = marked.parse(content, { breaks: true, gfm: true });
            if (typeof result === 'string') {
                // Tool results carry fetched pages, files and MCP payloads:
                // sanitize before the (constant) dark-mode link styling is added.
                let styledHtml = sanitizeModelHtml(result);
                if (isDarkMode) {
                    // Add inline styles to links for dark mode readability
                    styledHtml = styledHtml.replace(
                        /<a href=/g,
                        '<a style="color: #58a6ff; text-decoration: none;" onmouseover="this.style.color=\'#79c0ff\'; this.style.textDecoration=\'underline\';" onmouseout="this.style.color=\'#58a6ff\'; this.style.textDecoration=\'none\';" href='
                    );
                }
                // Reduce excessive spacing from multiple consecutive line breaks
                styledHtml = styledHtml
                    .replace(/<p><\/p>/g, '') // Remove empty paragraphs
                    .replace(/(<\/p>)\s*<p>/g, '$1<p>') // Tighten spacing between paragraphs
                    .replace(/(<h3[^>]*>.*?<\/h3>)\s+/g, '$1\n') // Reduce space after headers
                    .replace(/<br>\s*<br>/g, '<br>'); // Remove double line breaks

                setRenderedHtml(styledHtml);
            } else {
                result.then(html => {
                    let styledHtml = sanitizeModelHtml(html);
                    if (isDarkMode) {
                        styledHtml = styledHtml.replace(/<a href=/g, '<a style="color: #58a6ff; text-decoration: none;" onmouseover="this.style.color=\'#79c0ff\'; this.style.textDecoration=\'underline\';" onmouseout="this.style.color=\'#58a6ff\'; this.style.textDecoration=\'none\';" href=');
                    }
                    styledHtml = styledHtml
                        .replace(/<p><\/p>/g, '')
                        .replace(/(<\/p>)\s*<p>/g, '$1<p>')
                        .replace(/(<h3[^>]*>.*?<\/h3>)\s+/g, '$1\n')
                        .replace(/<br>\s*<br>/g, '<br>');
                    setRenderedHtml(styledHtml);
                });
            }
        }
    }, [content, shouldRenderAsMarkdown, bodyShown]);

    // Render markdown in header text for proper formatting.  Only the
    // hierarchical-results header shows it; the old `content` fallback
    // inline-parsed the whole payload of every other tool result.
    useEffect(() => {
        const headerText = formattedOutput.hierarchicalResults?.length
            ? (formattedOutput.summary || formattedOutput.content)
            : '';
        if (headerText && typeof headerText === 'string') {
            // Use parseInline for header text to avoid block elements
            const result = marked.parseInline(headerText, { breaks: false, gfm: true });
            if (typeof result === 'string') {
                setRenderedHeaderHtml(sanitizeModelHtml(result));
            } else {
                result.then(h => setRenderedHeaderHtml(sanitizeModelHtml(h)));
            }
        } else {
            setRenderedHeaderHtml('');
        }
    }, [formattedOutput.summary, formattedOutput.content, formattedOutput.hierarchicalResults]);

    // Extract command/query information for display in header
    const getToolSummary = () => {
        // If we have encoded command from the lang attribute, use it
        if (encodedCommand) {
            // Check if it's a shell command
            if (encodedCommand.includes(': $ ')) {
                return `🔧 ${encodedCommand}`;
            }
            // Check if it's a search query
            if (searchQuery) {
                return `🔍 ${cleanToolName}: "${searchQuery}"`;
            }
            // For workspace search, try to extract query from the encoded command
            if (encodedCommand.toLowerCase().includes('workspacesearch:')) {
                const queryFromCommand = encodedCommand.split(':').slice(1).join(':').trim();
                return `🔍 ${cleanToolName}: "${queryFromCommand}"`;
            }
            // Check if it's a search query from encoded command
            if (encodedCommand.includes(': "')) {
                return `🔍 ${encodedCommand}`;
            }
            // Check if it's multiple parameters
            if (encodedCommand.endsWith(': multiple')) {
                return `🛠️ ${encodedCommand}`;
            }
            // Generic display
            return `🛠️ ${encodedCommand}`;
        }

        // Fallback: extract from content or show generic tool name
        return `🛠️ ${cleanToolName}`;
    };
    // `file write: Docs/x.md` / `file read: …` headers name a project file;
    // offer it as a draggable chip so the file itself can be dropped into
    // another application.
    const headerFilePath = filePathFromHeader(encodedCommand);

    // Destructure formatted output and compute cleanContent before any early returns,
    // so the useEffect below (which is a hook) always runs in the same order.
    const { content: formattedContent, summary } = formattedOutput;
    const renderAsDiff = (formattedOutput as any).renderAs === 'diff';
    const hierarchicalResults = formattedOutput.hierarchicalResults;

    // Don't clean tool markers - they're already properly formatted by the backend
    // Aggressive cleaning corrupts diffs, code blocks, and template literals
    const cleanContent = formattedContent.trim();

    // Shape digest (utils/toolDigest.ts): headline, chips and facts derived
    // from the payload rather than its first 200 bytes.  Diffs, memory cards,
    // hierarchical search results and the exempt tools keep their own bodies.
    const digestEligible = !hierarchicalResults && !renderAsDiff
        && (formattedOutput as any).renderAs !== 'memory'
        && !['error', 'search_results', 'html_content'].includes(formattedOutput.type)
        && !DIGEST_EXEMPT_TOOLS.has(actualToolName);
    const digest = useMemo(
        () => (digestEligible ? digestToolResult(actualToolName, content) : null),
        [digestEligible, actualToolName, content]);
    // Even an exempt tool gets a digest-shaped preview (first line + a few
    // more) when collapsed; it is computed from the formatted text.
    const previewDigest = useMemo(
        () => digest ?? digestToolResult('', cleanContent),
        [digest, cleanContent]);

    // Prism syntax highlighting: run on the *formatted* content (cleanContent),
    // not the raw tool output, so that file_read results get highlighted
    // after the formatter extracts the actual file text from the wrapper dict.
    useEffect(() => {
        if (hasSyntaxHighlighting && bodyShown) {
            const loadHighlighting = async () => {
                try {
                    const prismLang = contentLanguage === 'sh' ? 'bash' : contentLanguage;
                    await loadPrismLanguage(prismLang);
                    const prism = window.Prism;
                    if (prism && prism.languages[prismLang]) {
                        const highlighted = prism.highlight(cleanContent, prism.languages[prismLang], prismLang);
                        setHighlightedShellOutput(highlighted);
                    }
                } catch (error) {
                    console.warn(`Failed to load ${contentLanguage} highlighting:`, error);
                }
                setIsShellHighlightLoaded(true);
            };
            loadHighlighting();
        }
    }, [hasSyntaxHighlighting, contentLanguage, cleanContent, bodyShown]);

    // A shell-policy refusal (anchored at the start of the message): a result
    // that merely QUOTES the sentinel, such as a file_write echoing a test
    // fixture, is an ordinary result.  See utils/blockedCommand.ts.
    const isSecurityError = looksLikeBlockedCommand(content);
    const securityErrorMessage = isSecurityError ? blockedCommandMessage(content) : content;

    // Check if this is an MCP tool error
    const isMCPError = looksLikeMcpError(content);

    // If this is a security error, render it with special styling
    if (isSecurityError) {
        return (
            <Alert
                message="🚫 Command Blocked"
                description={makeShellConfigLinkClickable(securityErrorMessage, onOpenShellConfig)}
                type="warning"
                showIcon
                style={{ margin: '16px 0', border: '2px solid #faad14', whiteSpace: 'pre-line' }}
            />
        );
    }

    if (isMCPError) {
        return (
            <Alert
                message="MCP External Error"
                description={content}
            />
        );
    }

    // memory_propose / memory_save: render the memory card instead of tool chrome.
    const memoryCard = (formattedOutput as any).memory;
    if ((formattedOutput as any).renderAs === 'memory' && memoryCard) {
        return <MemoryCard data={memoryCard} isDarkMode={isDarkMode} verified={verified === true} />;
    }


    // Color scheme based on tool type
    const getToolColors = () => {
        if (isShellCommand) {
            return {
                bg: isDarkMode ? '#0f1419' : '#f8f9fa',
                border: isDarkMode ? '#1e2328' : '#e9ecef',
                headerBg: isDarkMode ? '#1e2328' : '#e9ecef',
                headerText: isDarkMode ? '#7dd3fc' : '#0369a1',
                contentText: isDarkMode ? '#e2e8f0' : '#1e293b'
            };
        } else {
            return {
                bg: isDarkMode ? '#1a1a2e' : '#f0f4f8',
                border: isDarkMode ? '#2d2d44' : '#cbd5e0',
                headerBg: isDarkMode ? '#2d2d44' : '#cbd5e0',
                headerText: isDarkMode ? '#a78bfa' : '#6b46c1',
                contentText: isDarkMode ? '#e2e8f0' : '#1e293b'
            };
        }
    };

    const colors = getToolColors();

    // One hierarchical row's body, shared by the default and compact layouts.
    const renderHierarchicalBody = (result: HierarchicalRow) => isRawCodeRow(result) ? (
        <pre style={{
            margin: 0,
            padding: '12px',
            backgroundColor: isDarkMode ? '#0d1117' : '#f6f8fa',
            borderRadius: '4px',
            overflow: 'auto',
            maxHeight: '400px',
            fontSize: '12px',
            lineHeight: '1.5'
        }}>
            <code className={`language-${result.language}`}>{result.content}</code>
        </pre>
    ) : (
        <div
            style={{
                margin: 0,
                padding: '12px',
                fontSize: '13px',
                lineHeight: '1.4'
            }}
            // ASR F-026: marked v16 has no built-in sanitizer; result.content is tool output.
            dangerouslySetInnerHTML={{ __html: sanitizeModelHtml(marked.parse(result.content, { breaks: true, gfm: true }) as string) }}
        />
    );

    // Render hierarchical results if available (e.g., workspace search)
    if (hierarchicalResults && hierarchicalResults.length > 0) {
        return (
            <div style={{
                backgroundColor: colors.bg,
                border: `2px solid ${colors.border}`,
                borderRadius: '12px',
                margin: '16px 0',
                overflow: 'hidden',
                fontFamily: 'Monaco, Menlo, "Ubuntu Mono", monospace',
                fontSize: '14px',
                boxShadow: isDarkMode
                    ? '0 4px 6px -1px rgba(0, 0, 0, 0.3), 0 2px 4px -1px rgba(0, 0, 0, 0.2)'
                    : '0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)'
            }}>
                <div style={{
                    backgroundColor: colors.headerBg,
                    padding: '8px 16px',
                    borderBottom: `1px solid ${colors.border}`,
                    color: colors.headerText,
                    fontWeight: 'bold',
                    fontSize: '12px',
                    letterSpacing: '0.5px'
                }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                        <span>{verified === true && '🔐 '}{getToolSummary()}
                            {headerFilePath && <FileDragChip path={headerFilePath} isDarkMode={isDarkMode} />}</span>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                            {(renderedHeaderHtml || summary) && (
                                renderedHeaderHtml ? (
                                    <span style={{ fontSize: '11px', opacity: 0.7, fontWeight: 'normal' }}
                                        dangerouslySetInnerHTML={{ __html: renderedHeaderHtml }}
                                    />
                                ) : (
                                    <span style={{ fontSize: '11px', opacity: 0.7, fontWeight: 'normal' }}>{summary}</span>
                                )
                            )}
                        </div>
                    </div>
                </div>

                {(formattedOutput as any).layout === 'compact' ? (
                    <CompactHierarchicalList
                        rows={hierarchicalResults}
                        renderBody={renderHierarchicalBody}
                        colors={colors}
                    />
                ) : (
                <div style={{ padding: '8px' }}>
                    <Collapse
                        ghost
                        bordered={false}
                        style={{
                            backgroundColor: 'transparent',
                            color: colors.contentText
                        }}
                    >
                        {hierarchicalResults.map((result, index) => (
                            <Panel
                                header={
                                    <span style={{
                                        color: colors.contentText,
                                        fontSize: '13px',
                                        fontWeight: '500'
                                    }}>
                                        {result.title}
                                    </span>
                                }
                                key={index}
                                style={{
                                    borderBottom: index < hierarchicalResults.length - 1 ? `1px solid ${colors.border}` : 'none',
                                    marginBottom: '4px'
                                }}
                            >
                                {renderHierarchicalBody(result)}
                            </Panel>
                        ))}
                    </Collapse>
                </div>
                )}
            </div>
        );
    }

    // The expanded raw body; also the Raw tab of the digest viewer.
    const rawBody = renderAsDiff ? (
        <ToolDiffPreview diff={cleanContent} isDarkMode={isDarkMode} />
    ) : hasSyntaxHighlighting && isShellHighlightLoaded && highlightedShellOutput ? (
        <pre style={{
            margin: 0,
            padding: '16px',
            color: colors.contentText,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            overflow: 'auto'
        }}>
            <code className={`language-${contentLanguage === 'sh' ? 'bash' : contentLanguage}`} dangerouslySetInnerHTML={{ __html: highlightedShellOutput }} />
        </pre>
    ) : shouldRenderAsMarkdown ? (
        <div style={{
            padding: '16px',
            color: colors.contentText,
            overflow: 'auto',
            fontSize: '14px',
            lineHeight: '1.3'
        }}
            dangerouslySetInnerHTML={{ __html: renderedHtml }}
        />
    ) : (
        containsAnsi(cleanContent) ? (
            <pre style={{
                margin: 0,
                padding: '16px',
                color: colors.contentText,
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
                overflow: 'auto'
            }}>
                <code dangerouslySetInnerHTML={{ __html: ansiToHtml(cleanContent, isDarkMode ? 'dark' : 'light') }} />
            </pre>
        ) : (
            <pre style={{
                margin: 0,
                padding: '16px',
                color: colors.contentText,
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
                overflow: 'auto'
            }}>
                {cleanContent}
            </pre>
        )
    );
    const bodyMode = chooseBody(digest, !!shouldShowCollapsed);
    // Header-right: size and type from the digest, else the formatter's summary.
    const byline = digest?.byline ?? summary;

    return (
        <div style={{
            backgroundColor: colors.bg,
            border: `2px solid ${colors.border}`,
            borderRadius: '12px',
            margin: '16px 0',
            overflow: 'hidden',
            fontFamily: 'Monaco, Menlo, "Ubuntu Mono", monospace',
            fontSize: '14px',
            boxShadow: isDarkMode
                ? '0 4px 6px -1px rgba(0, 0, 0, 0.3), 0 2px 4px -1px rgba(0, 0, 0, 0.2)'
                : '0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)'
        }}>
            <div style={{
                backgroundColor: colors.headerBg,
                padding: '8px 16px',
                borderBottom: `1px solid ${colors.border}`,
                color: colors.headerText,
                fontWeight: 'bold',
                fontSize: '12px',
                letterSpacing: '0.5px'
            }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                    <span>{verified === true && '🔐 '}{getToolSummary()}
                        {headerFilePath && <FileDragChip path={headerFilePath} isDarkMode={isDarkMode} />}</span>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                        {headerExtra}
                        {shouldShowCollapsed && (
                            <div style={{
                                marginLeft: 'auto',
                                fontSize: '11px',
                                opacity: 0.7,
                                cursor: 'pointer',
                                fontWeight: 'normal'
                            }} onClick={(e) => {
                                e.stopPropagation();
                                setIsExpanded(!isExpanded);
                            }}>
                                {isExpanded ? '▼ Collapse' : '▶ Expand'} {byline && `(${byline})`}
                            </div>
                        )}
                    </div>
                </div>
            </div>

            {shouldShowCollapsed && !isExpanded ? (
                <div style={{ color: colors.contentText }}>
                    <DigestPreview digest={previewDigest} isDarkMode={isDarkMode} onExpand={() => setIsExpanded(true)} />
                </div>
            ) : bodyMode === 'viewer' && digest ? (
                <div style={{ color: colors.contentText }}>
                    <ToolResultViewer digest={digest} isDarkMode={isDarkMode} raw={rawBody} />
                </div>
            ) : (
                rawBody
            )}
        </div>
    );
};


export type RenderPath = 'full' | 'prismOnly' | 'diffOnly' | 'raw';

// Define the Change types to match react-diff-view's internal types
type ChangeType = 'normal' | 'insert' | 'delete';

interface BaseChange {
    content: string;
    type: ChangeType;
    isInsert?: boolean;
    isDelete?: boolean;
    isNormal?: boolean;
    lineNumber?: number;
    oldLineNumber?: number;
    newLineNumber?: number;
}

// Define our own Hunk interface to match react-diff-view's structure
interface BaseHunk {
    content: string;
    oldStart: number;
    oldLines: number;
    newStart: number;
    newLines: number;
    changes: BaseChange[];
    isPlain?: boolean;
    oldLineNumber?: number;
    newLineNumber?: number;
}

// Define our extended hunk type that includes status
interface ExtendedHunk extends BaseHunk {
    status?: HunkStatus;
}

interface BaseToken {
    type: string;
    raw?: string;
}

interface TokenWithText extends BaseToken {
    text: string;
    lang?: string;
    tokens?: TokenWithText[];
    task?: boolean;
    checked?: boolean;
    toolName?: string;
}

interface ErrorBoundaryProps {
    children: React.ReactNode;
    fallback?: React.ReactNode;
    type?: 'graphviz' | 'code';
}

interface ErrorBoundaryState {
    hasError: boolean;
}

declare global {
    interface Window {
        Prism: PrismStatic;
        diffElementPaths?: Map<string, string>;
        diffViewType?: 'unified' | 'split';
        diffShowLineNumbers?: boolean;
        diffDisplayMode?: 'raw' | 'pretty';
        hunkStatusRegistry: Map<string, Map<string, HunkStatus>>;
        appliedDiffsRegistry: Set<string>;
    }
}

type ErrorType = 'graphviz' | 'code' | 'unknown';

class ErrorBoundary extends React.Component<
    ErrorBoundaryProps,
    ErrorBoundaryState> {
    constructor(props) {
        super(props);
        this.state = { hasError: false };
    }


    static getDerivedStateFromError(error) {
        return { hasError: true };
    }

    componentDidCatch(error, errorInfo) {
        const errorType: ErrorType = this.props.type || 'unknown';
        console.error(`${errorType} rendering error:`, error, errorInfo);
    }

    render() {
        if (this.state.hasError) {
            if (this.props.type === 'graphviz') {
                return this.props.fallback || (
                    <div>Something went wrong rendering the diagram.</div>
                );
            }
            if (this.props.type === 'code') {
                return this.props.fallback || (
                    <pre><code>Error rendering code block</code></pre>
                );
            }
            return (
                <div>Something went wrong rendering the diagram.</div>
            );
        }

        return this.props.children;
    }
}

export const DisplayModes = ['raw', 'pretty'] as const;
export type DisplayMode = typeof DisplayModes[number];
export interface DiffViewProps {
    diff: string;
    viewType: 'split' | 'unified';
    initialDisplayMode: DisplayMode;
    showLineNumbers: boolean;
    fileIndex?: number;
    elementId: string;
    forceRender?: boolean;
    /**
     * Whether the MESSAGE that owns this diff is still streaming.  Threaded
     * down from the owning MarkdownRenderer rather than read from context:
     * both the global boolean and per-conversation Set membership describe the
     * CURRENT turn, and so wrongly gate settled diffs in earlier turns.
     */
    isStreaming?: boolean;
    /**
     * Show the diff only: no Apply button and no hunk status bar.  For a
     * change something else performs (a file_write awaiting approval in the
     * consent panel), where "apply" would be a second, unapproved write.
     */
    readOnly?: boolean;
}

interface DiffControlsProps {
    displayMode: 'raw' | 'pretty';
    viewType: 'split' | 'unified';
    showLineNumbers: boolean;
    onDisplayModeChange: (mode: 'raw' | 'pretty') => void;
    onViewTypeChange: (type: 'split' | 'unified') => void;
    onLineNumbersChange: (show: boolean) => void;
    fileTitle?: string;
}

const DiffControls = memo(({
    displayMode,
    viewType,
    showLineNumbers,
    fileTitle,
    onDisplayModeChange,
    onViewTypeChange,
    onLineNumbersChange
}: DiffControlsProps) => {
    const { isDarkMode } = useTheme();
    const [isHovered, setIsHovered] = useState(false);

    const handleDisplayModeChange = (value: any) => {
        const newMode = value as DisplayMode;
        onDisplayModeChange(newMode);
    };

    return (
        <div
            className="diff-view-controls"
            onMouseEnter={() => setIsHovered(true)}
            onMouseLeave={() => setIsHovered(false)}
            style={{
                backgroundColor: isDarkMode ? '#1f1f1f' : '#fafafa',
                display: 'flex',
                justifyContent: 'flex-end',
                alignItems: 'center',
                width: '100%',
                padding: '4px 8px',
                gap: '8px',
                borderBottom: `1px solid ${isDarkMode ? '#303030' : '#e8e8e8'}`,
                opacity: isHovered ? 1 : 0.7,
                transition: 'opacity 0.3s ease',
                zIndex: 10
            }}>
            <div style={{
                flex: 1,
                textAlign: 'left',
                fontWeight: 'bold',
                fontSize: '14px',
                overflow: 'hidden',
                textOverflow: 'ellipsis'
            }}>{fileTitle}</div>
            {displayMode === 'pretty' && (
                <>
                    <Button
                        type={showLineNumbers ? "primary" : "default"}
                        size="small"
                        icon={<NumberOutlined />}
                        onClick={() => onLineNumbersChange(!showLineNumbers)}
                        title={showLineNumbers ? "Hide Line Numbers" : "Show Line Numbers"}
                        style={{ padding: '0 8px', minWidth: '32px', height: '24px' }}
                    />
                </>
            )}
            {/* Unified/Split view toggle button - only show in pretty mode */}
            {displayMode === 'pretty' && (
                <Button
                    type={viewType === 'split' ? "primary" : "default"}
                    size="small"
                    icon={<SplitCellsOutlined />}
                    onClick={() => {
                        const newViewType = viewType === 'unified' ? 'split' : 'unified';
                        window.diffViewType = newViewType;
                        onViewTypeChange(newViewType);
                    }}
                    title={viewType === 'unified' ? "Split View" : "Unified View"}
                    style={{ padding: '0 8px', minWidth: '32px', height: '24px', marginRight: '8px' }}
                />
            )}
            <Button
                type="default"
                size="small"
                icon={displayMode === 'raw' ? <EyeOutlined /> : <FileTextOutlined />}
                onClick={() => {
                    const newMode = displayMode === 'pretty' ? 'raw' : 'pretty';
                    window.diffDisplayMode = newMode;
                    handleDisplayModeChange(newMode);
                }}
                title={displayMode === 'raw' ? "Switch to Pretty View" : "Switch to Raw View"}
                style={{ padding: '0 8px', minWidth: '32px', height: '24px' }}
            />
        </div>
    );
});

// Helper function to fix Haiku-style diffs that are missing unified diff headers
const fixHaikuStyleDiff = (diff: string): string => {
    const lines = diff.split('\n');
    const result: string[] = [];

    // Extract file path from git header
    // Handle both standard format and malformed Gemini format  
    const gitHeaderMatch = lines[0].match(/diff --git (?:a\/)?([^\/]*(?:\/[^\/]*)*) (?:b\/)?(.*)$/);
    if (!gitHeaderMatch) {
        return diff; // Can't fix without git header
    }

    const filePath = gitHeaderMatch[2] || gitHeaderMatch[1];

    // Add git header
    result.push(lines[0]);

    // Add missing unified diff headers
    result.push(`--- a/${filePath}`);
    result.push(`+++ b/${filePath}`);

    // Process the rest of the lines
    let i = 1;
    while (i < lines.length) {
        const line = lines[i];

        // Skip any existing headers that might be malformed
        if (line.startsWith('---') || line.startsWith('+++') || line.startsWith('index ')) {
            i++;
            continue;
        }

        // Handle hunk headers - fix incomplete ones
        if (line.startsWith('@@')) {
            // Check if this is a Haiku-style incomplete hunk header
            const hunkMatch = line.match(/^@@\s+-(\d+),(\d+)\s+\+(\d+),(\d+)\s+@@(.*)$/);
            if (hunkMatch) {
                result.push(line);
            } else {
                // Try to fix malformed hunk headers
                const partialMatch = line.match(/^@@\s+-(\d+),?\s*(\d*)\s+\+?(\d+),?\s*(\d*)\s*@@?(.*)$/);
                if (partialMatch) {
                    const [, oldStart, oldCount, newStart, newCount, context] = partialMatch;
                    const fixedLine = `@@ -${oldStart},${oldCount || '1'} +${newStart},${newCount || '1'} @@${context || ''}`;
                    result.push(fixedLine);
                } else {
                    result.push(line);
                }
            }
        } else {
            // Regular content line - preserve as is
            result.push(line);
        }

        i++;
    }

    const fixedDiff = result.join('\n');
    console.log('🔧 Fixed Haiku-style diff:', fixedDiff.substring(0, 200) + '...');
    return fixedDiff;
};

/**
 * Validate and fix parsed diff files to prevent crashes from undefined hunks/changes
 */
const validateAndFixParsedFiles = (parsedFiles: any[]): any[] => {
    if (!parsedFiles || !Array.isArray(parsedFiles)) {
        return [];
    }

    return parsedFiles.map(file => {
        // Ensure file has hunks array
        if (!file.hunks || !Array.isArray(file.hunks)) {
            return { ...file, hunks: [] };
        }

        // Filter out invalid hunks and ensure each hunk has changes
        const validHunks = file.hunks.filter(hunk => {
            return hunk && Array.isArray(hunk.changes) && hunk.changes.length > 0;
        });

        return {
            ...file,
            hunks: validHunks
        };
    }).filter(file => file.hunks.length > 0);
};

/**
 * Safe wrapper around react-diff-view's parseDiff.
 * parseDiff can throw internally when it encounters malformed hunks
 * (e.g. accessing .changes on an undefined hunk object).
 * This wrapper catches those errors and returns an empty array
 * so callers can fall back to raw rendering.
 */
const safeParseDiff = (diffText: string): any[] => {
    try {
        return parseDiff(diffText);
    } catch (error) {
        if (process.env.NODE_ENV === 'development') {
            console.warn('safeParseDiff: parseDiff threw internally:', error);
        }
        return [];
    }
};

// Helper function to check if this is a deletion diff
const isDeletionDiff = (content: string) => {
    const lines = content.split('\n');
    // Check that 'deleted file mode' appears as an actual line (not in diff content)
    const hasDeletedFileMode = lines.some(line =>
        line.trim().startsWith('deleted file mode') && !line.startsWith('+') && !line.startsWith('-')
    );
    // Check that '+++ /dev/null' appears as an actual header line
    const hasDevNullTarget = lines.some(line =>
        line.trim() === '+++ /dev/null' || line.trim() === '+++ b/dev/null'
    );

    return content.includes('diff --git') && hasDeletedFileMode && hasDevNullTarget;
};

// A hunk header carrying a real unified-diff range, e.g. "@@ -12,7 +12,9 @@".
const VALID_HUNK_HEADER = /^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@/;

/**
 * Decide whether a HEADERLESS continuation diff block (one with no
 * "diff --git"/"--- a/"/"+++ b/" headers of its own) is safe to chain to the
 * previous headed diff's file.
 *
 * We can only verify a chain assumption against real file content at apply
 * time (server-side); it is not reachable in this synchronous render pass.
 * So the conservative rule is:
 *   - PURE-ADD bodies (every body line is "+", blank, or "\") make no claim
 *     about existing file content and are safe to chain.
 *   - Bodies containing "-" removals or " " context lines assert what the
 *     target file currently contains. We cannot verify that here, so we drop
 *     the continuation assumption rather than point an Apply button at a file
 *     the block may not actually match.
 *
 * `text` is the block body with any leading "@@ ..." hunk-header line removed.
 */
const isPureAddContinuation = (text: string): boolean => {
    const bodyLines = text.split('\n')
        .filter(l => l !== '' && !l.startsWith('\\'));
    if (bodyLines.length === 0) return false;
    return bodyLines.every(l => l.startsWith('+'));
};

/**
 * Given the texts of consecutive ```diff blocks in document order, synthesize
 * the missing "diff --git"/"--- a/"/"+++ b/" (and placeholder "@@") headers for
 * headerless CONTINUATION blocks so each parses standalone and associates with
 * the right file.
 *
 * A block is "headed" if it carries a "diff --git" line or bare "--- a/PATH" /
 * "+++ b/PATH" unified headers; its path anchors subsequent headerless blocks.
 * Intervening prose between blocks does NOT break the chain (callers pass only
 * diff-token texts, in order) — the model frequently narrates between fixes to
 * the same file. Continuation blocks starting with a valid @@ -N,N +N,N @@
 * header are merged unconditionally (apply-time validation covers correctness).
 * Bare hunk bodies without a numeric @@ header are only merged when pure-add
 * (see isPureAddContinuation); otherwise the assumption is dropped.
 *
 * Pure + exported so the chaining/association behavior is unit-testable.
 */
export const chainHeaderlessContinuationDiffs = (blockTexts: string[]): string[] => {
    let lastHeadedDiffPath: string | null = null;
    let lastHeadedIdx: number | null = null;
    const result = [...blockTexts];
    for (let i = 0; i < blockTexts.length; i++) {
        const original = blockTexts[i];
        const text = (original || '').trimStart();
        if (!text) continue;
        const hasDiffGitHeader = text.startsWith('diff --git ') ||
            text.split('\n').slice(0, 3).some(l => l.startsWith('diff --git '));
        const minusMatch = text.match(/^--- a\/(\S+)/m);
        const plusMatch = text.match(/^\+\+\+ b\/(\S+)/m);
        if (hasDiffGitHeader) {
            // Prefer the b/ (post-image) path when both are present.
            const pathMatch = text.match(/^diff --git a\/(\S+) b\/(\S+)/m);
            if (pathMatch) lastHeadedDiffPath = pathMatch[2] || pathMatch[1];
            lastHeadedIdx = i;
            continue;
        }
        if (plusMatch || minusMatch) {
            // Headed only by ---/+++ : self-sufficient, but record its path.
            lastHeadedDiffPath = (plusMatch && plusMatch[1]) ||
                (minusMatch && minusMatch[1]) || lastHeadedDiffPath;
            lastHeadedIdx = i;
            continue;
        }
        if (lastHeadedDiffPath === null || lastHeadedIdx === null) continue;
        // Headerless continuation: starts with "@@ ..." OR directly with hunk
        // body lines ("+"/"-"/" ") when the model drops the @@ marker too.
        const startsWithAt = text.startsWith('@@');
        // If the block starts with a well-formed numeric hunk header
        // (@@ -N,N +N,N @@), the apply pipeline can validate correctness at
        // apply time using the explicit line numbers. Chain it unconditionally.
        const startsWithValidHunkHeader = startsWithAt && VALID_HUNK_HEADER.test(text);
        // For bare hunk bodies (no @@ header, or @@ without numeric range),
        // we can only safely chain pure-add blocks where there is nothing to
        // verify against the existing file content.
        const gateBody = startsWithAt
            ? text.split('\n').slice(1).join('\n')
            : text;
        if (!startsWithValidHunkHeader && !isPureAddContinuation(gateBody)) {
            // Cannot verify context lines here and not a pure add — drop the
            // assumption rather than point Apply at a potentially wrong file.
            continue;
        }
        // Merge this continuation hunk into the headed block so the result is
        // one diff with multiple hunks rather than N separate diffs. Set this
        // block to '' so the call site can absorb (skip) its render slot.
        if (startsWithValidHunkHeader || startsWithAt) {
            // Block already carries an @@ line — numeric (validated at apply
            // time) or a section hint (filled by synthesizeMissingHunkHeaders
            // later). Append directly; prepending a bare "@@" placeholder here
            // would inject a spurious empty hunk before the existing @@ line.
            result[lastHeadedIdx] = result[lastHeadedIdx].trimEnd() + '\n' + text;
        } else {
            // Pure-add bare body with NO @@ at all — prepend a placeholder @@
            // so synthesizeMissingHunkHeaders() can fill in real line counts.
            result[lastHeadedIdx] = result[lastHeadedIdx].trimEnd() + '\n@@\n' + text;
        }
        result[i] = '';
    }
    return result;
};

// Synthesize valid numeric hunk headers for "context-anchored" diffs whose
// @@ lines carry only a section hint (e.g. "@@ def list") and no
// -old,count +new,count range. react-diff-view's parseDiff requires a numeric
// range to render; without it the entire diff falls back to raw text and never
// reaches the apply pipeline (no Apply button). We cannot know the real start
// line of a headerless hunk, so we emit a 1-based placeholder range with
// correct line counts and preserve the original hint as the section heading —
// the heading is what the apply pipeline later uses to scope context matching.
const synthesizeMissingHunkHeaders = (diff: string): string => {
    const lines = diff.split('\n');
    const hasMalformedHunk = lines.some(l => l.startsWith('@@') && !VALID_HUNK_HEADER.test(l));
    if (!hasMalformedHunk) return diff;

    const out: string[] = [];
    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        if (line.startsWith('@@') && !VALID_HUNK_HEADER.test(line)) {
            // Pull any section hint out of the bare "@@ ... [@@]" marker.
            const hint = line.replace(/^@@+/, '').replace(/@@.*$/, '').trim();
            // Count old/new lines in the hunk body (until the next hunk/file).
            let oldCount = 0;
            let newCount = 0;
            for (let j = i + 1; j < lines.length; j++) {
                const b = lines[j];
                if (b.startsWith('@@') || b.startsWith('diff --git')) break;
                // Trailing newline artifact from split() — ignore.
                if (b === '' && j === lines.length - 1) continue;
                const marker = b[0];
                if (marker === '+') newCount++;
                else if (marker === '-') oldCount++;
                else if (b.startsWith('\\')) { /* "\ No newline" — counts for neither */ }
                else { oldCount++; newCount++; } // context (incl. blank lines)
            }
            // Mark the synthesized range with a ZIYA_NOPOS sentinel so the apply
            // pipeline knows the -1,N start line is a placeholder (not a real
            // position) and must locate the hunk by context, bypassing the
            // MAX_OFFSET gate. The section hint is preserved after the marker.
            out.push(`@@ -1,${oldCount} +1,${newCount} @@ ZIYA_NOPOS${hint ? ` ${hint}` : ''}`);
        } else {
            out.push(line);
        }
    }
    return out.join('\n');
};

const normalizeGitDiff = (rawDiff: string): string => {
    // Repair context-anchored hunk headers ("@@ def foo") that lack a numeric
    // range before any further normalization or parsing happens.
    const diff = synthesizeMissingHunkHeaders(rawDiff);
    // because LLMs tend to ignore instructions and get lazy
    if (diff.startsWith('diff --git') || diff.match(/^---\s+\S+/m) || diff.includes('/dev/null') ||
        diff.match(/^@@\s+-\d+/m)) {
        const lines: string[] = diff.split('\n');

        // Handle XX placeholder patterns in hunk headers
        // Convert @@ -XX,X +XX,X @@ to @@ -1,1 +1,1 @@ for parseDiff compatibility
        for (let i = 0; i < lines.length; i++) {
            const xxPatternMatch = lines[i].match(/^@@\s+-XX,X\s+\+XX,X\s+@@/);
            if (xxPatternMatch) {
                console.log('🔧 DIFF-PARSE: Converting XX placeholder hunk header to valid format');
                lines[i] = lines[i].replace(/@@\s+-XX,X\s+\+XX,X\s+@@/, '@@ -1,1 +1,1 @@');
            }
            // Also handle single-number variant: @@ -XX +XX @@
            const xxSingleMatch = lines[i].match(/^@@\s+-XX\s+\+XX\s+@@/);
            if (xxSingleMatch) {
                lines[i] = lines[i].replace(/@@\s+-XX\s+\+XX\s+@@/, '@@ -1 +1 @@');
            }
        }

        const normalizedLines: string[] = [];

        // Check if this is a properly formatted diff
        const hasDiffHeaders = lines.some(line =>
            (line.startsWith('---') || line.startsWith('+++'))
        ) && (
                lines.some(line => line.startsWith('--- a/') || line.startsWith('+++ b/')) ||
                lines.some(line => line.startsWith('--- /dev/null')) // Support new file diffs
            );
        const hasHunkHeader = lines.some(line =>
            /^@@\s+-\d+,?\d*\s+\+\d+,?\d*\s+@@/.test(line) ||
            /^@@\s+-\d+,\d+\s+\+\d+,\d+\s+@@/.test(line) ||
            /^@@\s+-\d+,\d+\s+@@/.test(line) ||
            /^@@\s+-XX,X\s+\+XX,X\s+@@/.test(line) // Accept XX placeholder format
        );

        // Check for Haiku-style diffs that have git headers but missing unified diff headers
        const hasGitHeader = lines.some(line => line.startsWith('diff --git'));
        const hasHunkHeaders = lines.some(line => line.startsWith('@@'));

        if ((hasDiffHeaders && hasHunkHeader) || (hasGitHeader && hasHunkHeaders && !hasDiffHeaders)) {
            // Handle Haiku-style diffs that are missing unified diff headers
            if (hasGitHeader && hasHunkHeaders && !hasDiffHeaders) {
                return fixHaikuStyleDiff(diff);
            }
            return diff;  // Return original diff if it's properly formatted
        }

        // Extract file path from unified diff headers if present
        let filePath = '';
        for (const line of lines) {
            const unifiedMatch = line.match(/^(?:---|\+\+\+)\s+(?:[ab]\/)?(.+)$/);
            if (unifiedMatch) {
                filePath = unifiedMatch[1];
                break;
            }
        }

        // If no path found from unified headers, try git diff header
        if (!filePath) {
            // Handle both standard format and malformed Gemini format
            const gitMatch = lines[0].match(/diff --git (?:a\/)?([^\/]*(?:\/[^\/]*)*) (?:b\/)?(.*)$/);
            if (gitMatch && gitMatch[1]) {
                filePath = gitMatch[1];
            }
        }

        if (!filePath) {
            return diff;  // Return original if we can't parse the git diff line
        }

        // If we have a diff --git line but missing proper headers, add them
        if (!hasDiffHeaders) {
            // Insert headers after the diff --git line
            lines.splice(1, 0,
                `--- a/${filePath}`,
                `+++ b/${filePath}`
            );
        }

        let addCount = 0;
        let removeCount = 0;
        let contextCount = 0;

        // Always keep the diff --git line
        normalizedLines.push(lines[0]);

        // Count lines and collect content
        const contentLines = lines.slice(1).filter(line => {
            if (line.startsWith('diff --git') || line.startsWith('index ')) {
                return false;
            }
            if (line.startsWith('---') || line.startsWith('+++')) {
                return false;
            }
            if (line.startsWith('@@')) {
                // Normalize hunk headers with leading zeros or incomplete format
                const normalizedHunk = line.replace(/^@@\s+-0*(\d+),?(\d*)\s+\+?0*(\d+),?(\d*)\s*@@?.*$/,
                    (match, oldStart, oldCount, newStart, newCount) => {
                        const oldLines = oldCount || '1';
                        const newLines = newCount || '1';
                        return `@@ -${oldStart},${oldLines} +${newStart},${newLines} @@`;
                    });
                return true; // Always include hunk headers (normalized or not)
            }
            // Check for +/- anywhere in the leading whitespace
            const trimmed = line.trimStart();
            if (trimmed.startsWith('+')) {
                addCount++;
                return true;
            }
            if (trimmed.startsWith('-')) {
                removeCount++;
                return true;
            }
            // Handle case where +/- might be preceded by spaces
            const indentMatch = line.match(/^[\s]*([-+])/);
            if (indentMatch) {
                if (indentMatch[1] === '+') addCount++;
                if (indentMatch[1] === '-') removeCount++;
                return true;
            }
            // Context line (non-empty or empty — both are kept)
            contextCount++;
            return true;
        });

        // Find and normalize any hunk headers in the content
        const normalizedContentLines = contentLines.map(line => {
            if (line.startsWith('@@')) {
                return line.replace(/^@@\s+-0*(\d+),?(\d*)\s+\+?0*(\d+),?(\d*)\s*@@?.*$/,
                    (match, oldStart, oldCount, newStart, newCount) => {
                        const oldLines = oldCount || '1';
                        const newLines = newCount || '1';
                        return `@@ -${oldStart},${oldLines} +${newStart},${newLines} @@`;
                    });
            }
            return line;
        });

        // Add hunk header
        const existingHunkHeaders = normalizedContentLines.filter(line => line.startsWith('@@'));
        if (existingHunkHeaders.length > 0) {
            normalizedLines.push(...existingHunkHeaders);
        } else {
            normalizedLines.push(`@@ -1,${removeCount + contextCount} +1,${addCount + contextCount} @@`);
        }

        // Add content lines, preserving +/- and adding spaces for context
        normalizedContentLines.filter(line => !line.startsWith('@@')).forEach(line => {
            const trimmed = line.trimStart();
            if (trimmed.startsWith('+') || trimmed.startsWith('-')) {
                // For indented +/- lines, preserve only the content indentation
                const marker = trimmed[0];
                const content = trimmed.slice(1);
                normalizedLines.push(`${marker}${content}`);
            } else {
                // Handle case where +/- might be preceded by spaces
                const indentMatch = line.match(/^[\s]*([-+])(.*)/);
                if (indentMatch) {
                    normalizedLines.push(`${indentMatch[1]}${indentMatch[2]}`);
                } else {
                    normalizedLines.push(` ${line.trim()}`);
                }
            }
        });

        return normalizedLines.join('\n');
    }
    return diff;
};

// Shared language detection function - moved here so it can be used in both diff rendering and code block fixing
const detectLanguage = (filePath: string): string => {
    if (!filePath || filePath === '/dev/null') return 'plaintext';

    // Handle paths that might have git prefixes
    let cleanPath = filePath;
    if (cleanPath.startsWith('a/') || cleanPath.startsWith('b/')) {
        cleanPath = cleanPath.substring(2);
    }

    if (!cleanPath) return 'plaintext';

    const extension = cleanPath.split('.').pop()?.toLowerCase();

    const languageMap: { [key: string]: string } = {
        'js': 'javascript',
        'jsx': 'javascript',
        'ts': 'typescript',
        'tsx': 'typescript',
        'swift': 'swift',
        'objectivec': 'objectivec',
        'objc': 'objectivec',
        'metal': 'c',
        'py': 'python',
        'rb': 'ruby',
        'php': 'php',
        'java': 'java',
        'go': 'go',
        'rs': 'rust',
        'cpp': 'cpp',
        'c': 'clike',
        'cs': 'csharp',
        'css': 'css',
        'html': 'markup',
        'xml': 'markup',
        'md': 'markdown',
        'sh': 'bash',
        'bash': 'bash'
    };
    return languageMap[extension || ''] || 'plaintext';
};

const DiffView: React.FC<DiffViewProps> = ({ diff, viewType, initialDisplayMode, showLineNumbers, elementId, fileIndex, isStreaming: isMessageStreaming = false, readOnly = false }) => {
    const [isLoading, setIsLoading] = useState(true);
    const { isDarkMode } = useTheme();
    const parsedFilesRef = useRef<any[]>([]);
    const [parseError, setParseError] = useState<boolean>(false);
    const [fallbackHighlighted, setFallbackHighlighted] = useState<string | null>(null);
    const lastValidDiffRef = useRef<string | null>(null);
    const { isStreaming: isGlobalStreaming, streamingConversations, currentConversationId } = useStreamingContext();
    const [instanceHunkStatusMap, setInstanceHunkStatusMap] = useState<Map<string, HunkStatus>>(new Map());
    const [statusUpdateCounter, setStatusUpdateCounter] = useState<number>(0);
    const [errorMessage, setErrorMessage] = useState<string | null>(null);
    const [displayMode, setDisplayMode] = useState<DisplayMode>(window.diffDisplayMode || 'pretty'); // Use window setting
    const diffRef = useRef<string>(diff);
    const forceRenderRef = useRef<boolean>(false);

    // Use a stable ID that doesn't change on re-renders
    // BUT: must update when elementId changes (e.g. conversation switch reuses
    // this component with a new conversation-scoped elementId).
    const diffIdRef = useRef<string>(elementId || stableDiffId(diff));
    if (elementId && diffIdRef.current !== elementId) {
        diffIdRef.current = elementId;
    }
    const diffId = diffIdRef.current;

    // Flag to prevent rendering during streaming
    const isStreamingRef = useRef<boolean>(false);
    // Store the diff in a ref to avoid unnecessary re-renders
    useEffect(() => {
        diffRef.current = diff;
    }, [diff]);

    // Force render during streaming
    useEffect(() => {
        forceRenderRef.current = isGlobalStreaming;
        return () => { forceRenderRef.current = false; };
    }, [isGlobalStreaming]);

    // Initialize global registry if needed
    useEffect(() => {
        // Initialize the global registry if it doesn't exist
        window.diffElementPaths = window.diffElementPaths || new Map();
        window.hunkStatusRegistry = window.hunkStatusRegistry || new Map();
        window.appliedDiffsRegistry = window.appliedDiffsRegistry || new Set();

        // Restore hunk statuses from global registry on mount.
        // Because diffId is now content-based (stable), this finds
        // previously stored statuses even after unmount/remount.
        if (window.hunkStatusRegistry.has(diffId)) {
            const existingStatuses = window.hunkStatusRegistry.get(diffId);
            if (existingStatuses && existingStatuses.size > 0) {
                setInstanceHunkStatusMap(new Map(existingStatuses));
                setStatusUpdateCounter(prev => prev + 1);
            }
        }

    }, []);

    // Listen for hunk status updates
    useEffect(() => {
        const handleStatusUpdate = (event: Event) => {
            if (!isStreamingRef.current) {
                console.log("DiffView received hunk status update event");
                setStatusUpdateCounter(prev => prev + 1);
            }
        };
        hunkStatusEventBus.addEventListener(HUNK_STATUS_EVENT, handleStatusUpdate);

        return () => {
            hunkStatusEventBus.removeEventListener(HUNK_STATUS_EVENT, handleStatusUpdate);
        };
    }, []);

    // Function to update hunk statuses from API response
    const updateHunkStatuses = useCallback((hunkStatuses: Record<string, any>, targetDiffId: string = diffId, force: boolean = false) => {
        if (!hunkStatuses) return;
        if (!diff) return;
        console.log(`Updating hunk statuses for ${targetDiffId} (we are ${diffId})`, hunkStatuses);

        try {
            const files = safeParseDiff(diff);
            files.forEach((file, fileIndex) => {
                file.hunks.forEach((hunk, hunkIndex) => {
                    // Create a key for this hunk
                    const hunkKey = `0-${hunkIndex}`;

                    // Get the hunk ID (1-based)
                    const hunkId = hunkIndex + 1;

                    // Check if we have status for this hunk
                    if (hunkStatuses[hunkId]) {
                        const status = hunkStatuses[hunkId];
                        console.log(`Updating status for hunk #${hunkId}:`, status);
                        // Update the status in our local map
                        setInstanceHunkStatusMap(prev => {
                            const newMap = new Map(prev);

                            // Build the status object first
                            const hunkStatus: HunkStatus = {
                                applied: status.status === 'succeeded' || status.status === 'already_applied',
                                alreadyApplied: status.status === 'already_applied',
                                reason: status.status === 'failed'
                                    ? 'Failed in ' + status.stage + ' stage'
                                    : status.status === 'already_applied'
                                        ? 'Already applied'
                                        : 'Successfully applied'
                            };
                            newMap.set(hunkKey, hunkStatus);

                            // Also update the global registry
                            if (!window.hunkStatusRegistry.has(diffId)) {
                                window.hunkStatusRegistry.set(diffId, new Map());
                            }
                            const registryMap = window.hunkStatusRegistry.get(diffId);
                            if (registryMap) {
                                registryMap.set(hunkKey, hunkStatus);

                                // Only trigger re-render if not streaming or if forced
                                if (!isStreamingRef.current || force) setStatusUpdateCounter(prev => prev + 1);
                            }

                            return newMap;
                        });
                        // Update will happen in the renderHunks function
                    };
                });
            });
        } catch (error) {
            const errorMsg = error instanceof Error ? error.message : String(error);
            console.error("Error updating hunk statuses:", errorMsg);
        }
    }, [diff, diffId]);

    // Listen for window-level hunk status updates with data, but don't update during streaming
    useEffect(() => {
        const handleWindowStatusUpdate = (event: CustomEvent) => {
            if (!event.detail) return;
            console.log("DiffView received window hunk status update with data:", event.detail);

            // Check if this update is for our diff element
            let isForThisDiff = false;

            // Also check if the request ID maps to our diff ID
            if (event.detail.requestId && (diffRequestMap.get(event.detail.requestId) === diffId || event.detail.targetDiffElementId === diffId)) {
                isForThisDiff = true;
                console.log(`direct match for diffId ${diffId}`);

                // Apply the hunk statuses directly to our component state
                if (event.detail.hunkStatuses) {
                    Object.entries(event.detail.hunkStatuses).forEach(([hunkId, status]) => {
                        updateHunkStatuses({ [hunkId]: status }, diffId);
                    });
                }

                // Call updateHunkStatuses with the provided data
                // Only update if not streaming or if this is a completion event
                const isCompletionEvent = event.detail.isCompletionEvent === true;
                updateHunkStatuses(event.detail.hunkStatuses || {}, diffId, isCompletionEvent);

                // Force re-render only if not streaming or if this is a completion event
                if (!isStreamingRef.current || isCompletionEvent) {
                    setStatusUpdateCounter(prev => prev + 1);
                }
            }
        };

        window.addEventListener('hunkStatusUpdate', handleWindowStatusUpdate as unknown as EventListener);

        return () => {
            window.removeEventListener('hunkStatusUpdate', handleWindowStatusUpdate as unknown as EventListener);
        };
    }, [updateHunkStatuses, diffId]);


    useEffect(() => {
        const parseAndSetFiles = () => {
            try {
                const normalizedDiff = normalizeGitDiff(diff);
                let parsedFiles = validateAndFixParsedFiles(
                    safeParseDiff(normalizedDiff)
                );

                // Fix incorrectly parsed deletion diffs - check ALL parsed files
                if (parsedFiles.length > 0 && isDeletionDiff(diff)) {
                    parsedFiles = parsedFiles.map(file => ({
                        ...file,
                        type: 'delete' as const
                    }));
                }

                // After all parsing attempts, check if we have valid, renderable files/hunks
                if (!parsedFiles || parsedFiles.length === 0 ||
                    !parsedFiles[0].hunks || parsedFiles[0].hunks.length === 0) {
                    // If not, it's effectively a parse error for rich rendering purposes
                    if (process.env.NODE_ENV === 'development') {
                        console.warn('DiffView - Parse failed: No valid files/hunks found');
                    }
                    setParseError(true);
                    parsedFilesRef.current = []; // Ensure ref is also empty
                } else {
                    parsedFilesRef.current = parsedFiles;
                    setParseError(false);
                }

                // If we have a unified diff without git headers, try to extract the file path
                if (parsedFiles.length > 0 && !parsedFiles[0].oldPath && !parsedFiles[0].newPath) {
                    const lines = diff.split('\n');
                    for (const line of lines) {
                        if (line.startsWith('--- a/')) {
                            parsedFiles[0].oldPath = line.substring(6);
                        } else if (line.startsWith('--- /dev/null')) {
                            // This is a new file diff - set type but leave oldPath undefined
                            // so the "Create:" label will be shown
                            parsedFiles[0].type = 'add';
                        } else if (line.startsWith('+++ b/')) {
                            parsedFiles[0].newPath = line.substring(6);
                            break;
                        }
                    }
                }

                // Special handling for deletion diffs
                if (parsedFiles.length === 0 && isDeletionDiff(diff)) {
                    const match = diff.match(/--- a\/(.*)\n/);
                    if (match) {
                        const filePath = match[1];
                        parsedFiles = [{
                            type: 'delete',
                            oldPath: filePath,
                            newPath: '/dev/null',
                            oldRevision: 'HEAD',
                            newRevision: '0000000',
                            oldEndingNewLine: true,
                            newEndingNewLine: true,
                            oldMode: '100644',
                            newMode: '000000',
                            similarity: 0,
                            hunks: [{
                                content: diff,
                                oldStart: 1,
                                oldLines: diff.split('\n').filter(line => line.startsWith('-')).length,
                                newStart: 0,
                                newLines: 0,
                                changes: diff.split('\n')
                                    .filter(line => line.startsWith('-') && !line.startsWith('---'))
                                    .filter(line => line.trim().length > 0)
                                    .map((line, index: number) => ({
                                        type: 'delete' as const,
                                        content: line.slice(1),
                                        isDelete: true,
                                        isInsert: false,
                                        isNormal: false,
                                        lineNumber: index + 1,
                                        oldLineNumber: index + 1,
                                        newLineNumber: undefined
                                    }))
                            }]
                        }];
                    }
                }
                // Check if we have valid, renderable hunks
                if (parsedFiles && parsedFiles.length > 0 && parsedFiles[0].hunks && parsedFiles[0].hunks.length > 0) {
                    // We have a valid diff structure - update the reference and clear parse error
                    parsedFilesRef.current = parsedFiles;
                    lastValidDiffRef.current = diff; // Store this as our last valid diff
                    setParseError(false);
                } else if (lastValidDiffRef.current && isStreamingRef.current) {
                    // During streaming, if parsing fails but we have a previous valid state, keep using it
                    setParseError(false); // Don't set parse error - we'll use the last valid state
                } else {
                    // No valid previous state and current parse failed - set parse error
                    setParseError(true);
                    parsedFilesRef.current = [];
                }
            } catch (error) {
                if (process.env.NODE_ENV === 'development') {
                    console.error('DiffView - ParseDiff error:', error);
                    console.error('DiffView - Failed diff content:', diff.substring(0, 200) + '...');
                }
                setErrorMessage(error instanceof Error ? error.message : String(error));
                console.error('Error parsing diff:', error);

                // If we're streaming and have a previous valid state, keep using it
                if (lastValidDiffRef.current && isStreamingRef.current) {
                    setParseError(false);
                } else {
                    // Otherwise set parse error
                    setParseError(true);
                    parsedFilesRef.current = [];
                }
            }
        };
        parseAndSetFiles();
    }, [diff]);

    // Set loading to false since we're not doing any async tokenization
    useEffect(() => {
        // Skip tokenization entirely since it's unused and problematic
        setIsLoading(false);
    }, [diff, parseError]); // Re-tokenize if diff changes or parseError state changes

    // When we fall back to plain rendering (e.g. illustrative diffs without
    // real file headers), still run Prism's 'diff' grammar over the text so
    // +/- lines get coloured like any other diff block.
    useEffect(() => {
        if (!parseError) return;
        let cancelled = false;
        (async () => {
            try {
                await loadPrismLanguage('diff');
                const prism = window.Prism;
                const grammar = prism?.languages?.diff;
                if (!cancelled && prism && grammar) {
                    setFallbackHighlighted(prism.highlight(diff, grammar, 'diff'));
                }
            } catch (e) {
                if (process.env.NODE_ENV === 'development') console.warn('Fallback diff highlight failed:', e);
            }
        })();
        return () => { cancelled = true; };
    }, [parseError, diff]);

    const renderHunks = (hunks: any[], filePath: string, fileIndex: number) => {

        const tableClassName = `diff-table ${viewType === 'split' ? 'diff-table-split' : 'diff-table-unified'}`;

        if (!hunks || hunks.length === 0) {
            return <div className="diff-empty-hunks">No changes found in this diff.</div>;
        }

        return (
            <table className={tableClassName}>
                <colgroup>
                    {viewType === 'split' ? (
                        <>
                            {showLineNumbers && <col
                                className="diff-gutter-col"
                                style={{ width: '50px', minWidth: '50px' }}
                            />}
                            <col
                                className="diff-code-col"
                                style={{ width: 'calc(50% - 50px)' }}
                            />
                        </>
                    ) : (
                        <React.Fragment>
                            {showLineNumbers && <col className="diff-gutter-col" style={{ width: '50px', minWidth: '50px' }} />}
                            <col style={{ width: 'auto' }} />
                        </React.Fragment>
                    )}
                </colgroup>
                <tbody>
                    {hunks.map((hunk, hunkIndex) => {
                        const previousHunk = hunkIndex > 0 ? (hunks[hunkIndex - 1] as ExtendedHunk) : null;
                        const linesBetween = previousHunk ?
                            hunk.oldStart - (previousHunk.oldStart + previousHunk.oldLines) : 0;
                        const showEllipsis = displayMode === 'pretty' &&
                            previousHunk;
                        const ellipsisText = linesBetween <= 0 ? '...' :
                            linesBetween === 1 ?
                                '... (1 line)' :
                                `... (${linesBetween} lines)`;

                        // Get hunk status if available
                        // Create a stable key for this hunk
                        const hunkKey = `${fileIndex}-${hunkIndex}`;
                        const status = instanceHunkStatusMap.get(hunkKey);
                        const isApplied = status?.applied;
                        const statusReason = status?.reason || '';
                        const isAlreadyApplied = status?.alreadyApplied;

                        // Add visual indicator for hunk status
                        const hunkStatusIndicator = status && (
                            <span style={{
                                color: isApplied ? '#52c41a' : '#ff4d4f',
                                display: 'flex',
                                alignItems: 'center',
                                gap: '4px',
                                marginLeft: '8px'
                            }}>
                                {isApplied ?
                                    isAlreadyApplied ?
                                        <span><CheckCircleOutlined style={{ color: '#faad14' }} /> Already Applied</span> :
                                        <span><CheckCircleOutlined style={{ color: '#52c41a' }} /> Applied</span> :
                                    <span><CloseCircleOutlined /> Failed: {statusReason}</span>
                                }
                            </span>
                        );

                        return (
                            <React.Fragment key={`${fileIndex}-${hunkIndex}`}>
                                {/* Add a hunk header with status-based styling */}
                                {status && (
                                    <tr className="hunk-status-header">
                                        <td colSpan={viewType === 'split' ? 4 : 3} style={{
                                            padding: 0,
                                            borderLeft: `3px solid ${isApplied ?
                                                (isAlreadyApplied ? '#faad14' : '#52c41a') :
                                                '#ff4d4f'}`,
                                            backgroundColor: isApplied ?
                                                (isAlreadyApplied ? 'rgba(250, 173, 20, 0.05)' : 'rgba(82, 196, 26, 0.05)') :
                                                'rgba(255, 77, 79, 0.05)'
                                        }}></td>
                                    </tr>)}
                                {showEllipsis && (
                                    <tr id={`hunk-${fileIndex}-${hunkIndex}`} data-diff-id={elementId}>
                                        <td
                                            colSpan={viewType === 'split' ? 4 : 3}
                                            className="diff-ellipsis"
                                            style={{
                                                display: 'flex',
                                                justifyContent: 'space-between',
                                                alignItems: 'center',
                                                padding: '4px 8px'
                                            }}
                                        >
                                            <span>{ellipsisText}</span>
                                            {hunkStatusIndicator}
                                        </td>
                                    </tr>
                                )}
                                <tr className="hunk-content-wrapper">
                                    <td colSpan={viewType === 'split' ? 4 : 3} style={{
                                        padding: 0,
                                        border: status ? `1px solid ${isApplied ?
                                            (isAlreadyApplied ? '#faad14' : '#52c41a') :
                                            '#ff4d4f'}` : 'none',
                                        borderLeft: status ? `3px solid ${isApplied ?
                                            (isAlreadyApplied ? '#faad14' : '#52c41a') :
                                            '#ff4d4f'}` : 'none',
                                        borderRadius: '3px',
                                        overflow: 'visible'
                                    }}>
                                        <table className="diff" style={{ width: '100%', borderCollapse: 'collapse' }}><tbody>
                                            {renderContent(hunk, filePath, status, fileIndex, hunkIndex)}
                                        </tbody></table>
                                    </td>
                                </tr>
                            </React.Fragment>
                        );
                    })}
                </tbody>
            </table >
        );
    };

    // Handle parse error case
    if (parseError) {
        if (process.env.NODE_ENV === 'development') {
            console.warn('DiffView - Rendering fallback due to parse error');
        }
        return (
            <div>
                <div style={{
                    backgroundColor: isDarkMode ? '#2d2d2d' : '#f8f8f8',
                    padding: '8px 12px',
                    borderRadius: '4px 4px 0 0',
                    fontSize: '12px',
                    color: isDarkMode ? '#888' : '#666',
                    borderBottom: '1px solid ' + (isDarkMode ? '#404040' : '#e1e4e8')
                }}>
                    📄 Diff
                </div>
                <pre data-testid="diff-parse-error" style={{
                    backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                    color: isDarkMode ? '#e6e6e6' : 'inherit',
                    padding: '16px',
                    borderRadius: '0 0 4px 4px',
                    margin: 0,
                    overflow: 'auto',
                    fontFamily: 'Monaco, Menlo, "Ubuntu Mono", monospace',
                    fontSize: '13px',
                    lineHeight: '1.45'
                }}>
                    {fallbackHighlighted ? (
                        <code className="language-diff" dangerouslySetInnerHTML={{ __html: fallbackHighlighted }} />
                    ) : (
                        <code className="language-diff">{diff}</code>
                    )}
                </pre>
            </div>
        );
    }


    const renderContent = (hunk: any, filePath: string, status?: any, fileIndex?: number, hunkIndex?: number): JSX.Element[] => {

        // Define base style for rows
        const language = detectLanguage(filePath);
        const wrap = shouldWrapForLanguage(language);
        // Add defensive check for changes array
        const rowStyle: React.CSSProperties = {};
        if (!hunk.changes || !Array.isArray(hunk.changes)) return [];

        if (!hunk || !hunk.changes || !Array.isArray(hunk.changes)) {
            return [];
        }
        return hunk.changes.map((change: any, i: number) => {
            // Apply the status-based styling to each row
            const style = { ...rowStyle };

            // Ensure change has proper line numbers
            if (!change.oldLineNumber && !change.newLineNumber) {
                // Calculate line numbers based on hunk start and position in changes array
                const normalChangesBeforeThis = hunk.changes
                    .slice(0, i)
                    .filter(c => c.type === 'normal' || c.type === change.type).length;

                if (change.type === 'normal' || change.type === 'delete') {
                    change.oldLineNumber = hunk.oldStart + normalChangesBeforeThis;
                }
                if (change.type === 'normal' || change.type === 'insert') {
                    change.newLineNumber = hunk.newStart + normalChangesBeforeThis;
                }
            }

            // Add additional styling for specific change types and ensure line numbers are set
            if (change.type === 'insert') {
                style.backgroundColor = status?.applied ? (status?.alreadyApplied ? 'rgba(250, 173, 20, 0.1)' : 'rgba(82, 196, 26, 0.1)') : style.backgroundColor;
            } else if (change.type === 'delete') {
                style.backgroundColor = status?.applied ? (status?.alreadyApplied ? 'rgba(250, 173, 20, 0.1)' : 'rgba(82, 196, 26, 0.1)') : style.backgroundColor;
            }

            let oldLine = undefined;
            let newLine = undefined;

            if (showLineNumbers) {
                oldLine = (change.type === 'normal' || change.type === 'delete') ? change.oldLineNumber || change.lineNumber : undefined;
                if (change.type === 'delete' && !oldLine) {
                    // Ensure delete lines always have an old line number
                    oldLine = change.lineNumber;
                }

                if (change.type === 'insert' && !newLine) {
                    // Ensure insert lines always have a new line number
                    newLine = change.lineNumber;
                }
                newLine = (change.type === 'normal' || change.type === 'insert') ? change.newLineNumber || change.lineNumber : undefined;
            }

            // Add an ID to the first row of each hunk for scrolling
            const rowProps: any = {};
            if (i === 0 && fileIndex !== undefined && hunkIndex !== undefined) {
                rowProps.id = `hunk-${fileIndex}-${hunkIndex}`;
            }

            return (
                <DiffLine
                    key={i}
                    content={change.content}
                    language={language}
                    viewType={viewType}
                    type={change.type}
                    oldLineNumber={oldLine}
                    newLineNumber={newLine}
                    showLineNumbers={showLineNumbers}
                    wrap={wrap}
                    similarity={change.similarity}
                    style={style}
                    {...rowProps}
                />
            );
        });
    };

    // Define theme-specific styles
    const darkModeStyles = {
        addition: {
            background: '#1a4d1a',
            color: '#c6e6c6'
        },
        deletion: {
            background: '#4d1a1a',
            color: '#e6c6c6'
        },
        gutter: {
            background: '#161b22',
            color: '#8b949e'
        },
        content: {
            background: '#1f1f1f',
            color: '#e6e6e6'
        }
    };

    const lightModeStyles = {
        addition: {
            background: '#e6ffec',
            color: '#24292e'
        },
        deletion: {
            background: '#ffebe9',
            color: '#24292e'
        },
        gutter: {
            background: '#f6f8fa',
            color: '#57606a'
        },
        content: {
            background: '#ffffff',
            color: '#24292e'
        }
    };

    const styles = `
        .hunk-status-bar {
            display: flex;
            align-items: flex-start;
            flex-wrap: wrap; 
            margin-top: 4px;
            margin: 0 auto 0 0;
            padding: 0 8px;
        }
        
        .hunk-status-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
        }
        
        .hunk-status-dot.pending {
            background-color: #8c8c8c;
        }
 
        .diff-header {
            background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};
            padding: 0px 16px 12px;
        }
 
        .diff-header-content {
            margin-top: 4px;
            position: sticky;
            left: 0;
            right: 0;
            display: flex;
            justify-content: space-between;
            align-items: center;
            height: 32px;
            box-sizing: border-box;
        }
 
        .diff-header-content b {
            color: ${isDarkMode ? '#e6e6e6' : '#24292e'};
            font-size: 14px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            margin-right: 16px;
        }
        
        .hunk-status-header {
            height: 0;
            overflow: hidden;
        }
     
        .hunk-status-bar {
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            margin: 0 auto 0 0;
            padding: 0 8px;
        }
        
        .hunk-content-wrapper {
            margin-bottom: 12px;
            margin-top: 4px;
        }
        
        .hunk-status-indicator {
            display: inline-flex !important;
            align-items: center;
            justify-content: center;
            width: 24px;
            height: 28px !important;
            line-height: 28px !important;
            vertical-align: middle;
            margin: 0 2px;
            border-radius: 4px;
            cursor: pointer;
        }
        
        .hunk-status-indicator:hover {
            background-color: ${isDarkMode ? 'rgba(255,255,255,0.1)' : 'rgba(0,0,0,0.05)'};
            overflow: hidden;
            text-overflow: ellipsis;
            margin-right: 16px;
        }
    `;

    const renderFile = (file: any, fileIndex: number) => {

        const tableClassName = `diff-table ${viewType === 'split' ? 'diff-table-split' : 'diff-table-unified'}`;

        return (
            <div
                key={`diff-file-${fileIndex}-${elementId}`}
                className={`diff-view smaller-diff-view ${viewType === 'split' ? 'diff-view-split' : 'diff-view-unified'}`}
                style={{
                    backgroundColor: currentTheme.content.background,
                    color: currentTheme.content.color
                }}
            >
                <div className="diff-header" style={{ padding: '8px 16px 12px' }}>
                    <div className="diff-header-content" style={{ display: 'flex', justifyContent: 'flex-end' }}>
                        {/* The block's title bar names one file; in a block
                            holding several, each file names itself. */}
                        {parsedFilesRef.current.length > 1 && (
                            <b className="diff-file-title" title={parsedDiffFileTitle(file)}>{parsedDiffFileTitle(file)}</b>
                        )}
                        <span className="hunk-status-bar">
                            {!readOnly && file.hunks.map((hunk, hunkIndex) => {
                                // Get the hunk status if available
                                // Create a stable key for this hunk
                                const hunkKey = `${fileIndex}-${hunkIndex}`;
                                const status = instanceHunkStatusMap.get(hunkKey);
                                const hunkId = hunkIndex + 1;
                                // Use the elementId to make the hunk reference unique across multiple diffs
                                const hunkRef = `hunk-${fileIndex}-${hunkIndex}`;

                                let statusIcon;
                                let statusColor = '#8c8c8c';
                                let statusTooltip;

                                if (!status) {
                                    // Pending status 
                                    statusIcon = <div className="hunk-status-dot pending" />;
                                    statusTooltip = `Hunk #${hunkId}: Pending`;
                                } else if (status.applied) {
                                    if (status.alreadyApplied) {
                                        // Already applied status
                                        statusIcon = <CheckCircleOutlined style={{ color: '#faad14' }} />;
                                        statusColor = '#faad14'; // Orange for already applied
                                        statusTooltip = `Hunk #${hunkId}: Already applied`;
                                    } else {
                                        // Successfully applied status
                                        statusIcon = <CheckCircleOutlined style={{ color: '#52c41a' }} />;
                                        statusColor = '#52c41a'; // Green
                                        statusTooltip = `Hunk #${hunkId}: Successfully applied`;
                                    }
                                } else {
                                    // Failed status
                                    statusIcon = <CloseCircleOutlined style={{ color: '#ff4d4f' }} />;
                                    statusColor = '#ff4d4f'; // Red
                                    statusTooltip = `Hunk #${hunkId}: Failed - ${status.reason}`;
                                }

                                return (
                                    <div
                                        key={hunkId}
                                        className="hunk-status-indicator"
                                        title={statusTooltip}
                                        style={{
                                            display: 'inline-flex',
                                            height: '28px !important',
                                            lineHeight: '28px !important',
                                            verticalAlign: 'middle',
                                            marginTop: '4px',
                                            backgroundColor: isDarkMode ? 'rgba(0,0,0,0.2)' : 'rgba(0,0,0,0.05)',
                                            color: statusColor,
                                            border: `1px solid ${statusColor}`,
                                            boxShadow: status ? `0 0 0 1px ${statusColor}` : 'none'
                                        }}
                                        onClick={() => {
                                            const diffContainer = document.getElementById(`diff-view-wrapper-${elementId}`);
                                            const hunkElement = diffContainer ?
                                                diffContainer.querySelector(`#${hunkRef}`) :
                                                document.getElementById(hunkRef);
                                            if (hunkElement) {
                                                hunkElement.scrollIntoView({ behavior: 'smooth', block: 'center' });
                                            }
                                        }}
                                    >
                                        {status ? statusIcon : hunkId}
                                    </div>
                                );
                            })}
                        </span>

                        <div className="header-right">
                            {!readOnly && !['rename'].includes(file.type) &&
                                <ApplyChangesButton
                                    diff={diff}
                                    fileIndex={fileIndex}
                                    diffElementId={elementId}
                                    filePath={file.type === 'delete' ? file.oldPath : (file.newPath || file.oldPath)}
                                    // Gate on THIS MESSAGE's streaming state.  Neither the
                                    // global isStreaming boolean nor Set membership works
                                    // here: both describe the CURRENT turn, so on the next
                                    // turn every already-settled diff in the history was
                                    // re-gated and re-greyed (and only the subset whose
                                    // shape isDiffComplete's heuristic rejected stayed
                                    // grey, which is why the symptom looked arbitrary).
                                    // A committed history message is never streaming.
                                    isStreaming={isMessageStreaming}
                                    setHunkStatuses={setInstanceHunkStatusMap}
                                    enabled={window.enableCodeApply === 'true'}
                                />
                            }
                        </div>
                    </div>
                </div>
                <div className="diff-content-wrapper" style={{
                    position: 'relative',
                    overflowY: 'hidden'
                }} id={`diff-content-${elementId}`}>
                    <div className="diff-content">
                        {viewType === 'unified' && file.hunks.map((hunk: ExtendedHunk, hunkIndex: number) => {
                            const hunkKey = `${fileIndex}-${hunkIndex}`;
                            const status = instanceHunkStatusMap.get(hunkKey);
                            const isApplied = status?.applied;
                            const isAlreadyApplied = status?.alreadyApplied;
                            const statusReason = status?.reason || '';
                            const hunkWrap = shouldWrapForLanguage(detectLanguage(file.newPath || file.oldPath));

                            // Create the status indicator component
                            const hunkStatusIndicator = status && (
                                <span style={{
                                    color: isApplied ? (isAlreadyApplied ? '#faad14' : '#52c41a') : '#ff4d4f',
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: '4px',
                                    marginLeft: '8px'
                                }}>
                                    {isApplied ?
                                        isAlreadyApplied ?
                                            <span><CheckCircleOutlined style={{ color: '#faad14' }} /> Already Applied</span> :
                                            <span><CheckCircleOutlined style={{ color: '#52c41a' }} /> Applied</span> :
                                        <span><CloseCircleOutlined /> Failed: {statusReason}</span>
                                    }
                                </span>
                            );


                            // Calculate lines between hunks for ellipsis display
                            const previousHunk = hunkIndex > 0 ? (file.hunks[hunkIndex - 1] as ExtendedHunk) : null;
                            const linesBetween = previousHunk ?
                                hunk.oldStart - (previousHunk.oldStart + previousHunk.oldLines) : 0;
                            const showEllipsis = displayMode === 'pretty' && previousHunk;
                            const ellipsisText = linesBetween <= 0 ? '...' :
                                linesBetween === 1 ? '... (1 line)' : `... (${linesBetween} lines)`;

                            return (
                                <HunkScrollContainer
                                    key={`hunk-wrapper-${fileIndex}-${hunkIndex}-${elementId}`}
                                    overflowX={hunkWrap ? 'visible' : 'auto'}
                                    style={{
                                        marginBottom: '1em',
                                        border: status ?
                                            `1px solid ${isApplied ? (isAlreadyApplied ? '#faad14' : '#52c41a') : '#ff4d4f'}` :
                                            '1px dashed rgba(128,128,128,0.3)'
                                    }}
                                >
                                    {/* Add a hidden ellipsis for the first hunk to ensure status has a place to go */}
                                    {hunkIndex === 0 && (
                                        <div id={`hunk-${fileIndex}-${hunkIndex}`} data-diff-id={elementId} className="diff-ellipsis" style={{ display: 'none' }}></div>
                                    )}

                                    {/* Add a status-based styling row if status is available */}
                                    {status && (
                                        <div className="hunk-status-header" style={{
                                            padding: 0,
                                            borderLeft: `3px solid ${isApplied ?
                                                (isAlreadyApplied ? '#faad14' : '#52c41a') :
                                                '#ff4d4f'}`,
                                            backgroundColor: isApplied ?
                                                (isAlreadyApplied ? 'rgba(250, 173, 20, 0.05)' : 'rgba(82, 196, 26, 0.05)') :
                                                'rgba(255, 77, 79, 0.05)'
                                        }}></div>
                                    )}

                                    {/* Show ellipsis between hunks with proper jump anchor */}
                                    {showEllipsis && (
                                        <div
                                            id={`hunk-${fileIndex}-${hunkIndex}`}
                                            data-diff-id={elementId}
                                            className="diff-ellipsis"
                                            style={{
                                                padding: '4px 8px',
                                                color: isDarkMode ? '#8b949e' : '#57606a',
                                                backgroundColor: isDarkMode ? '#161b22' : '#f6f8fa',
                                                borderBottom: '1px solid ' + (isDarkMode ? '#30363d' : '#d8dee4'),
                                                fontSize: '12px',
                                                display: 'flex',
                                                justifyContent: 'space-between',
                                                alignItems: 'center'
                                            }}
                                        >
                                            <span>{ellipsisText}</span>
                                            {hunkStatusIndicator}
                                        </div>
                                    )}

                                    {/* Add jump anchor for first hunk or when no ellipsis */}
                                    {!showEllipsis && (
                                        <div
                                            id={`hunk-${fileIndex}-${hunkIndex}`}
                                            data-diff-id={elementId}
                                            style={{ display: 'none' }}
                                        ></div>
                                    )}

                                    <table className="diff-table diff-table-hunk diff-table-unified-hunk">
                                        <colgroup>
                                            {showLineNumbers && <col className="diff-gutter-col" style={{ width: '50px', minWidth: '50px' }} />}
                                            <col style={{ width: 'auto' }} />
                                        </colgroup>
                                        <tbody>
                                            {renderContent(hunk, file.newPath || file.oldPath, status, fileIndex, hunkIndex)}
                                        </tbody>
                                    </table>
                                </HunkScrollContainer>
                            );
                        })}

                        {viewType === 'split' && (
                            // Split view still uses the original renderHunks which renders a single table for the file
                            // as its TDs handle their own scrolling.
                            <table className={tableClassName}>
                                {/* ... colgroup for split view ... */}
                                <tbody>
                                    {renderHunks( // renderHunks for split view will iterate through hunks and create TRs
                                        file.hunks,
                                        file.newPath || file.oldPath,
                                        fileIndex
                                    )}
                                </tbody>
                            </table>
                        )}
                    </div>
                </div>
            </div>
        );
    }

    const currentTheme = isDarkMode ? darkModeStyles : lightModeStyles;
    return (
        <div className="diff-files-container">
            <style key={`diff-styles-${diffId}`}>{styles}</style>
            {parsedFilesRef.current.map((file, fileIndex) =>
                renderFile(file, fileIndex)
            )}
        </div>
    );
};

/**
 * Check if a diff is complete and ready for application
 *
 * Exported for unit testing (see __tests__/applyButtonStreamingGate.test.ts).
 */
export const isDiffComplete = (diffContent: string, isStreaming: boolean): boolean => {
    if (!diffContent || !diffContent.trim()) return false;
    if (diffContent.includes('<!-- ZIYA_CONTINUATION_INCOMPLETE -->')) return false;

    // If not streaming, assume diff is complete
    if (!isStreaming) return true;

    // Deletion diffs are structurally complete as soon as the file header
    // appears — they have no hunk content to wait for.
    if (diffContent.includes('deleted file mode') || diffContent.includes('+++ /dev/null')) {
        return true;
    }

    // For streaming diffs, check if they have the essential structure
    const lines = diffContent.split('\n');
    const hasGitHeader = lines.some(line => line.startsWith('diff --git'));
    const hasFileHeaders = lines.some(line => line.startsWith('---')) &&
        lines.some(line => line.startsWith('+++'));
    // Accept both numeric ("@@ -12,7 +12,9 @@") and context-anchored
    // ("@@ def foo" / synthesized "@@ ... ZIYA_NOPOS ...") hunk headers.
    // Without the latter, bare-header diffs never read as complete while
    // streaming and their Apply button stays permanently greyed.
    const hasHunkHeader = lines.some(line => /^@@\s+-\d+/.test(line) || /^@@(?!.*-\d+)/.test(line));
    const hasContent = lines.some(line => line.match(/^[+-\s]/));

    // Check if the diff ends properly (not cut off mid-hunk)
    const lastNonEmptyLine = lines.filter(line => line.trim()).pop() || '';
    const endsAbruptly = lastNonEmptyLine.startsWith('@@') ||
        (lastNonEmptyLine.match(/^[+-]/) &&
            !lines.slice(-3).some(line => line.trim() === ''));

    // A complete diff should have header structure and not end abruptly
    const hasMinimalStructure = hasGitHeader && hasFileHeaders && hasHunkHeader && hasContent;
    const isStructurallyComplete = hasMinimalStructure && !endsAbruptly;

    return isStructurallyComplete;
};

/**
 * Decide whether a diff's Apply button must stay gated.
 *
 * Single source of truth for the gate, pure and exported so the test files
 * assert the REAL predicate.  Three of them used to carry hand-copies, and this
 * gate has regressed twice through changes that satisfied every copy while the
 * shipped code diverged (a stale global boolean, then Set membership).
 *
 * The deciding signal is `raw` — a marked code token's verbatim source, which
 * contains the CLOSING fence only once it has actually arrived.  That is
 * deterministic: after the fence closes the block cannot change, whatever else
 * the response goes on to emit.
 *
 * isDiffComplete's streaming heuristic is deliberately NOT part of that
 * decision and must not be composed back into it.  It guesses from the shape of
 * the body and reads a settled patch whose last line is a +/- line as "ends
 * abruptly"; most patches end that way, so in a multi-patch answer an
 * arbitrary-looking subset stayed gated until the whole response finished.
 * Composing it also silently defeats any other term ORed in here — that is how
 * the superseded exception below came to hold for one body shape and not the
 * other.  It survives only as the fallback for a token with no `raw`, and for
 * the two content-validity checks, which do not depend on streaming at all.
 */
export const isApplyGated = (args: {
    /** Streaming state of the MESSAGE owning this diff, not the conversation. */
    messageStreaming: boolean;
    /** Corrected by a later diff in the same message (see NEW-2a). */
    superseded: boolean;
    /** Cleaned diff body. */
    diff: string;
    /** Verbatim fenced source of the block, when available. */
    raw?: string | null;
    /**
     * Overrides the raw-derived arrival test.  Required for a multi-file diff's
     * per-file sections: renderMultiFileDiff re-wraps each section in a
     * SYNTHETIC closed fence, so a section's own `raw` always reads closed and
     * only the parent block's fence state is truthful.
     */
    arrived?: boolean;
}): boolean => {
    // A committed message never gates.  Keeps history buttons live, and makes a
    // superseded diff applicable again (faded, not forbidden) once settled.
    if (!args.messageStreaming) return false;
    // A retraction is expressed by a LATER diff in the same message, so it is
    // not knowable until the message ends.  This is the one term that
    // legitimately still waits for the whole response.
    if (args.superseded) return true;
    // Content validity, independent of streaming: empty, or truncated by the
    // continuation splitter.
    if (!isDiffComplete(args.diff, false)) return true;
    if (args.arrived !== undefined) return !args.arrived;
    const rawKnown = typeof args.raw === 'string' && args.raw !== '';
    return rawKnown
        ? !isFenceClosed(args.raw as string)
        : !isDiffComplete(args.diff, true);
};

const ApplyChangesButton: React.FC<ApplyChangesButtonProps> = ({ diff, filePath, fileIndex, diffElementId, enabled, isStreaming = false, setHunkStatuses }) => {
    // Restore applied state from global registry (survives remounts)
    const [isApplied, setIsApplied] = useState(() => window.appliedDiffsRegistry?.has(diffElementId) ?? false);
    const [isProcessing, setIsProcessing] = useState(false);
    const [isReversible, setIsReversible] = useState(false);
    const [isUndoing, setIsUndoing] = useState(false);
    const [appliedDiff, setAppliedDiff] = useState<string>('');

    // Re-check applied state when the diff identity changes (e.g. conversation switch
    // reuses this component instance with a new conversation-scoped diffElementId).
    useEffect(() => {
        setIsApplied(window.appliedDiffsRegistry?.has(diffElementId) ?? false);
    }, [diffElementId]);

    const [instanceHunkStatusMap, setInstanceHunkStatusMap] = useState<Map<string, HunkStatus>>(new Map());
    const statusUpdateCounterRef = useRef<number>(0);
    const isStreamingRef = useRef<boolean>(false);
    const appliedRef = useRef<boolean>(false);

    // Get current project path for diff application
    const { currentProject } = useProject();
    const { currentConversationId } = useStreamingContext();
    const buttonInstanceId = useRef(`button-${diffElementId}-${Date.now()}`).current;

    // Track processed request IDs to prevent infinite update loops
    const processedRequestIds = useRef(new Set<string>());

    // `isStreaming` is the AUTHORITATIVE gate here: it is decided per-diff by
    // isApplyGated at render time (see disabledReason below).  It is NOT
    // re-derived through isDiffComplete's shape heuristic, which is what
    // silently defeated the superseded term.
    // Shift+click still force-re-applies an already-applied diff.
    const buttonId = useId();
    // Define a function to trigger diff updates
    const triggerDiffUpdate = (hunkStatuses: Record<string, any> | null = null, requestId: string | null = null, diffElementId: string | null = null) => {

        // Also dispatch a window event for backward compatibility
        console.log(`Triggering diff update event with statuses for request ${requestId}:`, hunkStatuses);

        // Prevent duplicate updates for the same request ID
        if (requestId && processedRequestIds.current.has(requestId)) {
            console.log(`Skipping duplicate update for already processed request: ${requestId}`);
            return;
        }
        if (requestId) processedRequestIds.current.add(requestId);

        // Cap processedWindowEvents to prevent unbounded growth
        if (processedWindowEvents.size > PROCESSED_EVENTS_MAX) {
            processedWindowEvents.clear();
        }

        const customEvent = new CustomEvent('hunkStatusUpdate', {
            detail: {
                requestId,
                hunkStatuses,
                filePath,
                isCompletionEvent: true, // Flag to indicate this is a completion event
                targetDiffElementId: diffElementId // Add the target diff element ID
            }
        });
        window.dispatchEvent(customEvent);
    };

    // Track streaming state from prop — no MutationObserver needed
    useEffect(() => {
        isStreamingRef.current = isStreaming;
    }, [isStreaming]);
    const handleApplyClick = async (e: React.MouseEvent) => {
        if (isApplied && !e.shiftKey) return; // normal click on applied → no-op

        // Reset state for re-apply (shift+click or first apply)
        if (isApplied) {
            setIsApplied(false);
            window.appliedDiffsRegistry?.delete(diffElementId);
            // Clear hunk statuses for a clean re-apply
            if (setHunkStatuses) {
                setHunkStatuses(() => new Map());
            }
            window.hunkStatusRegistry?.delete(diffElementId);
        }
        appliedRef.current = true;



        // Use our stable request ID for this specific diff application
        const requestId = `${Date.now()}`;

        setIsProcessing(true);

        // Store the file path for this diff element ID for later matching
        if (diffElementId) {
            window.diffElementPaths = window.diffElementPaths || new Map();
            window.diffElementPaths.set(diffElementId, filePath);
        }

        console.log(`Applying changes for diff ${diffElementId} with request ID ${requestId}, button instance: ${buttonInstanceId}`);

        try {
            // Use API layer for diff application
            // Synthesize numeric headers for context-anchored ("@@ def foo")
            // hunks before sending to the backend. The raw diff carries bare
            // headers the server parser can't read (0 hunks -> silent
            // "already_applied" no-op). This is a no-op for normal diffs.
            const applyReadyDiff = synthesizeMissingHunkHeaders(diff);
            const result = await applyDiff(applyReadyDiff, filePath, requestId, diffElementId, buttonInstanceId, currentProject, currentConversationId);

            if (result.success || result.status === 'partial') {
                const data = result.data!;

                // Store the mapping between request ID and diff element ID
                if (result.requestId) {
                    diffRequestMap.set(result.requestId, diffElementId);
                    console.log(`Mapped request ${data.request_id} to diff element ${diffElementId} (button ${buttonInstanceId})`);
                    // Cap diffRequestMap to prevent unbounded growth
                    if (diffRequestMap.size > DIFF_REQUEST_MAP_MAX) {
                        const entries = Array.from(diffRequestMap.entries());
                        entries.slice(0, entries.length - 200).forEach(([k]) => diffRequestMap.delete(k));
                    }
                }

                // Check if ANY hunks succeeded before marking as applied
                const hasSuccessfulHunks = data.details?.succeeded?.length > 0;
                console.log('Has successful hunks:', hasSuccessfulHunks);
                console.log('Succeeded hunks:', data.details?.succeeded || []);

                if (data.status === 'success') {
                    console.log('Processing success status');
                    setIsApplied(true);  // Complete success
                    // Persist in global registry so state survives remounts
                    window.appliedDiffsRegistry?.add(diffElementId);
                    // Store reversibility info for undo functionality
                    if (result.reversible) {
                        setIsReversible(true);
                        setAppliedDiff(diff); // Store original diff for undo
                        console.log('Diff is reversible, undo will be available');
                    }
                    // Update hunk statuses for successful application
                    // Check if we have detailed hunk statuses in the response
                    if (data.details?.hunk_statuses) {
                        // Use utility to parse hunk statuses
                        const parsedStatuses = parseHunkStatuses(data.details.hunk_statuses, fileIndex);

                        // Update local state
                        parsedStatuses.forEach((status, hunkKey) => {
                            if (typeof setHunkStatuses === 'function') {
                                setHunkStatuses((prev: Map<string, HunkStatus>) => {
                                    const newMap = new Map(prev);
                                    newMap.set(hunkKey, status);
                                    return newMap;
                                });
                            }
                        });
                    } else {
                        // No detailed statuses - mark all as success
                        console.log('Setting success status for all hunks');
                    }
                    triggerDiffUpdate(data.details?.hunk_statuses || {}, data.request_id, diffElementId);

                    if (data.is_deletion) {
                        message.success(`File deleted: ${filePath}`);
                    } else {
                        message.success(`Changes applied successfully to ${filePath}`);
                    }
                } else if (data.status === 'already_applied') {
                    console.log('Processing already_applied status');
                    setIsApplied(true);
                    window.appliedDiffsRegistry?.add(diffElementId);
                    // Update hunk statuses to reflect already-applied
                    if (data.details?.hunk_statuses) {
                        const parsedStatuses = parseHunkStatuses(data.details.hunk_statuses, fileIndex);
                        parsedStatuses.forEach((status, hunkKey) => {
                            if (typeof setHunkStatuses === 'function') {
                                setHunkStatuses((prev: Map<string, HunkStatus>) => new Map(prev).set(hunkKey, status));
                            }
                        });
                    }
                    triggerDiffUpdate(data.details?.hunk_statuses || {}, data.request_id, diffElementId);
                    message.info(`No changes needed — already applied to ${filePath}`);
                } else if (result.status === 'partial') {
                    console.log('Processing partial status');
                    // Only mark as applied if at least one hunk succeeded
                    setIsApplied(hasSuccessfulHunks);

                    if (hasSuccessfulHunks) window.appliedDiffsRegistry?.add(diffElementId);

                    // Handle the new format with hunk_statuses
                    if (data.details?.hunk_statuses) {
                        const parsedStatuses = parseHunkStatuses(data.details.hunk_statuses, fileIndex);
                        parsedStatuses.forEach((status, hunkKey) => {
                            if (typeof setHunkStatuses === 'function') {
                                setHunkStatuses((prev: Map<string, HunkStatus>) => {
                                    const newMap = new Map(prev);
                                    newMap.set(hunkKey, status);
                                    return newMap;
                                });
                            }
                        });
                    }

                    triggerDiffUpdate(data.details?.hunk_statuses || {}, data.request_id, diffElementId);

                    // Show partial success message with failed hunks
                    notification.warning({
                        message: 'Some changes could not be applied',
                        placement: 'topRight',
                        description: (
                            <div style={{ maxHeight: '50vh', overflowY: 'auto' }}>
                                <p>{data.message}</p>
                                {data.details?.failed && data.details.failed.length > 0 && (
                                    <FailedHunkList
                                        filePath={filePath}
                                        diff={diff}
                                        failed={data.details.failed}
                                        hunkStatuses={data.details?.hunk_statuses}
                                    />
                                )}
                            </div>
                        ),
                        duration: 10  // Auto-dismiss, but user can close via the X button
                    });
                }
            } else {
                // Handle error response
                const errorData = result.data || {};
                setIsApplied(false);

                notification.error({
                    message: 'Failed to apply changes',
                    placement: 'topRight',
                    description: (
                        <div style={{ maxHeight: '50vh', overflowY: 'auto' }}>
                            <p>
                                <CloseCircleOutlined style={{ color: '#ff4d4f', marginRight: '8px' }} />
                                {result.error || 'Failed to apply changes'}
                            </p>
                            <FailedHunkList
                                filePath={filePath}
                                diff={diff}
                                failed={errorData.details?.failed || []}
                                hunkStatuses={errorData.details?.hunk_statuses}
                            />
                        </div>
                    ),
                    duration: 0  // Stay until the user closes it — the payload can be large
                });
            }
        } catch (error: unknown) {
            notification.error({
                message: 'Error applying changes',
                key: 'apply-changes-error',
                placement: 'topRight',
                description: (
                    <div style={{ maxHeight: '50vh', overflowY: 'auto', whiteSpace: 'pre-wrap' }}>
                        {error instanceof Error ? error.message : String(error)}
                    </div>
                ),
                duration: 0  // Validation dumps can be huge; require an explicit close
            });
        } finally {
            setIsProcessing(false);
        }
    };

    // Listen for hunk status updates from the server
    useEffect(() => {
        const handleHunkStatusUpdate = (e: CustomEvent) => {
            if (!e.detail) return;

            const eventButtonInstanceId = e.detail.buttonInstanceId;


            // Only process events targeted at this specific diff element
            if (e.detail.targetDiffElementId && e.detail.targetDiffElementId !== diffElementId) {
                return; // Skip events not meant for this instance
            }
            if (!e.detail) return;

            // Set a timeout to remove this event from the processed set after a short delay
            const eventKey = `${e.detail.requestId || ''}-${e.detail.targetDiffElementId || ''}`;
            setTimeout(() => processedWindowEvents.delete(eventKey), 500);

            const targetDiffElementIdFromMap = diffRequestMap.get(e.detail.requestId)?.replace(/^diff-/, 'diff-view-');
            let isRelevantUpdate = false;

            // Create a unique key for this event to prevent duplicate processing
            // Skip if we've already processed this exact event
            if (processedWindowEvents.has(eventKey)) {
                console.debug(`Skipping already processed window event: ${eventKey}`);
                return;
            }

            // Log the event and our identifiers for debugging
            console.log(`Checking if update matches our element: target=${e.detail.targetDiffElementId}, ours=${diffElementId}, buttonId=${buttonInstanceId}`);

            // Only accept exact matches for our element ID
            if ((e.detail.targetDiffElementId === diffElementId) &&
                (!e.detail.filePath || e.detail.filePath === filePath)) {
                isRelevantUpdate = true;
            }

            // Otherwise check if the request ID maps to our element ID via the map
            else if (targetDiffElementIdFromMap === diffElementId && (!e.detail.filePath || e.detail.filePath === filePath)) {
                isRelevantUpdate = true;
            }

            // Check if the button instance ID matches
            if (eventButtonInstanceId === buttonInstanceId) {
                isRelevantUpdate = true;
            }

            // Log the matching attempt - this helps us debug
            console.log(`ApplyChangesButton ${diffElementId}: Matching update. Event target: ${e.detail.targetDiffElementId}, Mapped target: ${targetDiffElementIdFromMap}, Button: ${eventButtonInstanceId}/${buttonInstanceId}, Match: ${isRelevantUpdate}`);


            if (!isRelevantUpdate) {
                // This update is for a different diff element or file, ignore it
                console.log(`Ignoring update for ${e.detail.targetDiffElementId || 'unknown'} (we are ${diffElementId})`);
                return; // Exit early if not relevant
            }

            // Mark this event as processed
            isRelevantUpdate = true;

            console.log(`Received hunk status update for diff ${diffElementId} (request ${e.detail.requestId}, button ${eventButtonInstanceId || 'unknown'}, isRelevant=${isRelevantUpdate}):`, e.detail.hunkStatuses);

            // Process and update the status for each hunk
            if (e.detail.hunkStatuses && isRelevantUpdate) {
                Object.entries(e.detail.hunkStatuses).forEach(([hunkId, status]) => {
                    const hunkIndex = parseInt(hunkId, 10) - 1; // Convert 1-based to 0-based 
                    const hunkKey = `${fileIndex}-${hunkIndex}`;
                    if (typeof setHunkStatuses === 'function') {
                        setHunkStatuses((prev: Map<string, HunkStatus>) => {
                            const newMap = new Map(prev);
                            newMap.set(hunkKey, {
                                applied: (status as ApiHunkStatus).status === 'succeeded' || (status as ApiHunkStatus).status === 'already_applied',
                                alreadyApplied: (status as ApiHunkStatus).status === 'already_applied',
                                reason: (status as ApiHunkStatus).status === 'failed' ? 'Failed in ' + ((status as ApiHunkStatus).stage || 'unknown') + ' stage' : 'Successfully applied'
                            } as HunkStatus);
                            return newMap;
                        });
                    }
                    // Force a re-render to update the UI
                    statusUpdateCounterRef.current += 1;
                });
            }
        }
        window.addEventListener('hunkStatusUpdate', handleHunkStatusUpdate as unknown as EventListener);
        return () => window.removeEventListener('hunkStatusUpdate', handleHunkStatusUpdate as unknown as EventListener);
    }, [diffElementId, filePath, setHunkStatuses, fileIndex]);

    // Clear processed request IDs when component unmounts
    useEffect(() => {
        return () => processedRequestIds.current.clear();
    }, []);

    // Handle undo/unapply
    const handleUndoChanges = async () => {
        if (!appliedDiff || !isReversible) return;

        setIsUndoing(true);
        try {
            const result = await undoDiff(appliedDiff, filePath.trim(), currentProject);

            if (result.success) {
                // Reset state to allow re-applying
                setIsApplied(false);
                setIsReversible(false);
                setAppliedDiff('');
                appliedRef.current = false;
                // Remove from global registry
                window.appliedDiffsRegistry?.delete(diffElementId);

                // Clear hunk statuses
                if (setHunkStatuses) {
                    setHunkStatuses(() => new Map());
                }

                message.success('Changes successfully reversed');
            } else {
                message.error(result.error || 'Failed to undo changes');
            }
        } catch (error) {
            console.error('Error undoing changes:', error);
            message.error('Error undoing changes: ' + (error instanceof Error ? error.message : String(error)));
        } finally {
            setIsUndoing(false);
        }
    };

    const disabledReason = isProcessing
        ? 'Currently applying changes\u2026'
        : isStreaming
            ? 'Not applicable yet \u2014 this diff is still arriving, or has been superseded later in this response'
            : null;

    return enabled ? (
        <>
            <Tooltip title={disabledReason ?? (isApplied ? 'Shift+click to re-apply' : 'Apply changes to file')}>
                <span style={disabledReason ? { cursor: 'not-allowed', display: 'inline-block' } : undefined}>
                    <Button
                        onClick={handleApplyClick}
                        disabled={!!disabledReason}
                        loading={isProcessing}
                        type={isApplied ? "default" : "primary"}
                        style={{ marginLeft: '8px', pointerEvents: disabledReason ? 'none' : undefined, cursor: isApplied ? 'default' : undefined }}
                        id={`apply-changes-${buttonId}`}
                        icon={isApplied ? undefined : <CheckOutlined />}
                    >
                        {isApplied ? 'Applied \u2713' : 'Apply Changes'}
                    </Button>
                </span>
            </Tooltip>
            {isApplied && isReversible && (
                <Button
                    onClick={handleUndoChanges}
                    disabled={isUndoing}
                    loading={isUndoing}
                    type="default"
                    style={{ marginLeft: '4px' }}
                    icon={<UndoOutlined />}
                    title="Undo this change"
                >
                    Undo
                </Button>
            )}
        </>
    ) : null;
};

const hasText = (token: any): token is TokenWithText => {
    return 'text' in token;
};

const isCodeToken = (token: TokenWithText): token is TokenWithText & { lang?: string } => {
    return token.type === 'code' && 'text' in token;
};

interface DiffTokenProps {
    token: TokenWithText;
    index: number;
    enableCodeApply: boolean;
    isDarkMode: boolean;
    superseded?: boolean;
    isStreaming?: boolean;
}

// isPrintExportMode: true when this renderer is being driven by the /print
// route (PrintRenderPage adds `body.ziya-print-mode`).  Live-session
// affordances that are meaningful in the app but noise in a document — most
// notably SUPERSEDED diffs (an earlier diff corrected by a later one in the
// same message; the UI merely fades them to opacity 0.45 but they still land
// in the PDF as low-contrast noise that inflates page count) — are SUPPRESSED
// entirely rather than faded when this returns true.  Scoped to the shared
// print class so Card II's HTML export (extract_html on the same /print DOM)
// inherits the fix.  Guarded for SSR / non-DOM contexts.
const isPrintExportMode = (): boolean => {
    try {
        return typeof document !== 'undefined'
            && document.body?.classList?.contains('ziya-print-mode') === true;
    } catch {
        return false;
    }
};

// isStreaming is a PROP, deliberately not read from context here: the props
// version is per-message (false for every committed history message), while
// the context version is global and true whenever any turn is in flight.
// Shadowing the prop with the context value is what re-greyed prior turns'
// Apply buttons on every subsequent turn.
const DiffToken = memo(({ token, index, enableCodeApply, isDarkMode, superseded = false, isStreaming = false }: DiffTokenProps): JSX.Element => {
    const { streamingConversations, currentConversationId } = useStreamingContext();
    // Lazy ref to ChatContext — only accessed when the user clicks "Apply".
    // Avoids subscribing DiffToken to conversations changes (which caused
    // 80+ re-renders per setConversations call in delegate conversations).
    const chatContextRef = useRef<any>(null);
    const { checkedKeys, addFilesToContext } = useFolderContext();
    const { currentProject } = useProject();
    // Generate an ID scoped to the current conversation so that the same diff
    // content in two different conversations gets distinct registry keys.
    // useState initializer only runs on mount — if React reuses this component
    // instance across a conversation switch (same stableTokenKey), the old
    // conversation ID would stick.  The effect below detects the mismatch and
    // recomputes, preventing applied-state from leaking across conversations.
    const computedDiffId = `${currentConversationId}:${stableDiffId(token.text)}`;
    const [diffId, setDiffId] = useState(computedDiffId);
    useEffect(() => {
        if (diffId !== computedDiffId) {
            setDiffId(computedDiffId);
        }
    }, [computedDiffId]);
    const contentRef = useRef<string | null>(null);
    const [isCheckingFiles, setIsCheckingFiles] = useState(false);
    const hasCheckedFilesRef = useRef(false);
    const checkTimeoutRef = useRef<NodeJS.Timeout>();
    const [needsContextEnhancement, setNeedsContextEnhancement] = useState(false);
    const [missingFilesList, setMissingFilesList] = useState<string[]>([]);
    const lastTokenLengthRef = useRef(0);
    const hasCheckedAfterStreamingRef = useRef(false);

    // Check project setting for automatic context management
    const autoAddDiffFiles = currentProject?.settings?.contextManagement?.auto_add_diff_files !== false;

    // Check for missing files after streaming completes if we haven't checked yet
    useEffect(() => {
        if (!isStreaming &&
            autoAddDiffFiles &&
            !hasCheckedAfterStreamingRef.current &&
            !hasCheckedFilesRef.current &&
            token.text.includes('diff --git')) {

            hasCheckedAfterStreamingRef.current = true;

            const checkAfterStreaming = async () => {
                const referencedFiles = extractAllFilesFromDiff(token.text);
                if (referencedFiles.length > 0) {
                    const currentFiles = Array.from(checkedKeys).map(String);
                    const response = checkFilesInContext(referencedFiles, currentFiles);
                    if (response.missingFiles.length > 0) {
                        // Reflect only the files actually added — the token-limit
                        // filter may drop some, and the overlay must not name those.
                        const added = await addFilesToContext(response.missingFiles, { isAutoAdd: true });
                        if (added.length > 0) {
                            setMissingFilesList(added);
                            setNeedsContextEnhancement(true);
                        }
                    }
                }
            };

            checkAfterStreaming();
        }
    }, [isStreaming, token.text, addFilesToContext, autoAddDiffFiles]);

    // Debounced check function
    const debouncedCheck = useCallback((checkFn: () => Promise<void>) => {
        if (checkTimeoutRef.current) clearTimeout(checkTimeoutRef.current);
        checkTimeoutRef.current = setTimeout(checkFn, 500); // Wait 500ms for diff to stabilize
    }, []);

    // Check if referenced files are in context when diff is rendered during streaming
    useEffect(() => {
        const checkMissingFiles = async () => {
            if (!token.text || hasCheckedFilesRef.current || isCheckingFiles || !autoAddDiffFiles) return;

            // Check streaming state more comprehensively
            const isCurrentlyStreaming = streamingConversations.has(currentConversationId);

            // Only log when we actually find something interesting
            if (!isCurrentlyStreaming) return;

            // Only check during active streaming to avoid interrupting completed responses
            if (!isCurrentlyStreaming) {
                return;
            }

            const referencedFiles = extractAllFilesFromDiff(token.text);
            if (referencedFiles.length === 0) return;

            // Mark as checked BEFORE doing the work to prevent race conditions
            hasCheckedFilesRef.current = true;
            setIsCheckingFiles(true);

            try {
                const currentFiles = Array.from(checkedKeys).map(String);
                const response = checkFilesInContext(referencedFiles, currentFiles);
                const { missingFiles } = response;

                if (missingFiles.length > 0) {

                    // Add files to context; the token-limit filter may drop
                    // oversized ones, so the overlay reflects what was actually added.
                    const added = await addFilesToContext(missingFiles, { isAutoAdd: true });

                    // Instead of interrupting, show enhancement overlay
                    if (added.length > 0) {
                        setMissingFilesList(added);
                        setNeedsContextEnhancement(true);
                    }
                } else {
                    console.log('🔄 CONTEXT_ENHANCEMENT: No missing files found, all referenced files are already in context');
                }
            } catch (error) {
                console.error('Error checking missing files:', error);
            } finally {
                setIsCheckingFiles(false);
            }
        };

        // Only trigger if token content has significantly grown (to avoid spam)
        const currentLength = token.text.length;
        const lengthGrowth = currentLength - lastTokenLengthRef.current;
        lastTokenLengthRef.current = currentLength;

        // Only check if content has grown significantly or if streaming completed
        if (lengthGrowth > 200 || !streamingConversations.has(currentConversationId)) {
            if (streamingConversations.has(currentConversationId)) {
                debouncedCheck(checkMissingFiles);
            } else if (!hasCheckedFilesRef.current) {
                checkMissingFiles();
            }
        }
    }, [token.text.length, currentConversationId, streamingConversations, isCheckingFiles, autoAddDiffFiles]);

    // Restart stream with enhanced context
    const restartStreamWithFiles = async (addedFiles: string[]) => {
        try {
            // First, explicitly abort the current stream
            document.dispatchEvent(new CustomEvent('abortStream', {
                detail: { conversationId: currentConversationId }
            }));

            // Wait a moment for the stream to be aborted
            await new Promise(resolve => setTimeout(resolve, 200));

            // Use the imported function
            const allCurrentFiles = Array.from(checkedKeys).map(String);
            const projectRoot = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
            await restartStreamWithEnhancedContext(currentConversationId, addedFiles, allCurrentFiles, projectRoot);

            // Show subtle notification
            message.info({
                content: `Adding missing files to context: ${addedFiles.join(', ')}...`,
                duration: 3,
                key: `context-enhanced-${currentConversationId}`
            });
        } catch (error) {
            console.error('🔄 CONTEXT_ENHANCEMENT: Failed to restart stream:', error);

            // Show fallback message
            message.warning({
                content: `Added files to context: ${addedFiles.join(', ')}. Please retry your request to use the enhanced context.`,
                duration: 8,
                key: `context-enhanced-fallback-${currentConversationId}`
            });

            // Reset the checking state so the diff can render normally
            setIsCheckingFiles(false);
        }
    };

    // Reset check flag when conversation changes
    useEffect(() => {
        hasCheckedFilesRef.current = false;
        hasCheckedAfterStreamingRef.current = false;
        setNeedsContextEnhancement(false);
        setMissingFilesList([]);
        // Clear any pending timeouts
        if (checkTimeoutRef.current) {
            clearTimeout(checkTimeoutRef.current);
        }
        return () => {
            if (checkTimeoutRef.current) clearTimeout(checkTimeoutRef.current);
        };
    }, [currentConversationId]);

    // Formerly un-expanded `⟨MATH_INLINE:<digits>⟩` back into `$1`, to undo
    // regex back-references ($1, $2) misread as math. That can no longer
    // occur: isInlineMathContent rejects a digits-only span outright, so no
    // such marker is ever emitted. The payload is now base64 besides, which
    // this digit pattern could not match anyway.
    const cleanedText = useMemo(() => token.text || '', [token.text]);

    // Store the content in a ref to avoid re-renders
    useEffect(() => {
        if (!contentRef.current || contentRef.current !== cleanedText) {
            contentRef.current = cleanedText;
        }
    }, [currentConversationId]);

    // Function to add files to context
    const addMissingFilesToContext = async () => {
        setNeedsContextEnhancement(false);
        try {
            const allCurrentFiles = Array.from(checkedKeys).map(String);
            const projectRoot = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
            await restartStreamWithEnhancedContext(currentConversationId, missingFilesList, allCurrentFiles, projectRoot);

            message.success({
                content: `Added missing files to context: ${missingFilesList.join(', ')}`,
                duration: 3,
                key: `context-enhanced-${currentConversationId}`
            });
        } catch (error) {
            console.error('Error adding files to context:', error);
            message.error('Failed to add files to context. Please try again.');
        }
    };

    // Show context enhancement overlay when files are missing.  In an export
    // (/print route → body.ziya-print-mode) this is a live-session affordance
    // that is noise in a document (user-reported NEW-2b), so SUPPRESS it there
    // rather than render it — mirroring the superseded-diff suppression above.
    // (The overlay is normally driven by streaming-only state that never fires
    // under /print; this gate hardens against any path that would show it.)
    const contextEnhancementOverlay = (!isPrintExportMode() && (isCheckingFiles || needsContextEnhancement)) ? (
        <div style={{
            position: 'relative',
            width: '100%',
            backgroundColor: needsContextEnhancement
                ? (autoAddDiffFiles
                    ? (isDarkMode ? 'rgba(23,125,220,0.15)' : 'rgba(24,144,255,0.08)')
                    : 'rgba(255,193,7,0.9)')
                : 'rgba(0,0,0,0.7)',
            color: needsContextEnhancement
                ? (autoAddDiffFiles
                    ? (isDarkMode ? '#7ec8f2' : '#096dd9')
                    : '#000')
                : 'white',
            padding: '10px 14px',
            textAlign: 'center',
            border: needsContextEnhancement && autoAddDiffFiles
                ? `1px solid ${isDarkMode ? 'rgba(23,125,220,0.3)' : 'rgba(24,144,255,0.2)'}`
                : 'none',
            borderRadius: '4px'
        }}>
            {isCheckingFiles ? (
                '🔄 Checking context...'
            ) : needsContextEnhancement ? (
                autoAddDiffFiles ? (
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, fontSize: 13 }}>
                        <span style={{
                            display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                            width: 18, height: 18, borderRadius: '50%',
                            backgroundColor: isDarkMode ? '#177ddc' : '#1890ff',
                            color: '#fff', fontSize: 10, fontWeight: 700, flexShrink: 0,
                        }}>A</span>
                        <span>
                            Auto-added <strong>{missingFilesList.length}</strong> file{missingFilesList.length !== 1 ? 's' : ''} to context
                            ({missingFilesList.join(', ')})
                            — available for subsequent queries.
                            <span style={{ opacity: 0.7 }}> Remove via the <strong style={{
                                display: 'inline-flex', alignItems: 'center', gap: 2,
                            }}><span style={{
                                display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                                width: 12, height: 12, borderRadius: '50%',
                                backgroundColor: isDarkMode ? '#177ddc' : '#1890ff',
                                color: '#fff', fontSize: 8, fontWeight: 700, verticalAlign: 'middle',
                            }}>A</span> button</strong> in the Files panel.</span>
                        </span>
                    </div>
                ) : (
                    <div>
                        <div style={{ marginBottom: '8px' }}>
                            ⚠️ This diff references files not in context: <strong>{missingFilesList.join(', ')}</strong>
                        </div>
                        <Button
                            type="primary"
                            size="small"
                            onClick={addMissingFilesToContext}
                            style={{ backgroundColor: '#52c41a', borderColor: '#52c41a' }}
                        >
                            Add Files to Context
                        </Button>
                    </div>
                )
            ) : null}
        </div>
    ) : null;


    return (
        <div>
            {contextEnhancementOverlay}
            <DiffViewWrapper
                token={{ ...token, text: cleanedText }}
                index={index}
                elementId={diffId}
                enableCodeApply={enableCodeApply}
                superseded={superseded}
                isStreaming={isStreaming}
            />
        </div>
    );
});

/**
 * Matches a git ``/dev/null`` placeholder, with or without its leading slash.
 * Such a path names NO file — it is the null side of a create or a delete —
 * and must never be shown as a filename.
 */
const DEV_NULL_RE = /^\/?dev\/null$/;

/**
 * Matches a unified-diff file header (``--- <path>`` / ``+++ <path>``) and
 * captures the path, tolerating any run of spaces or tabs as the separator.
 *
 * Deliberately a capture rather than a fixed offset.  The previous code sliced
 * with ``line.substring(6)``, an offset calibrated for ``"--- a/"``; applied to
 * ``"--- /dev/null"`` — which has only five characters before its path — it ate
 * two of them and produced ``"ev/null"``.  That mangled value then failed the
 * ``=== '/dev/null'`` guard whose whole job was to skip the null side and read
 * the ``+++`` line instead, so the fragment was returned as the file's title.
 */
const DIFF_HEADER_RE = /^(?:---|\+\+\+)[ \t]+(.+?)[ \t]*$/;

/**
 * The file path named by one unified-diff header line.
 *
 * Three outcomes, and the caller needs all three kept apart:
 *   - a string — the path, with any ``a/`` / ``b/`` prefix removed
 *   - ``null`` — the header is ``/dev/null``: it names no file, which is what
 *     identifies a create (on ``---``) or a delete (on ``+++``)
 *   - ``undefined`` — not a header at all, or one whose path has not finished
 *     streaming.  Folding this into ``null`` would make a half-arrived header
 *     indistinguishable from a genuine create.
 */
export function parseDiffHeaderPath(line: string): string | null | undefined {
    const match = DIFF_HEADER_RE.exec(line);
    if (!match) return undefined;
    let path = match[1];
    // ``diff -u`` appends a tab-separated mtime, which is not part of the path.
    const tab = path.indexOf('\t');
    if (tab >= 0) path = path.slice(0, tab).trim();
    if (DEV_NULL_RE.test(path)) return null;
    path = path.replace(/^[ab]\//, '');
    return path === '' ? undefined : path;
}

/**
 * Index of the line each file starts on, in a diff block that may hold
 * several files.  A file starts at a ``diff --git`` line; a first file with
 * no git line (hunks before any git line) starts at 0.  Always at least one
 * entry.  A quoted header inside a hunk body starts with ' ', '+' or '-',
 * so it is not counted.
 */
export function diffFileStarts(lines: string[]): number[] {
    const starts: number[] = [];
    let sawHunk = false;
    lines.forEach((line, i) => {
        if (line.startsWith('@@')) { sawHunk = true; return; }
        if (!line.startsWith('diff --git')) return;
        if (starts.length === 0 && sawHunk) starts.push(0);
        starts.push(i);
    });
    return starts.length > 0 ? starts : [0];
}

/**
 * Title of one file of a parsed diff (react-diff-view's file object), in
 * the wording extractDiffFileTitle uses.  Paths are taken as parsed: the
 * a/ and b/ prefixes are already removed.
 */
export function parsedDiffFileTitle(
    file: { type?: string; oldPath?: string | null; newPath?: string | null } | null | undefined,
): string {
    const clean = (p?: string | null): string | null => {
        const s = (p || '').trim();
        return s === '' || DEV_NULL_RE.test(s) ? null : s;
    };
    const oldPath = clean(file?.oldPath);
    const newPath = clean(file?.newPath);
    if (newPath && (file?.type === 'add' || !oldPath)) return `Create New File: ${newPath}`;
    if (oldPath && (file?.type === 'delete' || !newPath)) return `Delete: ${oldPath}`;
    if (oldPath && newPath && oldPath !== newPath) return `Rename: ${oldPath} → ${newPath}`;
    return newPath || oldPath ? `Modify: ${newPath || oldPath}` : 'Unknown file';
}

/**
 * The title shown in a diff block's header bar.
 *
 * Prefers the ``diff --git`` line when present, then falls back to the
 * ``---``/``+++`` pair — which is the ONLY path information available for the
 * headerless diffs models most often emit, and is where the ``ev/null`` bug
 * lived: that shape has no git line to fall back on, so one bad slice lost the
 * filename outright.
 *
 * Header scanning stops at the first ``@@``.  Past that point every line is
 * hunk body, and the body of a diff-of-a-diff is byte-identical to a real
 * header — an added ``+++ b/x`` line arrives on the wire as ``"+++ b/x"``.
 * Only position distinguishes them.
 *
 * Exported for direct unit testing; the component wraps it in a ``useCallback``.
 */
export function extractDiffFileTitle(diffContent: string): string {
    if (!diffContent) return '';

    // NORMALIZE: Fix LLM-generated diffs with missing newlines between headers
    // Pattern: ...path--- or ...path+++ (concatenated without newline)
    const normalizedContent = diffContent
        .replace(/([^\n])(---\s+[ab]\/)/g, '$1\n$2')  // Insert newline before ---
        .replace(/([^\n])(\+\+\+\s+[ab]\/)/g, '$1\n$2'); // Insert newline before +++

    // The first file only: a later file's "new file mode" or git line must
    // not title this one.
    const allLines = normalizedContent.split('\n');
    const fileStarts = diffFileStarts(allLines);
    const lines = allLines.slice(fileStarts[0], fileStarts[1] ?? allLines.length);

    // A null OLD side means the file is being created; a null NEW side means it
    // is being deleted.  Tested via parseDiffHeaderPath so ``dev/null`` without
    // the leading slash, and extra separator whitespace, are both recognized.
    const isNewFile = lines.some(line => line.includes('new file mode'))
        || lines.some(line => line.startsWith('---') && parseDiffHeaderPath(line) === null);
    const isDeletedFile = lines.some(line => line.includes('deleted file mode'))
        || lines.some(line => line.startsWith('+++') && parseDiffHeaderPath(line) === null);

    for (const line of lines) {
        if (!line.startsWith('diff --git')) continue;
        // Handle both standard format and malformed Gemini format
        const match = line.match(/diff --git (?:a\/)?([^\/]*(?:\/[^\/]*)*) (?:b\/)?(.*)$/);
        if (!match) continue;
        const oldPath = match[1];
        const newPath = match[2];
        // Deletion is checked FIRST: the 'deleted file mode' marker is
        // definitive even when the git header shows the same path on both sides.
        if (isDeletedFile) return `Delete: ${oldPath}`;
        if (isNewFile) {
            return `Create New File: ${DEV_NULL_RE.test(newPath) ? oldPath : newPath}`;
        }
        if (DEV_NULL_RE.test(oldPath)) {
            return `Create New File: ${DEV_NULL_RE.test(newPath) ? 'Unknown' : newPath}`;
        }
        if (DEV_NULL_RE.test(newPath)) return `Delete File: ${oldPath}`;
        if (oldPath !== newPath) return `Rename: ${oldPath} → ${newPath}`;
        return `Modify: ${newPath || oldPath}`;
    }

    // No git header: the unified pair is all we have.  Take the FIRST of each
    // so a body line that mimics a header cannot override the real one.
    let oldPath: string | null | undefined;
    let newPath: string | null | undefined;
    for (const line of lines) {
        if (line.startsWith('@@')) break;   // hunk body begins; stop scanning
        if (line.startsWith('---') && oldPath === undefined) {
            oldPath = parseDiffHeaderPath(line);
        } else if (line.startsWith('+++') && newPath === undefined) {
            newPath = parseDiffHeaderPath(line);
        }
    }

    if (newPath && (oldPath === null || isNewFile)) return `Create New File: ${newPath}`;
    if (oldPath && (newPath === null || isDeletedFile)) return `Delete File: ${oldPath}`;
    if (oldPath && newPath && oldPath !== newPath) return `Rename: ${oldPath} → ${newPath}`;
    // A lone half-streamed header names nothing yet; say so rather than
    // rendering a fragment of it.
    return newPath || oldPath || 'Unknown file';
}

interface DiffViewWrapperProps {
    token: TokenWithText;
    enableCodeApply: boolean;
    superseded?: boolean;
    isStreaming?: boolean;
    forceRender?: boolean;
    index?: number;
    elementId?: string;
    readOnly?: boolean;
}

const DiffViewWrapper = memo(({ token, enableCodeApply, superseded = false, index, elementId, isStreaming: isMessageStreaming = false, readOnly = false }: DiffViewWrapperProps) => {
    const [viewType, setViewType] = useState<'unified' | 'split'>(window.diffViewType || 'unified');
    const [showLineNumbers, setShowLineNumbers] = useState<boolean>(window.diffShowLineNumbers || false);
    // Streaming state is the MESSAGE's (isMessageStreaming), never the
    // conversation's.  The global flag flips for every message at send and at
    // stream end; gating the two render branches below on it remounted every
    // committed diff in history twice per turn (~70 K detached nodes per flip
    // on a 100-message conversation).
    const { currentConversationId } = useStreamingContext();
    const [displayMode, setDisplayMode] = useState<DisplayMode>(window.diffDisplayMode || 'pretty');
    const [isVisible, setIsVisible] = useState<boolean>(true);
    const [currentContent, setCurrentContent] = useState<string>(token.text || '');
    const lastValidDiffRef = useRef<string | null>(null);
    const { isDarkMode } = useTheme();
    const initialFileTitleRef = useRef<string | null>(null);
    // Track the conversation-scoped elementId. Must update when the parent
    // DiffToken recomputes its diffId after a conversation switch, otherwise
    // child DiffView / ApplyChangesButton keep using the old conversation's ID.
    const stableElementIdRef = useRef(elementId);
    if (elementId && stableElementIdRef.current !== elementId) {
        stableElementIdRef.current = elementId;
    }
    const isStreamingRef = useRef<boolean>(false);
    const streamingContentRef = useRef<string>(token.text || '');
    const parseTimeoutRef = useRef<number | null>(null);
    // Track component visibility
    const containerRef = useRef<HTMLDivElement>(null);

    // Extract file title early from the diff content, even during streaming.
    // The parsing lives in the module-level extractDiffFileTitle so it is
    // directly unit-testable; this only memoizes a stable reference for the
    // fileTitle useMemo below.
    const extractFileTitle = useCallback(
        (diffContent: string): string => extractDiffFileTitle(diffContent), []);

    useEffect(() => {
        const observer = new IntersectionObserver(([entry]) => {
            setIsVisible(entry.isIntersecting);
        }, { threshold: 0.01, rootMargin: '200px 0px' });

        if (containerRef.current) {
            observer.observe(containerRef.current);
        }
        return () => {
            observer.disconnect();
        };
    }, []);

    // Clear cached file title when conversation changes to prevent sticky /dev/null labels
    useEffect(() => {
        initialFileTitleRef.current = null;
        parsedFilesRef.current = []; // Also clear parsed files cache
        // Prune module-level caches on conversation switch
        pruneRendererCaches();
    }, [currentConversationId]);

    // Cleanup async operations
    useEffect(() => {
        return () => {
            if (parseTimeoutRef.current) {
                clearTimeout(parseTimeoutRef.current);
            }
        };
    }, []);

    // Ensure window settings are synced with initial state
    useEffect(() => {
        // Sync window settings with component state
        if (window.diffViewType && window.diffViewType !== viewType) {
            setViewType(window.diffViewType);
        }
        if (window.diffShowLineNumbers !== undefined && window.diffShowLineNumbers !== showLineNumbers) {
            window.diffViewType = viewType;
        }
    }, [token, viewType]);

    // Update content when token text changes (for streaming)
    useEffect(() => {
        if (isStreamingRef.current) {
            streamingContentRef.current = token.text || '';
            // Queue the update to allow multiple chunks to arrive
            if (parseTimeoutRef.current) {
                window.clearTimeout(parseTimeoutRef.current);
            }
            parseTimeoutRef.current = null;

            parseTimeoutRef.current = window.setTimeout(() => {
                setCurrentContent(token.text || '');
                parseTimeoutRef.current = null;
            }, 10); // Adjust debounce time as needed
        } else {
            setCurrentContent(token.text || '');
            streamingContentRef.current = token.text || '';
        }
    }, [token.text]);

    // Maintain last valid parsed diff
    const parsedFilesRef = useRef<any[]>([]);

    useEffect(() => {
        try {
            const parsed = validateAndFixParsedFiles(
                safeParseDiff(normalizeGitDiff(currentContent))
            );
            if (parsed.length > 0) {
                parsedFilesRef.current = parsed;
                lastValidDiffRef.current = currentContent;
            }
        } catch (error) {
            // Use last valid parse if available
            if (lastValidDiffRef.current) {
                try {
                    parsedFilesRef.current = validateAndFixParsedFiles(
                        safeParseDiff(normalizeGitDiff(lastValidDiffRef.current))
                    );
                } catch (e) { }
            }
        }
    }, [currentContent]);

    // Get file title immediately, even during streaming
    const fileTitle = useMemo(() => {
        // Several files in one block: each names itself in its own header.
        const fileCount = diffFileStarts((currentContent || '').split('\n')).length;
        if (fileCount > 1) return `${fileCount} files`;

        const extractedTitle = extractFileTitle(currentContent);

        // Store the first non-empty title we extract
        if (extractedTitle && extractedTitle !== 'Unknown file' && !initialFileTitleRef.current) {
            initialFileTitleRef.current = extractedTitle;
        } else if (!isStreamingRef.current) {
            // When not streaming, always use the fresh title to prevent stale cache
            return extractedTitle;
        }

        // During streaming, use the initial title if current extraction fails
        return (isStreamingRef.current && initialFileTitleRef.current && extractedTitle === 'Unknown file') ? initialFileTitleRef.current : extractedTitle;
    }, [currentContent, extractFileTitle]);

    // Track streaming state in a ref to avoid re-renders
    useEffect(() => {
        isStreamingRef.current = isMessageStreaming;
        return () => { isStreamingRef.current = false; };
    }, [isMessageStreaming]);

    if (!hasText(token)) {
        return <div>Loading content...</div>;
    }

    if (!isCodeToken(token)) {
        return null;
    }

    // If we're streaming and have any parsed files, always show them
    if (isMessageStreaming && parsedFilesRef.current.length > 0 && (displayMode as DisplayMode) !== 'raw') {
        // Keep rendering even when not visible to maintain state
        if (!isVisible && !isMessageStreaming) return null; // Always render during streaming

        return (
            <div>
                <DiffControls
                    fileTitle={fileTitle || ''}
                    displayMode={displayMode}
                    viewType={viewType}
                    showLineNumbers={showLineNumbers}
                    onDisplayModeChange={setDisplayMode}
                    onViewTypeChange={setViewType}
                    onLineNumbersChange={setShowLineNumbers}
                />
                <div id={`diff-view-${index || 0}`}>
                    {parsedFilesRef.current.map((file, fileIndex) => (
                        <DiffView
                            key={`file-${fileIndex}`}
                            diff={streamingContentRef.current || lastValidDiffRef.current || ''}
                            viewType={viewType}
                            initialDisplayMode={displayMode}
                            showLineNumbers={showLineNumbers}
                            readOnly={readOnly}
                            fileIndex={fileIndex}
                            isStreaming={isMessageStreaming}
                            elementId={`${stableElementIdRef.current}-file-${fileIndex}`}
                        />
                    ))}
                </div>
            </div>
        );
    }

    const diffText = currentContent; // Use the state variable for streaming support

    return (
        <div id={`diff-view-wrapper-${stableElementIdRef.current}`}
            className={superseded ? 'diff-superseded' : ''}
            style={superseded ? { opacity: 0.45, position: 'relative' } : undefined}
        >
            {superseded && (
                <div style={{
                    padding: '6px 12px', background: '#faad14', color: '#000',
                    fontSize: '12px', fontWeight: 500, borderRadius: '4px 4px 0 0',
                    textAlign: 'center', pointerEvents: 'auto',
                }}>
                    ⊘ Superseded by a later revision below
                </div>
            )}
            <DiffControls
                displayMode={displayMode}
                viewType={viewType}
                showLineNumbers={showLineNumbers && !isStreamingRef.current}
                onDisplayModeChange={setDisplayMode}
                onViewTypeChange={setViewType}
                onLineNumbersChange={setShowLineNumbers}
                fileTitle={fileTitle}
            />
            <div
                ref={containerRef}
                className="diff-container"
                id={`diff-view-wrapper-${stableElementIdRef.current}`}
                style={superseded ? { pointerEvents: 'none' } : {}}>
                {(displayMode as DisplayMode) === 'raw' ? (
                    <pre className="diff-raw-block" style={{
                        padding: '16px',
                        backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                        color: isDarkMode ? '#e6e6e6' : 'inherit' // Add theme text color
                    }}>
                        <code>{diffText}</code>
                    </pre>
                ) : (
                    <DiffView
                        diff={diffText}
                        viewType={viewType}
                        initialDisplayMode={displayMode}
                        key={stableElementIdRef.current}
                        forceRender={isMessageStreaming} // Force render during streaming
                        isStreaming={isMessageStreaming}
                        elementId={stableElementIdRef.current!}
                        showLineNumbers={showLineNumbers}
                        readOnly={readOnly}
                    />
                )}
            </div>
        </div>
    );
}, (prev, next) => !next.forceRender && prev.token.text === next.token.text && prev.enableCodeApply === next.enableCodeApply && prev.superseded === next.superseded);

/**
 * A diff with the chat's full treatment (Prism highlighting, add/remove
 * colouring, unified/split and line-number controls) but nothing to apply.
 * Used by the consent panel to show a file_write awaiting approval.
 */
export const ReadOnlyDiffView: React.FC<{ diff: string; elementId: string }> = ({ diff, elementId }) => (
    <DiffViewWrapper
        token={{ type: 'code', lang: 'diff', text: diff, raw: diff }}
        elementId={elementId}
        enableCodeApply={false}
        readOnly
    />
);

interface CodeBlockProps {
    token: TokenWithText;
    index: number;
    /** True while this block's text is still arriving from the stream. */
    isStreaming?: boolean;
}

// Exported for tests: the streaming render path is asserted on directly
// (DOM node identity across text growth), which a markdown-level test
// cannot reach.
export const CodeBlock: React.FC<CodeBlockProps> = ({ token, index, isStreaming = false }) => {
    const tokenRef = useRef<TokenWithText>(token);
    const contentRef = useRef<HTMLDivElement>(null);

    // Stable reference to prevent unnecessary re-renders
    const stableToken = useMemo(() => token, [token.text, token.lang, token.type]);

    const [isLanguageLoaded, setIsLanguageLoaded] = useState(false);
    const [loadError, setLoadError] = useState<string | null>(null);
    const { isDarkMode } = useTheme();
    const [prismInstance, setPrismInstance] = useState<PrismStatic | null>(null);

    // Normalize the language identifier
    const normalizedLang = useMemo(() => {
        if (!token.lang) return 'plaintext';

        // Safety net: reject language tags that are clearly not real identifiers
        const lt = token.lang.trim();
        if (/[.\s,;!?()]/.test(lt) || lt.length > 60 || /[A-Z]/.test(lt) || lt.endsWith('.')) {
            // camelCase/PascalCase words (setTimeout, cancelAnimationFrame)
            // are JS identifiers, not language names — Prism langs are lowercase
            return 'plaintext';
        }

        // Map 'typescript jsx' to 'tsx' since we know tsx highlighting works
        if (token.lang === 'typescript jsx') {
            return 'tsx';
        }
        return token.lang;
    }, [token.lang]);

    // Get the highlighted code callback  
    const getHighlightedCode = useCallback((content: string): string => {
        // Ensure content is a string
        const codeToHighlight = typeof content === 'string' ? content : '';

        // If not loaded yet, or no content, return escaped text
        if (!isLanguageLoaded || !prismInstance || !codeToHighlight) {
            return escapeHtml(codeToHighlight);
        }

        // Get the grammar, fallback to plaintext if specific language not found
        const grammar = prismInstance.languages[normalizedLang] || prismInstance.languages.plaintext;

        if (!grammar) {
            console.warn(`Grammar not found for ${normalizedLang}, rendering plain text.`);
            // Fallback to basic escaping if even plaintext grammar is missing (shouldn't happen)
            return escapeHtml(codeToHighlight);
        }

        try {
            // Perform the highlighting
            return prismInstance.highlight(codeToHighlight, grammar, normalizedLang);
        } catch (error) {
            console.warn(`Highlighting failed for language ${normalizedLang}:`, error);
            // Fallback to basic escaping on highlighting error
            return escapeHtml(codeToHighlight);
        }
    }, [normalizedLang, isLanguageLoaded, prismInstance]);

    // Function to highlight code and update DOM directly
    const highlightCodeIfNeeded = useCallback(() => {
        if (!contentRef.current || !isLanguageLoaded || !prismInstance) return;

        const content = tokenRef.current.text || '';
        const highlighted = getHighlightedCode(content);

        // Only update DOM if content has changed
        if (contentRef.current.innerHTML !== highlighted) {
            // Safely set innerHTML while preventing script execution
            if (contentRef.current) {
                // Create a document fragment to safely parse the HTML
                const template = document.createElement('template');
                template.innerHTML = highlighted;

                // Remove any potentially dangerous elements
                template.content.querySelectorAll('script, object, embed, iframe').forEach(el => el.remove());

                // Clear and append the safe content
                contentRef.current.innerHTML = '';
                contentRef.current.appendChild(template.content.cloneNode(true));
            }
            contentRef.current.style.visibility = 'visible';
            // Debug log for streaming updates
            if (content.endsWith('\n') || content.includes('```')) {
                console.debug('Streaming code update:', {
                    language: normalizedLang,
                    contentLength: content.length,
                    isPartial: content.endsWith('\n')
                });
            }
        }
    }, [getHighlightedCode, isLanguageLoaded, normalizedLang, prismInstance]);

    // Store token in ref to avoid unnecessary re-renders
    useEffect(() => {
        // Only update if content actually changed
        if (tokenRef.current.text !== token.text || tokenRef.current.lang !== token.lang) {
            tokenRef.current = token;
            // While the block is still arriving the render below shows plain
            // text; rebuilding the highlighted subtree here on every flush
            // (on top of React's own innerHTML write) was the DOM churn.
            if (!isStreaming && contentRef.current) highlightCodeIfNeeded();
        }
    }, [token.text, token.lang, highlightCodeIfNeeded, isStreaming]);

    // Remove the effect that was causing continuous re-renders
    /*
    useEffect(() => {
        tokenRef.current = token;
        if (contentRef.current) highlightCodeIfNeeded();
    }, [token, highlightCodeIfNeeded]);
    */

    useEffect(() => {
        if (token.lang !== undefined) {
            const loadLanguage = async () => {
                setIsLanguageLoaded(false);
                try {
                    if (isDebugLoggingEnabled()) {
                        debugLog('CodeBlock language info:', {
                            originalLang: token.lang,
                            effectiveLang: getEffectiveLang(token.lang),
                            tokenType: token.type,
                            prismLoaded: Boolean(window.Prism),
                            availableLanguages: window.Prism ? Object.keys(window.Prism.languages) : [],
                            tokenContent: token.text.substring(0, 100) + '...'
                        });
                    }
                    // Load language and get Prism instance
                    await loadPrismLanguage(normalizedLang);
                    setPrismInstance(window.Prism);
                    const effectiveLang = getEffectiveLang(token.lang);
                } catch (error: unknown) {
                    const errorMessage = error instanceof Error ? error.message : 'Unknown error';
                    setLoadError(`Error loading language ${normalizedLang}: ${errorMessage}`);
                    console.error(`Error loading language ${normalizedLang}:`, error);
                } finally {
                    setIsLanguageLoaded(true);
                }
            };
            loadLanguage();
        } else {
            setIsLanguageLoaded(true);
        }
    }, [token.lang, normalizedLang]);

    // Highlight once per distinct text, not once per parent re-render: a
    // streaming message re-renders every flush and every closed code block
    // in it was re-running Prism each time.  The block that is itself still
    // arriving is rendered as plain text instead (see below), so it skips
    // Prism entirely until the stream ends.
    const highlightedHtml = useMemo(
        () => (isStreaming ? '' : getHighlightedCode(token.text || '')),
        [isStreaming, token.text, getHighlightedCode]);

    // Check if this should be a tool block instead - BEFORE normal code rendering
    if (token.lang?.startsWith('tool:')) {
        const toolName = token.lang.substring(5);

        // Special handling for thinking blocks
        if (toolName === 'mcp_sequentialthinking' || toolName === 'sequentialthinking' || token.lang?.startsWith('thinking:')) {
            return <ThinkingBlock isDarkMode={isDarkMode}>{token.text || ''}</ThinkingBlock>;
        }

        console.log('🔧 CodeBlock redirecting to ToolBlock:', toolName);
        return <ToolBlock toolName={toolName} content={token.text || ''} isDarkMode={isDarkMode} />;
    }

    // Check for shell blocks that are tool execution displays
    // These should be rendered as ToolBlock components for nice formatting
    if (token.lang === 'shell' && token.text) {
        const shellText = token.text;
        // Check if this is a tool execution block (has $ command and status)
        if (shellText.includes('$') && (shellText.includes('⏳') || shellText.includes('Running'))) {
            // Mark this as a tool block - it will be handled by renderTokens
            (token as TokenWithText).toolName = 'mcp_run_shell_command';
            // The actual ToolBlock rendering happens in renderTokens case 'tool'
        }
    }

    // Remove debug logging that was causing performance overhead

    // Get the effective language for highlighting
    const getEffectiveLang = (rawLang: string | undefined): string => {
        if (!rawLang) return 'plaintext';
        if (rawLang === 'typescript jsx') return 'tsx';
        return rawLang;
    };

    if (!isLanguageLoaded) {
        return (
            <pre style={{
                // Always visible — hiding during language load caused every CodeBlock
                // to subscribe to StreamingContext, triggering mass re-renders on stream end
                padding: '16px',
                borderRadius: '6px',
                overflow: 'auto',
                whiteSpace: 'pre',
                backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                border: `1px solid ${isDarkMode ? '#303030' : '#e1e4e8'}`
            }}>
                <code>{token.text}</code>
            </pre>
        );
    }

    // Only escape if the content isn't already escaped
    return (
        <ErrorBoundary type="code">
            <pre
                style={{
                    padding: '16px',
                    borderRadius: '6px',
                    whiteSpace: 'pre',
                    overflow: 'auto',
                    visibility: 'visible',
                    backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                    border: `1px solid ${isDarkMode ? '#303030' : '#e1e4e8'}`
                }}
                className={`language-${normalizedLang}`}
            >
                {isStreaming ? (
                    // A single text node: React updates its data in place as
                    // the block grows, allocating only the new string.  No
                    // Prism, no span subtree to tear down per flush.  The
                    // distinct key makes the switch to the highlighted element
                    // at stream end one clean remount instead of a children ↔
                    // innerHTML swap on the same node.
                    <code
                        key="arriving"
                        data-streaming="true"
                        style={{
                            textShadow: 'none',
                            visibility: 'visible',
                            color: isDarkMode ? '#e6e6e6' : '#24292e'
                        }}
                    >{token.text}</code>
                ) : (
                    <code
                        key="highlighted"
                        style={{
                            textShadow: 'none',
                            visibility: 'visible',
                            color: isDarkMode ? '#e6e6e6' : '#24292e'
                        }}
                        ref={contentRef}
                        dangerouslySetInnerHTML={{ __html: highlightedHtml }}
                    />
                )}
            </pre>
        </ErrorBoundary>
    );
};

// Define the possible determined types
type DeterminedTokenType = 'diff' | 'graphviz' | 'vega-lite' |
    'd3' | 'mermaid' | 'plotly' | 'file-operation' | 'tool' |
    'joint' | 'jointjs' | 'code' | 'html' | 'text' | 'list' | 'table' | 'escape' | 'math' |
    'paragraph' | 'heading' | 'hr' | 'blockquote' | 'space' | 'packet' | 'drawio' | 'music' |
    'railroad' | 'wavedrom' | 'flamegraph' | 'circuitikz' | 'html-mockup' | 'delegate-tasks' | 'task-card' | 'slidecast' |
    'codespan' | 'strong' | 'em' | 'del' | 'link' | 'image' |
    'br' | 'list_item' | 'tool_group' |
    'unknown';

// Track last log timestamp to prevent excessive logging
let lastLogTimestamp = 0;

// Helper function to determine the definitive type of a token
function determineTokenType(token: Tokens.Generic | TokenWithText): DeterminedTokenType {
    const tokenType = token.type as string;
    // Synthetic container built by groupToolTokens (utils/toolGroupTokens.ts).
    if (tokenType === 'tool_group') return 'tool_group';

    // 1. Content-based diff detection — fallback only when no explicit language tag is
    // present. An explicit lang (e.g. 'python', 'javascript') always takes precedence.
    if (tokenType === 'code' && 'text' in token && typeof token.text === 'string') {
        const text = token.text;

        // Check first few lines for diff markers
        const linesToCheck = text.split('\n').slice(0, 5);

        // Gate content-based diff detection on the first non-blank line.
        // Without this, a code block whose prose merely QUOTES a diff (e.g.
        // an outer ```` fence wrapping narrative that includes a nested
        // 
        // incidentally contains "diff --git" and ---/+++ markers.
        const firstContentLine = (text.split('\n').find(l => l.trim().length > 0) || '').trim();
        const firstLineLooksLikeDiff =
            /^(diff --git |Index: |--- [ab]?\/|\+\+\+ [ab]?\/|@@ )/.test(firstContentLine);
        const firstLineIsNestedFence = /^`{3,}/.test(firstContentLine);
        const firstLineGatesDiff = firstLineLooksLikeDiff && !firstLineIsNestedFence;

        const hasGitHeader = linesToCheck.some(line => line.trim().startsWith('diff --git '));
        const hasMinusHeader = linesToCheck.some(line => line.trim().startsWith('--- a/'));
        const hasPlusHeader = linesToCheck.some(line => line.trim().startsWith('+++ b/'));
        const hasHunkHeader = linesToCheck.some(line => {
            const trimmed = line.trim();
            return trimmed.startsWith('@@') && trimmed.match(/^@@\s+-\d+/);
        });
        const diffMarkersFound = [hasGitHeader, hasMinusHeader, hasPlusHeader, hasHunkHeader].filter(Boolean).length;

        // More lenient check for diff --git, allowing it not to be the very first thing
        const containsDiffGit = text.includes('diff --git');

        // Only log when debug logging is enabled
        if (isDebugLoggingEnabled() && false) {
            debugLog('Diff markers analysis:', {
                hasGitHeader,
                hasMinusHeader,
                hasPlusHeader,
                hasHunkHeader,
                diffMarkersFound,
                containsDiffGit,
                shouldBeDiff: containsDiffGit || diffMarkersFound >= 2
            });
        }

        // An explicit non-diff lang tag must not be overridden by content heuristics.
        const _cl = (('lang' in token ? (token as any).lang : '') as string).toLowerCase().trim();
        const _noExplicitLang = !_cl || _cl === 'diff' || _cl === 'plaintext' || _cl === 'text';
        if (_noExplicitLang && firstLineGatesDiff && (containsDiffGit || diffMarkersFound >= 2)) {
            if (isDebugLoggingEnabled()) {
                debugLog('DETECTED AS DIFF (content-based)');
            }
            return 'diff';
        }
    }

    // 2. Handle Code Blocks with explicit lang tags
    const tokenWithText = token as TokenWithText; // Helper cast - moved earlier for shell block check

    if (tokenType === 'code' && 'lang' in token && typeof token.lang === 'string' && token.lang) {
        const lang = token.lang.toLowerCase().trim();

        // Check for DrawIO blocks

        // Check for shell blocks that are tool execution displays
        // These should be rendered as ToolBlock components, not plain code
        if (lang === 'shell' && tokenWithText.text) {
            const shellText = tokenWithText.text;
            // Check if this is a tool execution block (has $ command and status)
            if (shellText.includes('$') && (shellText.includes('⏳') || shellText.includes('Running'))) {
                // Mark as tool and return tool type - actual rendering in renderTokens
                (tokenWithText as TokenWithText).toolName = 'mcp_run_shell_command';
                return 'tool';
            }
        }

        if (lang === 'drawio' || lang === 'draw.io') {
            return 'drawio';
        }

        if (lang === 'slidecast' || lang === 'slideshow' || lang === 'framechain') {
            return 'slidecast';
        }

        // Check for HTML mockup blocks. The info string may carry a variant
        // modifier ("html-mockup figure"), so this matches the base language;
        // an equality test against the whole string would drop such a fence
        // through to plain-code rendering.
        if (parseMockupFence(lang).isMockup) {
            return 'html-mockup';
        }

        if (lang === 'delegate-tasks') {
            return 'delegate-tasks';
        }

        if (lang === 'task-card') {
            return 'task-card';
        }

        // Check for visualization types BEFORE tool types
        // This prevents Vega-Lite blocks from being misidentified
        if (lang === 'vega-lite' || lang === 'vegalite') {
            return 'vega-lite';
        }
        if (lang === 'vega') {
            return 'vega-lite';
        }
        if (lang === 'plotly') {
            return 'plotly';
        }
        if (lang === 'mermaid') {
            return 'mermaid';
        }
        if (lang === 'graphviz' || lang === 'dot') {
            return 'graphviz';
        }
        // Routed via the shared registry rather than a literal list here.  A
        // language missing from this step is invisible: the fence silently
        // falls through to the generic 'code' case and the user sees raw
        // source instead of a diagram, which is how ``chemfig`` shipped broken
        // while both ends of the pipeline supported it.
        if (isLatexFenceLang(lang)) {
            return 'circuitikz';
        }
        // chord / force-directed / network / orbit fences carry a JSON spec for
        // a D3 plugin; without this they fell through to 'code' and showed raw
        // JSON (d3SpecFenceRouting.test.ts).
        if (lang === 'd3' || d3TypeForFenceLang(lang) !== null) return 'd3';

        if (lang === 'packet' || lang === 'packet-diagram' || lang === 'bytefield') {
            return 'packet';
        }

        if (lang === 'music' || lang === 'sheet-music' || lang === 'vexflow') {
            return 'music';
        }

        if (lang === 'railroad' || lang === 'railroad-diagram' || lang === 'syntax-diagram') {
            return 'railroad';
        }

        if (lang === 'wavedrom' || lang === 'wavejson' || lang === 'timing' || lang === 'timing-diagram') {
            return 'wavedrom';
        }

        if (lang === 'flamegraph' || lang === 'flame-graph' || lang === 'collapsed-stacks') {
            return 'flamegraph';
        }

        // Only log when debug logging is enabled and only for debugging specific issues
        if (isDebugLoggingEnabled() && false) {
            debugLog('Processing code block with lang:', lang);
            debugLog('determineTokenType - Code block with lang:', lang, 'tokenType:', tokenType);
            debugLog('Code block detected with lang:', lang, 'content preview:', (token as TokenWithText).text?.substring(0, 50));
        }

        // Check for MCP tool blocks first
        if (lang.startsWith('tool:mcp_')) {
            const toolName = lang.substring(5); // Remove 'tool:' prefix to get 'mcp_...'
            (token as TokenWithText).toolName = toolName;
            // Only log when debug logging is enabled
            if (isDebugLoggingEnabled()) {
                debugLog('MCP tool block detected:', toolName);
            }
            return 'tool';
        }
        if (lang.startsWith('tool:')) {
            const toolName = lang.substring(5); // Remove 'tool:' prefix
            (token as TokenWithText).toolName = toolName;
            // Only log when debug logging is enabled
            if (isDebugLoggingEnabled()) {
                debugLog('Tool block detected:', toolName);
            }
            return 'tool';
        }

        // Check for thinking blocks
        if (lang.startsWith('thinking:')) {
            const stepInfo = lang.substring(9); // Remove 'thinking:' prefix
            (token as TokenWithText).toolName = `thinking_${stepInfo}`;
            if (isDebugLoggingEnabled()) {
                debugLog('Thinking block detected:', stepInfo);
            }
            (token as TokenWithText).toolName = `thinking_${stepInfo}`;
            return 'tool';
        }

        // Check for JSON code blocks that might contain Vega-Lite specs
        if (lang === 'json' && 'text' in token && typeof token.text === 'string') {
            const text = token.text.trim();
            if (text.startsWith('{') && (text.includes('"$schema"') || text.includes('"mark"'))) {
                try {
                    const parsed = JSON.parse(text);
                    if (parsed.$schema?.includes('vega-lite') ||
                        (parsed.mark && (parsed.encoding || parsed.data)) ||
                        (parsed.data && (parsed.mark || parsed.layer || parsed.concat || parsed.facet || parsed.repeat))) {
                        return 'vega-lite';
                    }
                } catch (error) {
                }
            }
        }

        // Check remaining diagram types
        if (lang === 'joint' || lang === 'jointjs' || lang === 'diagram') return 'joint';

        if (lang === 'diff') {
            console.log('✅ MarkdownRenderer - DETECTED AS DIFF (lang tag)');
            return 'diff';
        }

        // If it has a specific lang tag but isn't special, it's 'code'
        return 'code';
    }

    // 2. Content-based detection for code blocks *without* specific lang tags
    // This is where trimmedText is available
    if (tokenType === 'code' && 'text' in token && typeof token.text === 'string') {
        const text = token.text;
        const trimmedText = text.trim();

        // Enhanced tool block detection by content
        // Look for tool block markers that might have been missed by lang detection
        //
        // Deliberately no bare "mcp_" substring test here: it is unanchored, so it
        // misclassifies ordinary code that merely contains the sequence (tcp_port,
        // scp_dest, dhcp_lease) or that discusses a tool name in passing. A real
        // tool block is identified by its fence marker, a shell prompt, or an
        // explicit emoji marker -- all covered below.
        if (trimmedText.startsWith('\`\`\`tool:mcp_') ||
            (trimmedText.startsWith('$ ') && trimmedText.length > 10 &&
                !trimmedText.includes('\n') && // Single line commands only
                !trimmedText.includes('ERROR:') && // Not error messages
                !trimmedText.includes('WARNING:') && // Not warning messages
                !trimmedText.includes('DEBUG:')) || // Not debug messages
            trimmedText.includes('🔧') || // Tool emoji markers
            trimmedText.includes('🛠️')) {

            // Try to extract tool name from content
            const toolMatch = trimmedText.match(/```?tool:(mcp_\w+)/);
            const toolName = toolMatch ? toolMatch[1] : 'mcp_run_shell_command';
            (token as TokenWithText).toolName = toolName;
            (token as TokenWithText).lang = `tool:${toolName}`;
            return 'tool';
        }
    }

    if (tokenType === 'code' && 'text' in token && typeof token.text === 'string') {
        const text = token.text;
        const trimmedText = text.trim();

        // Check for DrawIO XML content
        if (trimmedText.includes('<mxGraphModel') ||
            trimmedText.includes('<mxfile') ||
            trimmedText.includes('<diagram')) {
            if (isDebugLoggingEnabled()) {
                debugLog('DETECTED AS DRAWIO (content-based)');
            }
            // Set the token type so it can be rendered properly
            (token as TokenWithText).lang = 'drawio';
            return 'drawio';
        }

        // Check for tool blocks by content if lang detection failed
        if (trimmedText.startsWith('$ ') || trimmedText.includes('🔧') || trimmedText.includes('🛠️')) {
            // This might be a tool result that wasn't properly tagged
            console.log('Potential tool content detected without proper lang tag:', trimmedText.substring(0, 50));
            // Try to infer tool type from content
            (token as TokenWithText).toolName = trimmedText.startsWith('$ ') ? 'mcp_run_shell_command' : 'unknown_tool';
            return 'tool';
        }

        // Check for Vega-Lite JSON specifications with better error handling
        if (trimmedText.startsWith('{')) {
            try {
                // Python dict format (single-quoted keys) is not valid JSON - skip early
                if (!trimmedText.includes('"') && trimmedText.includes("'")) {
                    throw new Error('skip');
                }
                const parsed = JSON.parse(trimmedText);
                // Check for Vega-Lite schema or typical Vega-Lite structure
                if (parsed.$schema?.includes('vega-lite') || parsed.$schema?.includes('/vega/') ||
                    (parsed.mark && (parsed.encoding || parsed.data)) ||
                    (parsed.data && (parsed.mark || parsed.layer || parsed.concat || parsed.facet || parsed.repeat))) {
                    return 'vega-lite';
                }
            } catch (error) {
                // Not valid JSON, continue with other checks
            }
        }

        // Require the first non-blank line to actually be a diff header.
        // `text.includes('\ndiff')` used to match prose that merely quoted
        // a diff further down in the block.
        const firstNB = (text.split('\n').find(l => l.trim().length > 0) || '').trim();
        if (/^(diff --git |Index: |--- [ab]?\/|\+\+\+ [ab]?\/|@@ )/.test(firstNB)) {
            return 'diff';
        }

        // Check for file operations (apply blocks)
        if (text.includes('<apply>') && text.includes('</apply>')) {
            return 'file-operation';
        }

        // Strict Graphviz check
        // Look for 'digraph' or 'graph' followed by an identifier and '{'
        // Allows for optional whitespace and comments before the opening brace
        const graphvizRegex = /^\s*(?:strict\s+)?(digraph|graph)\s+\w*\s*\{/i;
        if (graphvizRegex.test(trimmedText)) {
            return 'graphviz';
        }
        // Fallback for simpler cases (might be less reliable)
        if (trimmedText.startsWith('digraph') ||
            (trimmedText.startsWith('graph') && trimmedText.match(/^graph\s+\w*\s*\{/))) {
            return 'graphviz';
        }


        // Check for diff content more robustly within the first few lines
        const linesToCheck = text.split('\n').slice(0, 5); // Check first 5 lines for diff markers
        const hasGitHeader = linesToCheck.some(line => line.trim().startsWith('diff --git '));
        const hasMinusHeader = linesToCheck.some(line => line.trim().startsWith('--- a/'));
        const hasPlusHeader = linesToCheck.some(line => line.trim().startsWith('+++ b/'));
        const hasHunkHeader = linesToCheck.some(line => {
            const trimmed = line.trim();
            return trimmed.startsWith('@@') && trimmed.match(/^@@\s+-\d+/);
        });

        // Check for common valid diff starting patterns
        // Require at least two characteristic lines for content-based detection
        const diffMarkersFound = [hasGitHeader, hasMinusHeader, hasPlusHeader, hasHunkHeader].filter(Boolean).length;
        if (diffMarkersFound >= 2) {
            return 'diff';
        }
        // If no special content detected, treat as generic code
        return 'code';
    }

    // 3. Map other standard marked token types directly
    // Add more types from marked.Tokens here as needed
    const knownTypes: DeterminedTokenType[] = [
        'paragraph', 'heading', 'hr', 'blockquote', 'list', 'list_item', 'table', 'escape',
        'html', 'text', 'space', 'codespan', 'strong', 'em', 'del', 'link',
        'image', 'br'
    ];
    if (knownTypes.includes(tokenType as DeterminedTokenType)) {
        return tokenType as DeterminedTokenType;
    }

    // Fallback for unknown types
    console.warn("Unknown token type encountered:", tokenType, token);
    return 'unknown';
}

// Helper function to decode HTML entities using the browser's capabilities
const decodeHtmlEntities = (text: string): string => {
    if (typeof document === 'undefined') {
        // Basic fallback for server-side or environments without DOM
        return text.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&').replace(/"/g, '"').replace(/'/g, "'");
    }

    // Use a more controlled approach to avoid false entity decoding
    // Only decode known HTML entities to prevent issues like ¶m becoming ¶m
    return text
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&amp;/g, '&')
        .replace(/&quot;/g, '"')
        .replace(/&apos;/g, "'")
        .replace(/&#96;/g, '`')
        .replace(/&#39;/g, "'")
        .replace(/&#x27;/g, "'")
        .replace(/&#x60;/g, '`')
        .replace(/&#x3D;/g, '=')
        .replace(/&nbsp;/g, ' ')
        .replace(/&copy;/g, '©')
        .replace(/&reg;/g, '®')
        .replace(/&trade;/g, '™');
};

// Subscribes to reasoningContentMap on its own so that the map's churn during
// reasoning (a new Map identity per thinking delta — hundreds per iteration on
// reasoning-heavy turns) re-renders only this block instead of invalidating the
// renderedContent memo and re-running renderTokens across the entire message.
const LiveThinkingBlock: React.FC<{ turnId: string; index: number; isDarkMode: boolean }> =
    React.memo(({ turnId, index, isDarkMode }) => {
        const { reasoningContentMap } = useStreamedContent();
        const block = reasoningContentMap?.get(turnId)?.[index];
        // Unresolvable after a reload (sidecar is session state) or past the
        // retention cap. Rendering nothing is the intended ephemeral behaviour.
        if (!block) return null;
        // isStreaming is per-BLOCK, not per-response: a block whose closing
        // chunk has arrived is finished even while later iterations still
        // stream, so it collapses immediately rather than staying open until
        // the whole turn ends.
        return (
            <ThinkingBlock isDarkMode={isDarkMode} isStreaming={!block.complete}>
                {block.content}
            </ThinkingBlock>
        );
    });

export const renderTokens = (tokens: (Tokens.Generic | TokenWithText)[], enableCodeApply: boolean, isDarkMode: boolean, isSubRender: boolean = false, isStreaming: boolean = false, onOpenShellConfig?: () => void, forcedSuperseded: boolean = false): React.ReactNode => {
    // D-018: marked's inline lexer splits a styled inline element
    // (<span style="...">chip</span>) into three tokens — a dangling opening-tag
    // html token, the text, and a closing-tag html token — which the html case
    // below would render as an EMPTY styled box plus unstyled sibling text.
    // Stitch such runs back into one balanced inline html token first so the
    // style stays attached to its text. No-op (same array reference) for token
    // lists that contain no dangling inline HTML opener.
    tokens = coalesceInlineHtmlTokens(tokens as any) as (Tokens.Generic | TokenWithText)[];
    // Members of a parallel tool batch, bracketed by TOOL_GROUP_START/END
    // comments (utils/toolGroupDisplay.ts), become one 'tool_group' token
    // drawn as a <ToolGroup> container.  Same array when there are none.
    tokens = groupToolTokens(tokens as any) as (Tokens.Generic | TokenWithText)[];

    const shouldLog = isDebugLoggingEnabled() &&
        (Date.now() - lastLogTimestamp > 10000);

    if (shouldLog && tokens.length > 0) {
        lastLogTimestamp = Date.now();
        debugLog(`Processing ${tokens.length} tokens`);
    }

    // Pre-scan diff tokens to detect superseded individual file sections.
    // Map: rendered token index → superseded file-section indices.
    const supersededParts = new Map<number, Set<number>>();
    // Token indices of fences the SERVER refused at validation time (see
    // buildDiffRejectionNotice). Authoritative: no range/body heuristic can
    // un-supersede one of these.
    const rejectedDiffIndices = new Set<number>();
    // headed diff.  LLMs (especially Opus) sometimes emit multiple ```diff
    const absorbedDiffIndices = new Set<number>();

    if (!isSubRender) {
        // Pre-pass: synthesize headers for headerless continuation diff blocks.
        // LLMs (especially Opus) sometimes emit multiple 
        // for the same file where only the first has the "diff --git" header
        // and subsequent blocks start directly with "@@".  Rather than merging
        // (which would collapse them onto the first block's location and lose
        // their inline position next to the surrounding prose), we SYNTHESIZE
        // the missing "diff --git" / "--- a/" / "+++ b/" headers using the
        // last seen headed diff's file path.  Each block then parses standalone
        // and renders inline with its own Apply button.
        // Collect diff-token texts in document order, run them through the
        // chaining helper, and write the rewritten text back onto each token.
        // The helper chains continuation blocks that start with a valid numeric
        // @@ hunk header (apply-time validation covers correctness) and pure-add
        // blocks (no file content claims to verify at render time).
        const diffTokenIdx: number[] = [];
        const diffTokenTexts: string[] = [];
        for (let i = 0; i < tokens.length; i++) {
            const tok = tokens[i] as TokenWithText;
            if (determineTokenType(tok) !== 'diff' || !tok.text) continue;
            diffTokenIdx.push(i);
            diffTokenTexts.push(tok.text);
        }
        // Hash the RAW bodies, before chaining/header synthesis rewrite them:
        // the server hashed what the model emitted. The rejection markers are
        // HTML-comment tokens elsewhere in the same message. Each diff's offset
        // in the joined text lets the matcher honour order: a marker only
        // rejects fences that came before it, so a correction re-emitted
        // verbatim after the notice stays applicable.
        const tokenRaws = tokens.map(t => (t as TokenWithText).raw || '');
        const messageRaw = tokenRaws.join('\n');
        const tokenOffsets: number[] = [];
        let rawPos = 0;
        for (const r of tokenRaws) { tokenOffsets.push(rawPos); rawPos += r.length + 1; }
        const diffOffsets = diffTokenIdx.map(i => tokenOffsets[i]);
        findRejectedDiffIndices(messageRaw, diffTokenTexts, diffOffsets).forEach(k => {
            rejectedDiffIndices.add(diffTokenIdx[k]);
        });
        const chained = chainHeaderlessContinuationDiffs(diffTokenTexts);
        diffTokenIdx.forEach((tokIdx, k) => {
            if (chained[k] !== diffTokenTexts[k]) {
                (tokens[tokIdx] as TokenWithText).text = chained[k];
                // A continuation block whose text was set to '' was merged into
                // a headed block. Absorb it so it renders as nothing.
                if (!chained[k]) {
                    absorbedDiffIndices.add(tokIdx);
                }
            }
        });

        const diffTexts: { index: number; text: string }[] = [];
        tokens.forEach((token, index) => {
            if (absorbedDiffIndices.has(index)) return;
            if (determineTokenType(token) === 'diff' && (token as TokenWithText).text) {
                diffTexts.push({ index, text: (token as TokenWithText).text });
            }
        });

        if (diffTexts.length > 1) {
            // Synthesize numeric headers first so supersede detection sees the
            // same form the apply pipeline does. On raw bare-header diffs
            // ("@@ def foo") parseHunkRanges returns empty — making every
            // same-file pair look like duplicate new-file creations — and the
            // ZIYA_NOPOS locators are absent, so the locator-aware branch never
            // runs. Both effects wrongly grey out earlier diffs to the file.
            const rawSuperseded = findSupersededDiffParts(
                diffTexts.map(d => synthesizeMissingHunkHeaders(d.text))
            );
            rawSuperseded.forEach((fileIndices, diffBlockIndex) => {
                supersededParts.set(
                    diffTexts[diffBlockIndex].index,
                    fileIndices
                );
            });
        }
    }

    // Build stable, content-based keys so React can reconcile elements
    // correctly when tokens are inserted/removed during streaming.
    const keyDupCounts = new Map<string, number>();
    return tokens.map((token, index) => {
        const rawKey = stableTokenKey(token, 0);
        const dupCount = keyDupCounts.get(rawKey) || 0;
        keyDupCounts.set(rawKey, dupCount + 1);
        const sk = dupCount > 0
            ? stableTokenKey(token, dupCount)
            : rawKey;

        if (absorbedDiffIndices.has(index)) return null;

        const previousToken = index > 0 ? tokens[index - 1] : null;
        // Determine the definitive type for rendering
        const determinedType = determineTokenType(token);
        const tokenWithText = token as TokenWithText

        // Only log tool tokens when debug logging is enabled
        if (isDebugLoggingEnabled() &&
            index === 0 &&
            (token as any).lang?.startsWith('tool:')) {
            debugLog(`Tool token detected: ${(token as any).lang}`);
        }

        // Override code detection if this token follows a tool token
        if (determinedType === 'code' && previousToken) {
            const prevTokenWithText = previousToken as TokenWithText;
            if (prevTokenWithText.toolName || (prevTokenWithText.lang && prevTokenWithText.lang.startsWith('tool:'))) {
                // This token follows a tool - check if it should really be treated as regular text/paragraph
                if (!tokenWithText.text?.startsWith('```') && !tokenWithText.text?.startsWith('    ')) {
                    // Force this to be treated as markdown instead of code
                    return (
                        <div key={sk}>
                            <MarkdownRenderer
                                markdown={tokenWithText.text || ''}
                                enableCodeApply={enableCodeApply}
                                isStreaming={isStreaming}
                            />
                        </div>
                    );
                }
            }
        }

        try {
            switch (determinedType) {
                case 'diff':
                    // Only log when debug logging is enabled and only for debugging
                    if (isDebugLoggingEnabled() && false) {
                        debugLog('Rendering DIFF token');
                    }
                    const rawDiffText = tokenWithText.text || '';
                    // Apply cleaning specific to diff content AFTER decoding
                    const cleanedDiff = cleanDiffContent(rawDiffText);
                    // Ensure lang is set to 'diff' for the component
                    const diffToken = { ...tokenWithText, text: cleanedDiff, lang: 'diff' };
                    // Only log when debug logging is enabled and only for debugging
                    if (isDebugLoggingEnabled() && false) {
                        debugLog('Created diffToken:', {
                            hasText: !!diffToken.text,
                            textLength: diffToken.text?.length,
                            lang: diffToken.lang,
                            textPreview: diffToken.text?.substring(0, 100) + '...'
                        });
                    }

                    const supersededFileIndices = supersededParts.get(index);
                    const serverRejected = rejectedDiffIndices.has(index);
                    const singleFileSuperseded = forcedSuperseded || serverRejected || supersededFileIndices?.has(0) === true;
                    // Gate the Apply button on THIS block's fence being closed
                    // rather than on the whole response having finished.  The
                    // decision lives in isApplyGated (see there for why the
                    // shape heuristic is not part of it).
                    //
                    // A sub-render receives an ALREADY-DECIDED flag and must not
                    // re-derive one: renderMultiFileDiff re-wraps each section in
                    // a synthetic CLOSED fence, so a nested derivation would
                    // always read "closed" and would release a half-arrived
                    // section mid-stream.
                    const fenceClosed = isFenceClosed(tokenWithText.raw);
                    const diffStreaming = isSubRender
                        ? isStreaming
                        : isApplyGated({
                            messageStreaming: isStreaming,
                            superseded: singleFileSuperseded,
                            diff: cleanedDiff,
                            raw: tokenWithText.raw,
                        });
                    // NEW-2a: in an EXPORT (/print → PDF/HTML), a superseded diff is
                    // omitted entirely rather than faded.  In the live session the UI
                    // greys it (opacity 0.45) so the reader still sees the correction
                    // history, but in a document it is low-contrast noise that a reader
                    // cannot distinguish from real content and it inflates page count.
                    // Suppress only when the WHOLE single-file diff is superseded; the
                    // multi-file case is handled per-section in renderMultiFileDiff.
                    if (singleFileSuperseded && isPrintExportMode()) {
                        return null;
                    }
                    // Check if this is a multi-file diff and not already a sub-render
                    if (!isSubRender) {
                        const fileDiffs = splitMultiFileDiffs(cleanedDiff);
                        if (fileDiffs.length > 1) {
                            console.log('🎨 MarkdownRenderer - Rendering multi-file diff');
                            // A server rejection covers the whole fence, so every
                            // file section in it is superseded, not just index 0.
                            const sectionSuperseded = serverRejected
                                ? new Set(fileDiffs.map((_, i) => i))
                                : (supersededFileIndices ?? new Set<number>());
                            return renderMultiFileDiff(diffToken, index, enableCodeApply, isDarkMode, onOpenShellConfig, sectionSuperseded, isStreaming, fenceClosed);
                        }
                    }

                    // Only log when debug logging is enabled and only for debugging
                    if (isDebugLoggingEnabled() && false) {
                        debugLog('Rendering single DiffToken component');
                    }
                    return <DiffToken key={sk} token={diffToken} index={index} enableCodeApply={enableCodeApply} isDarkMode={isDarkMode} superseded={singleFileSuperseded} isStreaming={diffStreaming} />;

                case 'tool_group': {
                    const group = token as unknown as ToolGroupToken;
                    const { done } = groupMemberProgress(group.tokens, group.size);
                    return (
                        <ToolGroup key={sk} size={group.size} done={done} end={group.end}
                            streaming={isStreaming} isDarkMode={isDarkMode}>
                            {renderTokens(group.tokens, enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}
                        </ToolGroup>
                    );
                }

                case 'html-mockup':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <React.Suspense key={sk} fallback={null}>
                            <HTMLMockupRenderer
                                html={tokenWithText.text}
                                isStreaming={isStreaming}
                                variant={parseMockupFence(tokenWithText.lang).variant}
                            />
                        </React.Suspense>
                    );

                case 'delegate-tasks':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    // Wrap the parsed JSON back into the fenced format that
                    // DelegateLaunchButton's regex expects.
                    const delegateContent = '```delegate-tasks\n' + tokenWithText.text + '\n```';
                    return (
                        <React.Suspense key={sk} fallback={<div style={{ padding: '1em', opacity: 0.5 }}>Loading delegate plan...</div>}>
                            <DelegateLaunchButton messageContent={delegateContent} />
                        </React.Suspense>
                    );

                case 'task-card':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    // \x60 is a backtick char; keeps literal fence chars out of source.
                    const taskCardContent = '\x60\x60\x60task-card\n' + tokenWithText.text + '\n\x60\x60\x60';
                    return (
                        <React.Suspense key={sk} fallback={<div style={{ padding: '1em', opacity: 0.5 }}>Loading task card…</div>}>
                            <TaskCardLaunchButton messageContent={taskCardContent} />
                        </React.Suspense>
                    );

                case 'file-operation':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;

                    const safetyResult = renderFileOperationSafely(tokenWithText.text);
                    if (safetyResult.shouldRender) {
                        return (
                            <FileOperationRenderer
                                key={sk}
                                content={tokenWithText.text}
                                enableApply={enableCodeApply}
                            />
                        );
                    }
                    // Fall through to code block if invalid
                    return <CodeBlock token={{ ...tokenWithText, text: safetyResult.safeContent, lang: 'xml' }} index={index} />;

                case 'graphviz':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer key={sk}
                            spec={{
                                type: 'graphviz',
                                isStreaming: isStreaming,
                                definition: token.text,
                                isMarkdownBlockClosed: true,
                                forceRender: true // Force render even if incomplete
                            }}
                            type="d3" isStreaming={isStreaming}
                        />
                    );
                case 'mermaid':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    // Only log when debug logging is enabled and only for debugging
                    if (isDebugLoggingEnabled() && false) {
                        debugLog(`CREATING MERMAID SPEC:`, { text: tokenWithText.text.substring(0, 100) });
                    }
                    // Pass the definition directly to D3Renderer via the mermaidPlugin
                    // We need a spec object that the mermaidPlugin can handle with streaming flag
                    const mermaidSpec = {
                        type: 'mermaid',
                        definition: tokenWithText.text,
                        isStreaming: isStreaming,
                        isMarkdownBlockClosed: true,
                        forceRender: true // Force render even if incomplete
                    };
                    console.log(`🎯 CALLING D3RENDERER WITH MERMAID SPEC:`, mermaidSpec);
                    return <LazyD3Renderer key={sk} spec={mermaidSpec} type="d3" isStreaming={isStreaming} />;

                case 'packet':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={{
                                type: 'packet',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true,
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'music':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={{
                                type: 'music',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true,
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'railroad':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={{
                                type: 'railroad',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true,
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'wavedrom':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={{
                                type: 'wavedrom',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true,
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'flamegraph':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={{
                                type: 'flamegraph',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true,
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'circuitikz':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    // determineTokenType folds every LaTeX-family lang into
                    // this case, so each must resolve to a backend profile.
                    // An unmapped lang degrades to a code block silently, so
                    // the mapping lives in the shared registry and is covered
                    // by the cross-layer guard test.
                    //
                    // A bare ```latex block deliberately stays a code block: it
                    // is usually raw math or prose, and compiling it inside a
                    // circuitikz environment would fail.
                    {
                        const latexProfile = latexProfileForLang(tokenWithText.lang || '');
                        if (!latexProfile) {
                            return <CodeBlock key={sk} token={{ ...tokenWithText, lang: 'latex' }} index={index} />;
                        }
                        // latexPlugin renders server-side via /api/render-latex.
                        // It is the only plugin that depends on the backend, so
                        // it owns its own spinner, abortable fetch, and (when TeX
                        // is not installed) an install notice that keeps the
                        // source visible rather than losing the content.
                        return (
                            <LazyD3Renderer
                                key={sk}
                                spec={{
                                    type: latexProfile,
                                    definition: tokenWithText.text,
                                    isStreaming: isStreaming,
                                    isMarkdownBlockClosed: true,
                                    forceRender: true,
                                }}
                                type="d3"
                                isStreaming={isStreaming}
                            />
                        );
                    }

                case 'drawio':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    return (
                        <LazyD3Renderer
                            spec={{
                                type: 'drawio',
                                definition: tokenWithText.text,
                                isStreaming: isStreaming,
                                forceRender: true
                            }}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'slidecast': {
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;
                    let slidecastSpec: any;
                    try {
                        slidecastSpec = JSON.parse(tokenWithText.text);
                    } catch (err) {
                        // Malformed JSON — degrade gracefully to a code block so
                        // nothing is lost (mirrors the file-operation fallback).
                        return <CodeBlock key={sk} token={{ ...tokenWithText, lang: 'json' }} index={index} />;
                    }
                    if (!slidecastSpec || !Array.isArray(slidecastSpec.frames) || slidecastSpec.frames.length === 0) {
                        return <CodeBlock key={sk} token={{ ...tokenWithText, lang: 'json' }} index={index} />;
                    }

                    // Delegate each frame body back to the existing diagram
                    // pipeline by synthesizing a token of the frame's type and
                    // re-entering renderTokens. This reuses LazyD3Renderer for
                    // every supported diagram type without duplicating specs.
                    const renderFrame = (frame: any, frameKey: string): React.ReactNode => {
                        const frameType = String(frame?.type || '').toLowerCase();
                        const frameText = typeof frame?.spec === 'string' ? frame.spec : '';
                        if (!frameText.trim()) return null;
                        const frameToken: any = {
                            type: frameType,
                            lang: frameType,
                            text: frameText,
                            raw: frameText,
                        };
                        return (
                            <React.Fragment key={frameKey}>
                                {renderTokens([frameToken], enableCodeApply, isDarkMode, true, isStreaming, onOpenShellConfig)}
                            </React.Fragment>
                        );
                    };

                    // Captions are full markdown: parse and re-enter renderTokens
                    // so bold/tables/math/nested diagrams all work in narration.
                    const renderCaption = (markdown: string): React.ReactNode => {
                        try {
                            const capTokens = marked.lexer(markdown);
                            return renderTokens(capTokens as any, enableCodeApply, isDarkMode, true, isStreaming, onOpenShellConfig);
                        } catch {
                            return <span>{markdown}</span>;
                        }
                    };

                    return (
                        <React.Suspense key={sk} fallback={<div style={{ padding: '1em', opacity: 0.5 }}>Loading slidecast…</div>}>
                            <SlidecastRenderer
                                spec={slidecastSpec}
                                renderFrame={renderFrame}
                                renderCaption={renderCaption}
                            />
                        </React.Suspense>
                    );
                }

                case 'vega-lite':
                    if (!hasText(tokenWithText)) return null;

                    let vegaLiteSpec: any;
                    try {
                        // Parse the JSON specification
                        const parsedSpec = JSON.parse(tokenWithText.text);

                        // Create the spec object for D3Renderer
                        vegaLiteSpec = {
                            type: 'vega-lite',
                            ...parsedSpec,  // Spread the parsed JSON
                            isStreaming: isStreaming,
                            forceRender: true
                        };

                    } catch (error) {
                        // If parsing fails, treat as definition string
                        vegaLiteSpec = {
                            type: 'vega-lite',
                            definition: tokenWithText.text,
                            isStreaming: isStreaming,
                            forceRender: true
                        };
                    }

                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={vegaLiteSpec}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'plotly':
                    if (!hasText(tokenWithText)) return null;

                    let plotlySpec: any;
                    try {
                        const parsedPlotly = JSON.parse(tokenWithText.text);
                        plotlySpec = {
                            type: 'plotly',
                            ...parsedPlotly,
                            isStreaming: isStreaming,
                            isMarkdownBlockClosed: true,
                            forceRender: true
                        };
                    } catch (error) {
                        plotlySpec = {
                            type: 'plotly',
                            definition: tokenWithText.text,
                            isStreaming: isStreaming,
                            isMarkdownBlockClosed: true,
                            forceRender: true
                        };
                    }

                    return (
                        <LazyD3Renderer key={sk} spec={plotlySpec} type="d3" isStreaming={isStreaming} />
                    );

                case 'joint':
                case 'jointjs':
                    if (!hasText(tokenWithText) || !tokenWithText.text?.trim()) return null;

                    // Try to parse as JSON first, otherwise treat as definition string
                    let jointSpec;
                    try {
                        jointSpec = JSON.parse(tokenWithText.text);
                        // Ensure it has the joint type
                        if (!jointSpec.type) {
                            jointSpec.type = 'joint';
                        }
                    } catch (error) {
                        // If JSON parsing fails, treat as definition string
                        jointSpec = {
                            type: 'joint',
                            definition: tokenWithText.text,
                            isStreaming: isStreaming,
                            forceRender: true
                        };
                    }

                    return <LazyD3Renderer key={sk} spec={jointSpec} type="d3" isStreaming={isStreaming} />;

                case 'tool':
                    if (!hasText(tokenWithText) || !tokenWithText.toolName) {
                        console.warn('Tool token missing toolName or text:', { hasText: hasText(tokenWithText), toolName: tokenWithText.toolName });
                        return null;
                    }

                    // Strip tool block fence markers if present in content
                    let toolContent = tokenWithText.text || '';
                    // Remove zero-width space escaping from nested code blocks
                    toolContent = toolContent.replace(/`​`​`/g, '```');

                    const fenceMatch = toolContent.match(/^\n*```tool:[^\n]+\n([\s\S]*?)```\n*$/);
                    if (fenceMatch) {
                        toolContent = fenceMatch[1];
                    }

                    // A shell-policy refusal, rendered prominently.  Anchored:
                    // output that merely quotes the sentinel is not a block.
                    const isSecurityError = looksLikeBlockedCommand(toolContent);

                    if (isSecurityError) {
                        const errorMessage = blockedCommandMessage(toolContent);
                        return (
                            <Alert key={sk} message="🚫 Command Blocked" description={makeShellConfigLinkClickable(errorMessage, onOpenShellConfig)} type="warning" showIcon style={{ margin: '16px 0', border: '2px solid #faad14', whiteSpace: 'pre-line' }} />
                        );
                    }

                    // Special handling for thinking content
                    if (tokenWithText.toolName?.startsWith('thinking_')) {
                        return (
                            <ThinkingBlock key={sk} isDarkMode={isDarkMode} isStreaming={isStreaming}>
                                {toolContent}
                            </ThinkingBlock>
                        );
                    }

                    // Only log successful tool rendering when debug logging is enabled
                    if (isDebugLoggingEnabled()) {
                        debugLog('Successfully rendering tool block:', { toolName: tokenWithText.toolName, contentLength: toolContent.length });
                    }
                    return (
                        <ToolBlock key={sk} toolName={tokenWithText.toolName} content={toolContent} isDarkMode={isDarkMode} onOpenShellConfig={onOpenShellConfig} />
                    );

                case 'd3':
                    if (!hasText(tokenWithText)) return null;
                    // Parse the D3 spec text into an object.
                    // Unlike other diagram types, D3 specs may use JS expression
                    // syntax with unquoted keys: ({ type: "force-directed", ... })
                    let d3Spec: any;
                    try {
                        d3Spec = parseD3Spec(tokenWithText.text);
                        if (d3Spec && !d3Spec.type) {
                            // Treat "chart" as an alias for "type" (some LLMs emit {"chart":"mermaid",...})
                            // then the fence language (a chord fence may omit "type").
                            d3Spec.type = d3Spec.chart || d3TypeForFenceLang(tokenWithText.lang) || 'd3';
                        }
                    } catch (_) {
                        // Parsing failed — pass the raw string for D3Renderer
                        // to show as a spec preview during streaming
                        d3Spec = null;
                    }

                    return (
                        <LazyD3Renderer
                            key={sk}
                            spec={d3Spec || tokenWithText.text}
                            type="d3"
                            isStreaming={isStreaming}
                        />
                    );

                case 'code':
                    if (!isCodeToken(tokenWithText)) return null; // Type guard

                    // Skip empty code blocks
                    if (!tokenWithText.text || tokenWithText.text.trim() === '') {
                        console.log('Skipping empty code block');
                        return null;
                    }

                    // CORE FIX: Check if this code block contains diff content and should use file-based language detection
                    const rawCodeText = decodeHtmlEntities(tokenWithText.text || '');

                    // Add debugging to see if this fix is being triggered
                    const isDiffContent = rawCodeText.includes('diff --git') ||
                        rawCodeText.includes('new file mode') ||
                        rawCodeText.includes('deleted file mode') ||
                        (rawCodeText.includes('+++') && rawCodeText.includes('---'));

                    if ((!tokenWithText.lang || tokenWithText.lang === 'plaintext') &&
                        isDiffContent) {

                        console.log('🔍 DIFF_FIX: Applying language fix for diff content:', {
                            hasLang: !!tokenWithText.lang,
                            currentLang: tokenWithText.lang,
                            contentPreview: rawCodeText.substring(0, 100)
                        });

                        // Extract file path from diff content
                        const lines = rawCodeText.split('\n');
                        for (const line of lines) {
                            // Handle both standard format and malformed Gemini format
                            const gitMatch = line.match(/diff --git (?:a\/)?([^\/]*(?:\/[^\/]*)*) (?:b\/)?(.*)$/);
                            if (gitMatch) {
                                // For new files, prefer target path; for deleted files, prefer source path
                                const filePath = gitMatch[1] === '/dev/null' ? gitMatch[2] :
                                    gitMatch[2] === '/dev/null' ? gitMatch[1] :
                                        (gitMatch[2] || gitMatch[1]);
                                tokenWithText.lang = detectLanguage(filePath);
                                console.log('🔍 DIFF_FIX: Language detection result:', {
                                    filePath,
                                    detectedLang: tokenWithText.lang,
                                    gitMatch1: gitMatch[1],
                                    gitMatch2: gitMatch[2]
                                });
                                break;
                            }
                        }
                    } else if (isDiffContent) {
                        console.log('🔍 DIFF_FIX: Diff content detected but not applying fix:', {
                            hasLang: !!tokenWithText.lang,
                            currentLang: tokenWithText.lang,
                            reason: tokenWithText.lang && tokenWithText.lang !== 'plaintext' ? 'already has language' : 'unknown'
                        });
                    }

                    // Add safety check for tool blocks that might have slipped through
                    if (tokenWithText.lang?.startsWith('tool:')) {
                        console.error('CRITICAL ERROR: Tool block reached code case!', { lang: tokenWithText.lang, determinedType });
                        // Force redirect to tool rendering
                        return <ToolBlock key={sk} toolName={tokenWithText.lang.substring(5)} content={tokenWithText.text} isDarkMode={isDarkMode} onOpenShellConfig={onOpenShellConfig} />
                    }

                    // Check for file operations first
                    if (detectFileOperationSyntax(tokenWithText.text)) {
                        const safetyResult = renderFileOperationSafely(tokenWithText.text);

                        if (safetyResult.shouldRender) {
                            return (
                                <FileOperationRenderer
                                    key={sk}
                                    content={tokenWithText.text}
                                    enableApply={enableCodeApply}
                                />
                            );
                        } else {
                            // Render as safe code block with warnings
                            return (
                                <div key={sk}>
                                    {safetyResult.warnings.length > 0 && (
                                        <Alert
                                            type="warning"
                                            message="File Operation Warnings"
                                            description={safetyResult.warnings.join(', ')}
                                            style={{ marginBottom: 8 }}
                                        />
                                    )}
                                    <CodeBlock token={{ ...tokenWithText, text: safetyResult.safeContent }} index={index} />
                                </div>
                            );
                        }
                    }

                    // Pass the original lang tag (or plaintext) for highlighting
                    const codeToken = { ...tokenWithText, text: rawCodeText, lang: tokenWithText.lang || 'plaintext' };
                    // Decode HTML entities before passing to CodeBlock
                    const decodedToken = {
                        ...codeToken,
                        text: decodeHtmlEntities(codeToken.text)
                    };
                    // Only the block still arriving changes between flushes,
                    // and an unclosed fence is always the message's last
                    // content token.  Closed blocks earlier in the message
                    // keep their highlight.
                    const isArrivingBlock = isStreaming &&
                        !tokens.slice(index + 1).some(t => t.type !== 'space');
                    return <CodeBlock key={sk} token={decodedToken} index={index} isStreaming={isArrivingBlock} />;

                // --- Handle Standard Markdown Elements ---
                case 'paragraph':
                    // Render paragraph, processing inline tokens recursively
                    const pTokens = (token as Tokens.Paragraph).tokens || [];

                    // Math shortcut: join the leaf text and split on markers.
                    // Only safe when every child is a plain text leaf — for a
                    // styled child (strong/em/codespan) `.text` is its bare
                    // inner text, so joining silently dropped the styling from
                    // any paragraph that also contained inline math. Styled
                    // paragraphs recurse instead; each leaf text token renders
                    // its own markers in the 'text' case.
                    const paragraphContent = pTokens.map(t => (t as TokenWithText).text || '').join('');
                    const allPlainText = pTokens.every(t => t.type === 'text' && !((t as TokenWithText).tokens?.length));
                    if (allPlainText && paragraphContent.includes(MATH_INLINE_MARKER_PREFIX)) {
                        return <p key={sk}>{renderWithInlineMath(paragraphContent)}</p>;
                    }

                    // Filter out genuinely empty text tokens (text === ""), but
                    // preserve whitespace-only tokens like " " that serve as
                    // separators between inline elements (em, strong, codespan).
                    // Also preserve standalone newline tokens ("\n") that appear
                    // between inline-styled elements in verse/poetry — the
                    // 'text' case converts these to <br/>.
                    const filteredPTokens = pTokens.filter(t => t.type !== 'text' || (t as TokenWithText).text !== '' || (t as TokenWithText).text === '\n');
                    if (filteredPTokens.length === 0) return null; // Don't render empty paragraphs
                    return <p key={sk}>{renderTokens(filteredPTokens, enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</p>;

                case 'list':
                    // Render list, processing items recursively
                    const listToken = token as Tokens.List;
                    const ListTag = listToken.ordered ? 'ol' : 'ul';
                    return (
                        <ListTag key={sk} start={listToken.ordered ? (listToken.start || 1) : undefined}>
                            {listToken.items.map((item, itemIndex) => (
                                // Render list items using the 'list_item' case below
                                <React.Fragment key={itemIndex}>
                                    {renderTokens([item], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}
                                </React.Fragment>
                            ))}
                        </ListTag>
                    );

                case 'list_item':
                    const listItemToken = token as Tokens.ListItem;

                    const itemContent = renderTokens(listItemToken.tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig);

                    // Handle task list items
                    if (listItemToken.task) {
                        return (
                            <li key={sk} style={{ listStyle: 'none' }}>
                                <input
                                    type="checkbox"
                                    checked={listItemToken.checked}
                                    id={`task-checkbox-${sk}-${Math.random().toString(36).substring(2, 9)}`}
                                    name={`task-checkbox-${sk}`}
                                    readOnly
                                    style={{ marginRight: '0.5em', verticalAlign: 'middle' }}
                                />
                                {itemContent}
                            </li>
                        );
                    }
                    // Regular list item
                    return <li key={sk}>{itemContent}</li>;

                case 'table':
                    const tableToken = token as Tokens.Table;
                    return (
                        <SortableTable
                            key={sk}
                            viewId={sk}
                            markdown={tableToken.raw}
                            isDarkMode={isDarkMode}
                            headerText={tableToken.header.map(cell => cell.text)}
                            rowText={tableToken.rows.map(row => row.map(cell => cell.text))}
                            align={tableToken.align}
                            renderHeader={(col) => {
                                const cell = tableToken.header[col];
                                return renderTokens(cell.tokens || [{ type: 'text', text: cell.text }], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig);
                            }}
                            renderCell={(row, col) => renderTokens(tableToken.rows[row]?.[col]?.tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}
                        />
                    );

                case 'html':
                    if (!hasText(tokenWithText)) return null;

                    // Server rejection markers are consumed by the diff pre-pass
                    // above (hashed from token.raw). A comment has no tag name,
                    // so the tag-allowlist test below would fall through and
                    // print it as literal text.
                    if (isDiffRejectedMarkerBlock(tokenWithText.text)) return null;

                    // Any other lone HTML comment -- tool-group markers, the
                    // legacy <!-- TOOL_GROUP:id --> placeholder -- is markup
                    // for the renderer, never content.  Without this it fell
                    // through to the final <div> and printed literally.  A
                    // TOOL_BLOCK_START…END block holds several comments, so
                    // the no-inner-"-->" test leaves it for the matcher below.
                    if (/^\s*<!--(?:(?!-->)[\s\S])*-->\s*$/.test(tokenWithText.text)) return null;

                    // Check for malformed tool blocks and hide them instead of leaking
                    if (tokenWithText.text.includes('<!-- TOOL_BLOCK_START:') &&
                        tokenWithText.text.includes('<!-- TOOL_BLOCK_END:')) {
                        // This is a tool block but didn't match the regex - likely malformed
                        console.warn('Malformed tool block detected, hiding from output:', tokenWithText.text.substring(0, 100));
                        return null;
                    }

                    // Match format: <!-- TOOL_BLOCK_START:toolName|displayHeader|toolId -->
                    // The displayHeader may contain | characters. The tool_id is the final
                    // |-delimited segment before " -->"; it is provider-specific (toolu_… for
                    // Bedrock/Anthropic, call_… for OpenAI/z.ai) and never contains |, > or whitespace.
                    // Matching [^|>\s]+ for the id forces all header pipes into the displayHeader capture.
                    const HTMLtoolBlockMatch = tokenWithText.text.match(/<!-- TOOL_BLOCK_START:(mcp_\w+)\|(.+?)\|[^|>\s]+ -->\s*([\s\S]*?)\s*<!-- TOOL_BLOCK_END:\1\|[^|>\s]+ -->/);
                    if (HTMLtoolBlockMatch) {
                        const [, toolName, displayHeader, toolContent] = HTMLtoolBlockMatch;

                        // Special handling for thinking tools

                        // Extract verification status from HTML comment attributes
                        const verifiedMatch = tokenWithText.text.match(/data-verified="(true|false)"/);
                        const errorMatch = tokenWithText.text.match(/data-error="([^"]*)"/);

                        const verified = verifiedMatch ? verifiedMatch[1] === 'true' : undefined;
                        const verificationError = errorMatch ? errorMatch[1] : undefined;
                        if (toolName === 'mcp_sequentialthinking' || toolName.includes('thinking')) {
                            return (
                                <ThinkingBlock key={sk} isDarkMode={isDarkMode} isStreaming={isStreaming}>
                                    {toolContent}
                                </ThinkingBlock>
                            );
                        }

                        // Regular tool blocks
                        return (
                            <ToolBlock
                                key={sk}
                                toolName={`${toolName}|${displayHeader}`}
                                content={toolContent}
                                isDarkMode={isDarkMode}
                                onOpenShellConfig={onOpenShellConfig}
                                verified={verified}
                                verificationError={verificationError}
                            />
                        );
                    }

                    // CRITICAL: Check for math expressions FIRST before any other HTML processing
                    const htmlContent = tokenWithText.text;

                    // Check for KATEX/LATEX math expressions
                    if (htmlContent.includes('MATH_DISPLAY:')) {
                        const mathMatch = htmlContent.match(/MATH_DISPLAY:([^<]*)/s);
                        if (mathMatch) {
                            console.log('🔍 MATH_DISPLAY extraction:', {
                                htmlContent: htmlContent.substring(0, 200),
                                extractedMath: mathMatch[1]
                            });
                            return <MathRenderer key={index} math={mathMatch[1]} displayMode={true} />;
                        }
                    }
                    // Inline math is handled by the marker-aware path below.
                    // The previous `MATH_INLINE:([^<]*)` guard here captured
                    // greedily past the marker's closing bracket, so it both
                    // intercepted the marker before proper extraction AND fed
                    // KaTeX a trailing '⟩'. Delegating removes that hazard.
                    if (htmlContent.includes(MATH_INLINE_MARKER_PREFIX)) {
                        return <React.Fragment key={index}>{renderWithInlineMath(htmlContent)}</React.Fragment>;
                    }

                    // Handle thinking blocks - check for thinking-data tags
                    if (tokenWithText.text.includes('thinking-wrapper') || tokenWithText.text.match(/<thinking-data>([\s\S]*?)<\/thinking-data>/)) {
                        console.log('🤔 Detected thinking-data tag in HTML token:', tokenWithText.text.substring(0, 100));
                        const match = tokenWithText.text.match(/<thinking-data>([\s\S]*?)<\/thinking-data>/);
                        if (match) {
                            const content = match[1];
                            console.log('🤔 Extracted thinking content:', content.substring(0, 50) + '...');
                            console.log('🤔 Returning ThinkingBlock component');
                            return <ThinkingBlock key={sk} isDarkMode={isDarkMode} isStreaming={isStreaming}>{content}</ThinkingBlock>;
                        }
                    }

                    // Be cautious with dangerouslySetInnerHTML

                    // List of known/safe HTML tags that we want to actually render as HTML
                    const knownHtmlTags = [
                        'div', 'span', 'p', 'br', 'hr', 'strong', 'em', 'b', 'i', 'u', 's',
                        'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'button',
                        'ul', 'ol', 'li', 'dl', 'dt', 'dd',
                        'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption',
                        'a', 'img', 'video', 'audio',
                        'blockquote', 'pre', 'code',
                        'details', 'summary', 'section',
                        // D-017 (w3-05/w3-06): these inline semantic tags are already on the
                        // DOMPurify (sanitizeModelHtml) allowlist, so the security boundary
                        // accepts them — but this pre-gate omitted them, dumping any fragment
                        // containing them as LITERAL angle-bracket text (H<sub>2</sub>O,
                        // <kbd>, <mark>, <abbr>, <small>, ...). Keep the two allowlists in sync.
                        'sub', 'sup', 'kbd', 'mark', 'abbr', 'small', 'samp', 'var', 'ins',
                        'math', 'mi', 'mo', 'mn', 'mrow', 'mfrac', 'msup', 'msub', 'msubsup', 'msqrt', 'mroot',
                        'thinking-data'

                    ];

                    // Strip event handlers and javascript: hrefs before any raw HTML render.
                    // The tag-name allowlist below only checks tag names, not attributes,
                    // so <button onclick="alert(1)"> would otherwise pass straight through.
                    // DOMPurify (sanitizeModelHtml) is the authoritative parser-based
                    // pass; the regex below is a cheap defense-in-depth pre-strip
                    // (ASR F-026 — regex alone is bypassable, never the boundary).
                    const sanitizeInlineHtml = (raw: string): string => {
                        let s = raw;
                        s = s.replace(/\s*on\w+\s*=\s*"[^"]*"/gi, '');
                        s = s.replace(/\s*on\w+\s*=\s*'[^']*'/gi, '');
                        s = s.replace(/\s*on\w+\s*=\s*[^\s>]*/gi, '');
                        s = s.replace(/href\s*=\s*"javascript:[^"]*"/gi, 'href="#"');
                        s = s.replace(/href\s*=\s*'javascript:[^']*'/gi, "href='#'");
                        return sanitizeModelHtml(s);
                    };

                    // Check for angle-bracketed math markers first
                    if (htmlContent.includes(MATH_INLINE_MARKER_PREFIX)) {
                        return <React.Fragment key={sk}>{renderWithInlineMath(htmlContent)}</React.Fragment>;
                    }

                    // Check if this is a MathML element and render it inline
                    if (htmlContent.match(/^<(math|mi|mo|mn|mrow|mfrac|msup|msub|msubsup|msqrt|mroot)/)) {
                        try {
                            const mathWithNamespace = htmlContent.includes('xmlns=')
                                ? htmlContent
                                : htmlContent.replace('<math', '<math xmlns="http://www.w3.org/1998/Math/MathML"');
                            // ASR F-026: model-supplied MathML — sanitize (keeps MathML, strips scripts/handlers).
                            return <span key={sk} dangerouslySetInnerHTML={{ __html: sanitizeMathMl(mathWithNamespace) }} />;
                        } catch (error) {
                            return <span key={sk}>{htmlContent}</span>;
                        }
                    }

                    // Detect throttling/rate limit messages and render them directly
                    // These contain interactive retry buttons that must not be escaped
                    const isThrottlingMessage = htmlContent.includes('throttle-retry-button') ||
                        (htmlContent.includes('Rate Limit') && htmlContent.includes('<button'));
                    const isAuthRetryMessage = htmlContent.includes('auth-error-retry-button');

                    if (isAuthRetryMessage) {
                        return <div key={sk} dangerouslySetInnerHTML={{ __html: sanitizeInlineHtml(htmlContent) }} />;
                    }
                    if (isThrottlingMessage) {
                        return <div key={sk} dangerouslySetInnerHTML={{ __html: sanitizeInlineHtml(htmlContent) }} />;
                    }
                    // Check if this is a wrapped MathML block
                    if (htmlContent.includes('class="mathml-block"')) {
                        return <div key={sk} dangerouslySetInnerHTML={{ __html: sanitizeInlineHtml(htmlContent) }} />;
                    }

                    // Base64-encoded display math — protects \\, &, etc. from
                    // markdown escape processing (see extraction step in lexedTokens)
                    if (htmlContent.includes('math-display-encoded')) {
                        const encodedMatch = htmlContent.match(/data-math="([^"]*)"/);
                        if (encodedMatch) {
                            try {
                                const math = decodeURIComponent(escape(atob(encodedMatch[1])));
                                return <MathRenderer key={sk} math={math} displayMode={true} />;
                            } catch (e) {
                                console.warn('Failed to decode display math:', e);
                            }
                        }
                    }

                    // Check for KATEX/LATEX math expressions
                    if (htmlContent.includes('MATH_DISPLAY:')) {
                        const mathMatch = htmlContent.match(/MATH_DISPLAY:([^<]*)/s);
                        if (mathMatch) return <MathRenderer key={sk} math={mathMatch[1]} displayMode={true} />;
                    }
                    // Inline-math markers were already handled earlier in this
                    // case by the marker-aware branch, so no MATH_INLINE guard
                    // is needed here. The former `math-inline-span` variant was
                    // dead code: nothing in the pipeline emits that class.

                    const tagMatches = htmlContent.match(/<\/?([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>/g);

                    if (tagMatches) {
                        const hasUnknownTags = tagMatches.some(tag => {
                            const tagName = tag.match(/<\/?([a-zA-Z][a-zA-Z0-9]*)/)?.[1]?.toLowerCase();
                            return tagName && !knownHtmlTags.includes(tagName);
                        });

                        if (hasUnknownTags) {
                            // If there are unknown tags, render as literal text
                            return <span key={sk}>{htmlContent}</span>;
                        }

                        // All tags are known safe HTML tags - render as HTML.
                        // D-019: author-hardcoded inline-style colours are not
                        // theme-aware; remediate any that fail the contrast floor
                        // against the active theme surface before rendering.
                        const remediatedHtml = remediateInlineStyleContrast(sanitizeInlineHtml(htmlContent), isDarkMode);
                        // D-018: a run reassembled from a torn-apart inline styled
                        // span (coalesceInlineHtmlTokens) must render INLINE so the
                        // chip keeps its fill+text and adjacent chips flow together;
                        // a block <div> would stack them and break inline context.
                        if ((tokenWithText as any)._coalescedInline) {
                            return <span key={sk} dangerouslySetInnerHTML={{ __html: remediatedHtml }} />;
                        }
                        return <div key={sk} dangerouslySetInnerHTML={{ __html: remediatedHtml }} />;
                    }

                    // Render as text content to avoid HTML parsing issues with angle brackets
                    return <div key={sk}>{decodeHtmlEntities(htmlContent)}</div>;

                case 'text':
                    if (!hasText(tokenWithText)) return null;
                    let decodedText = decodeHtmlEntities(tokenWithText.text);

                    // Preserve line breaks between inline-styled content.
                    // When the tokenizer splits lines at inline markup boundaries,
                    // it emits standalone "\n" text tokens (e.g. verse, poetry, or
                    // any content where each line is fully wrapped in em/strong/code).
                    // Convert these to <br/> so the author's line structure is preserved.
                    if (decodedText === '\n') return <br key={sk} />;

                    // Check for encoded tool blocks
                    const toolBlockMatch = decodedText.match(/⟨TOOL:(mcp_\w+)\|([^|]+)\|([^⟩]+)⟩/);
                    if (toolBlockMatch) {
                        const [, toolName, displayHeader, encodedContent] = toolBlockMatch;

                        // Decode the content
                        let toolContent;
                        try {
                            toolContent = encodedContent === 'LOADING' ? '⏳ Running...' :
                                decodeURIComponent(escape(atob(encodedContent)));
                        } catch (e) {
                            console.error('Failed to decode tool content:', e);
                            toolContent = 'Error decoding tool content';
                        }

                        // Render as ThinkingBlock or ToolBlock
                        return toolName === 'mcp_sequentialthinking' || toolName.includes('thinking') ?
                            <ThinkingBlock key={sk} isDarkMode={isDarkMode} isStreaming={isStreaming}>{toolContent}</ThinkingBlock> :
                            <ToolBlock key={sk} toolName={`${toolName}|${displayHeader}`} content={toolContent} isDarkMode={isDarkMode} />;
                    }

                    // Handle thinking block tokens
                    const thinkMatch = decodedText.match(THINKING_MARKER_RE);
                    if (thinkMatch) {
                        const [, turnId, idxStr] = thinkMatch;
                        return <LiveThinkingBlock key={sk} turnId={turnId}
                                                  index={Number(idxStr)}
                                                  isDarkMode={isDarkMode} />;
                    }

                    // A 'text' token with nested inline tokens (strong, em,
                    // codespan, ...) is how marked emits a tight list item: its
                    // `.text` is the RAW inline markdown and `.tokens` are the
                    // parsed children. Descend into the children so the
                    // markdown is styled; each leaf text token handles its own
                    // math markers below. Splitting the raw `.text` here
                    // instead printed `**bold**` and `` `code` `` literally in
                    // any list item that also contained inline math.
                    if (tokenWithText.tokens && tokenWithText.tokens.length > 0) {
                        return renderTokens(tokenWithText.tokens, enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig);
                    }

                    // Handle math expressions in leaf text tokens
                    if (decodedText.includes(MATH_INLINE_MARKER_PREFIX)) {
                        return <>{renderWithInlineMath(decodedText)}</>;
                    }

                    {
                        // Preformatted block content (no lang tag) can arrive as a
                        // text token — during streaming before the closing fence
                        // arrives, when preprocessing strips bare fences, or as
                        // indented content under a list item. Those keep their
                        // leading indentation, so preserve their whitespace.
                        //
                        // A bare "contains a newline" test also caught ordinary
                        // soft-wrapped prose, boxing mid-sentence fragments in a
                        // monospace <pre> nested illegally inside <p>.
                        if (isPreformattedTextToken(decodedText)) {
                            return (
                                <pre key={sk} style={{
                                    margin: '0.5em 0',
                                    padding: '12px 16px',
                                    borderRadius: '6px',
                                    overflow: 'auto',
                                    whiteSpace: 'pre',
                                    fontFamily: 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace',
                                    fontSize: '0.85em',
                                    backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                                    border: `1px solid ${isDarkMode ? '#303030' : '#e1e4e8'}`,
                                }}>{decodedText}</pre>
                            );
                        }
                        return decodedText;
                    }

                // --- Handle Inline Markdown Elements (Recursively) ---
                case 'strong':
                    return <strong key={sk}>{renderTokens((token as Tokens.Strong).tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</strong>;
                case 'em':
                    return <em key={sk}>{renderTokens((token as Tokens.Em).tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</em>;
                case 'codespan':
                    if (!hasText(tokenWithText)) return null;
                    // No-chrome inline music notation: `music: C4/q, D4/q`
                    if (/^music:\s*/i.test(tokenWithText.text)) {
                        const dsl = tokenWithText.text.replace(/^music:\s*/i, '').trim();
                        if (dsl) return <MusicInlineRenderer key={sk} dsl={dsl} isDarkMode={isDarkMode} />;
                    }
                    const decodedCode = decodeHtmlEntities(tokenWithText.text);
                    // Use text content instead of dangerouslySetInnerHTML to prevent HTML parsing issues
                    return <code key={sk}>{decodedCode}</code>;
                case 'br':
                    return <br key={sk} />;
                case 'del':
                    return <del key={sk}>{renderTokens((token as Tokens.Del).tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</del>;

                case 'link':
                    const linkToken = token as Tokens.Link;
                    // ziya://chat|project links are followed in-app by
                    // ZiyaLinkNavigator (document-level click handler); mark
                    // them so they read as "opens a conversation", not a URL.
                    const isInAppLink = typeof linkToken.href === 'string' && linkToken.href.startsWith('ziya://');
                    // A relative or file:// href names a file on disk: open,
                    // reveal or drag it (FilePathLink).  Explicit links only;
                    // codespans and block headers are deliberately not detected.
                    const linkedFilePath = isInAppLink ? null : fileLinkPath(linkToken.href);
                    if (linkedFilePath) {
                        return <FilePathLink key={sk} path={linkedFilePath} title={linkToken.title ?? undefined}
                        >{renderTokens(linkToken.tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</FilePathLink>;
                    }
                    return <a key={sk} href={safeLinkHref(linkToken.href)}
                        className={isInAppLink ? 'ziya-link' : undefined}
                        title={linkToken.title ?? (isInAppLink ? 'Open in Ziya' : undefined)}
                    >{isInAppLink && '↪ '}{renderTokens(linkToken.tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</a>;

                case 'escape':
                    if (!hasText(tokenWithText)) return null;
                    return decodeHtmlEntities(tokenWithText.text || '');

                case 'image':
                    const imageToken = token as Tokens.Image;
                    // Check if href is a valid URL or path before rendering
                    const imageHref = imageToken.href || '';
                    // Skip rendering if href is empty or contains template literals
                    if (!imageHref || imageHref.includes('{') || imageHref.includes('}')) {
                        console.warn('Invalid image URL detected:', imageHref);
                        return <span key={sk}>[Invalid image: {imageToken.text || 'No description'}]</span>;
                    }
                    // Only render valid image URLs
                    return <img key={sk} src={imageHref} alt={imageToken.text || ''} title={imageToken.title ?? undefined} />;

                // --- Other Block Types ---
                case 'heading':
                    const headingToken = token as Tokens.Heading;
                    const Tag = `h${headingToken.depth}` as keyof JSX.IntrinsicElements;
                    return <Tag key={sk}>{renderTokens(headingToken.tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</Tag>;
                case 'hr':
                    return <hr key={sk} />;
                case 'blockquote': {
                    // D-011: give the blockquote a visible boundary (left rule +
                    // muted colour + faint fill) resolved FROM the active theme,
                    // so quoted text is distinct from an indented paragraph and
                    // the 3:1 graphical-boundary floor is met on both surfaces.
                    const bq = blockquoteTheme(isDarkMode);
                    return <blockquote key={sk} style={{
                        borderLeft: `4px solid ${bq.borderColor}`,
                        color: bq.textColor,
                        background: bq.background,
                        margin: '0.6em 0',
                        padding: '0.4em 0.9em',
                        borderRadius: '3px',
                    }}>{renderTokens((token as Tokens.Blockquote).tokens || [], enableCodeApply, isDarkMode, isSubRender, isStreaming, onOpenShellConfig)}</blockquote>;
                }
                case 'space': // Usually ignored
                    return null;

                // --- Fallback ---
                case 'unknown':
                default:
                    console.warn("Unhandled token type in renderTokens switch:", token.type, token);
                    // Attempt to render raw text if available
                    return hasText(tokenWithText) ? <span key={sk}>{decodeHtmlEntities(tokenWithText.text || '')}</span> : null;
            }
        } catch (error) {
            console.error(`Error rendering token index ${index} (type: ${token.type}):`, error);
            // Fallback for errors during rendering a specific token
            return <div key={sk} style={{ color: 'red' }}>[Error rendering content]</div>;
        }
    });
};

// Function to split multi-file diffs into separate diffs
const splitMultiFileDiffs = (diffText: string): string[] => {
    if (!diffText) return [];

    // Regular expression to match the start of a new file diff
    const fileHeaderRegex = /^diff --git .*$/m;

    // If the diff doesn't start with a proper header, return it as is
    if (!diffText.match(fileHeaderRegex)) {
        return [diffText];
    }

    const fileDiffs: string[] = [];
    let currentDiff = '';
    let lines = diffText.split('\n');

    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];

        // If we find a new file header and we already have content,
        // save the current diff and start a new one
        if (line.match(fileHeaderRegex) && currentDiff) {
            fileDiffs.push(currentDiff);
            currentDiff = line;
        } else {
            // Add the line to the current diff
            currentDiff = currentDiff ? `${currentDiff}\n${line}` : line;
        }
    }

    // Add the last diff if there's any content
    if (currentDiff) {
        fileDiffs.push(currentDiff);
    }

    return fileDiffs;
};

// Function to handle multi-file diffs with proper recursive rendering
const renderMultiFileDiff = (token: TokenWithText, index: number, enableCodeApply: boolean, isDarkMode: boolean, onOpenShellConfig?: () => void, supersededFileIndices: Set<number> = new Set(), isStreaming: boolean = false, fenceClosed: boolean = false): JSX.Element => {
    // Split the diff into separate file diffs
    const fileDiffs = splitMultiFileDiffs(token.text);

    // If there's only one diff or splitting failed, render as a single diff
    if (fileDiffs.length <= 1) {
        return (
            <DiffToken
                key={index}
                token={{ ...token, text: token.text.trim() }}
                index={index}
                enableCodeApply={enableCodeApply}
                isDarkMode={isDarkMode}
                isStreaming={isStreaming}
            />
        );
    }

    // Render each file diff as a complete component with its own controls
    return (
        <div key={index} className="multi-file-diff">
            {fileDiffs.map((diffContent, fileIndex) => {
                // Create a stable key for each file diff
                const stableKey = `diff-${index}-file-${fileIndex}`;

                // NEW-2a: omit a superseded file-section entirely in an export
                // (see isPrintExportMode / DiffToken).  In the live session it is
                // faded; in a document it is low-contrast noise.
                if (supersededFileIndices.has(fileIndex) && isPrintExportMode()) {
                    return null;
                }

                // Wrap each diff in markdown code block syntax for proper rendering
                const wrappedDiff = `\`\`\`diff\n${diffContent}\n\`\`\``;

                // Per-section gate.  supersededFileIndices is per-file, so the
                // superseded exception cannot be folded into the single flag the
                // caller passes: a retracted section stays gated on the whole
                // response while its siblings release at fence close.  `arrived`
                // carries the PARENT block's fence state -- wrappedDiff above is
                // a synthetic closed fence and would always read as arrived.
                const fileStreaming = isApplyGated({
                    messageStreaming: isStreaming,
                    superseded: supersededFileIndices.has(fileIndex),
                    diff: diffContent,
                    arrived: fenceClosed,
                });

                return (
                    <div key={stableKey} className="multi-file-diff-container" style={{ marginBottom: '20px' }}>
                        {/* Use a separate MarkdownRenderer instance for each file diff */}
                        <MarkdownRenderer
                            markdown={wrappedDiff}
                            enableCodeApply={enableCodeApply}
                            onOpenShellConfig={onOpenShellConfig}
                            forceRender={true}
                            superseded={supersededFileIndices.has(fileIndex)}
                            // Without this the nested renderer defaults to false and a
                            // genuinely mid-stream multi-file diff would offer an Apply
                            // button for a half-arrived patch.
                            isStreaming={fileStreaming}
                            // isMarkdownBlockClosed will be true by default for sub-renders if they get a complete diff
                            isSubRender={true}
                        />
                    </div>
                );
            })}
        </div>
    );
};

interface MarkdownRendererProps {
    markdown: string;
    isStreaming?: boolean;
    enableCodeApply: boolean;
    forceRender?: boolean;
    isSubRender?: boolean; // Add flag to prevent infinite recursion
    // When true, a single newline becomes a hard <br> (GFM breaks).  Default
    // false preserves CommonMark semantics for the shared chat renderer; the
    // task-card inspector opts in so streamed prose keeps its line breaks.
    breaks?: boolean;
    onOpenShellConfig?: () => void;
    role?: 'human' | 'assistant' | 'system';
    superseded?: boolean;
}

// Configure marked options
const markedOptions = {
    gfm: true,
    breaks: false,
    pedantic: false
};

// Override the GFM 'del' (strikethrough) tokenizer to require double tildes (~~).
// By default, marked also matches single tildes (~text~), which causes false
// positives when tildes are used conversationally (e.g. "~32px", "~10px").
// The extensions array overrides the built-in 'del' inline rule by name, but
// we must also disable the core GFM strikethrough via the tokenizer option
// to prevent the built-in single-tilde rule from firing first.
marked.use({
    extensions: [{
        name: 'del',
        level: 'inline' as const,
        start(src: string) {
            return src.match(/~~(?=[^\s~])/)?.index;
        },
        tokenizer(this: any, src: string) {
            const match = src.match(/^~~(?=[^\s~])([\s\S]*?[^\s~])~~(?=[^~]|$)/);
            if (match) {
                return {
                    type: 'del',
                    raw: match[0],
                    text: match[1],
                    tokens: this.lexer.inlineTokens(match[1]),
                };
            }
            return undefined;
        },
    }],
    tokenizer: {
        // Disable the built-in single-tilde strikethrough rule.
        // NOTE: returning `false` from a tokenizer override tells marked to
        // FALL BACK to the built-in tokenizer (which matches single tildes) —
        // the opposite of skipping it. Return `undefined` instead, which is
        // falsy to the lexer (rule produces no token) without triggering the
        // fallback chain in marked's use() wrapper.
        del(src: string): any {
            const match = src.match(/^~~(?=[^\s~])([\s\S]*?[^\s~])~~(?=[^~]|$)/);
            if (match) {
                return {
                    type: 'del',
                    raw: match[0],
                    text: match[1],
                };
            }
            return undefined;
        },
    },
});

// Shared LaTeX copy handler — single document listener instead of one per
// MathRenderer instance.  Each instance registers via the Map; the listener
// walks up from the selection anchor to find the owning element.

const _mathCopyRegistry = new Map<HTMLElement, { math: string; displayMode: boolean }>();
let _mathCopyListenerInstalled = false;

function _installMathCopyListener() {
    if (_mathCopyListenerInstalled) return;
    _mathCopyListenerInstalled = true;

    document.addEventListener('copy', (e: ClipboardEvent) => {
        const selection = window.getSelection();
        if (!selection) return;

        let node: Node | null = selection.anchorNode;
        while (node) {
            if (node instanceof HTMLElement && _mathCopyRegistry.has(node)) {
                const { math, displayMode } = _mathCopyRegistry.get(node)!;
                e.preventDefault();
                const delimiter = displayMode ? '$$' : '$';
                e.clipboardData?.setData('text/plain', `${delimiter}${math}${delimiter}`);
                message.success('LaTeX copied to clipboard');
                return;
            }
            node = node.parentNode;
        }
    });
}

// Re-exported so existing importers (and the suites that pin these
// transforms) keep a stable entry point while the implementation lives in the
// module shared with the exporter.  Adding a correction to the shared module
// reaches the browser AND the exporter; adding one here would not.
export {
    sanitizeMathForKatex,
    KATEX_RENDER_OPTIONS,
    normalizeMarkdownEscapesInMath,
    normalizeUnsupportedMathEnvironments,
    escapeUnderscoresInTextCommands,
    normalizeSemicolonSpacing,
    KATEX_ERROR_COLOR,
} from '../utils/mathSanitizer';

// KaTeX for the paths that produce an HTML string instead of mounting
// MathRenderer (a thinking block injects its body as HTML, so it cannot host a
// React child).  Cached at module scope so expand/collapse does not re-import.
let _katexModulePromise: Promise<any> | null = null;
const loadKatexModule = (): Promise<any> => {
    if (!_katexModulePromise) {
        _katexModulePromise = import('katex')
            .then(async mod => {
                // mhchem mutates the KaTeX singleton, so it must load after it.
                try {
                    await import('katex/contrib/mhchem');
                } catch (e) {
                    console.warn('mhchem extension unavailable; \\ce{} will not render', e);
                }
                return mod;
            })
            .catch(error => {
                console.warn('Failed to load KaTeX:', error);
                return null;
            });
    }
    return _katexModulePromise;
};

const escapeHtmlText = (text: string): string =>
    text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/**
 * Render the markers left by protectThinkingMath into KaTeX HTML.
 *
 * If KaTeX is unavailable, or a span fails to parse, the marker is restored to
 * its literal dollar-delimited form: a visible fallback beats leaking opaque
 * base64 into the reasoning body.
 */
const renderThinkingMathHtml = async (html: string, displayMath: string[]): Promise<string> => {
    if (!hasThinkingMathMarkers(html, displayMath)) return html;
    const katexModule = await loadKatexModule();
    // Not a React component, so useTheme() is unavailable here; read the theme
    // straight off the DOM.  ThemeContext toggles `dark` on document.body, and
    // the headless chat renderer applies the same class, so this is a reliable
    // theme signal for the KaTeX errorColor on both paths (D-052/D-017).
    const isDarkMode = typeof document !== 'undefined'
        && document.body.classList.contains('dark');
    return restoreThinkingMath(html, displayMath, (latex, displayMode) => {
        const literal = () => {
            const delim = displayMode ? '$$' : '$';
            return `${delim}${escapeHtmlText(latex)}${delim}`;
        };
        if (!katexModule) return literal();
        try {
            return katexModule.renderToString(sanitizeMathForKatex(latex), {
                displayMode,
                ...katexRenderOptions(isDarkMode),
            });
        } catch (error) {
            console.debug('KaTeX rendering error in thinking block (handled):', error);
            return literal();
        }
    });
};

// Math rendering component
const MathRenderer: React.FC<{ math: string; displayMode: boolean }> = ({ math, displayMode }) => {
    const [katex, setKatex] = useState<any>(null);
    const [isLoading, setIsLoading] = useState(true);
    const mathRef = useRef<HTMLDivElement | HTMLSpanElement>(null);
    // The KaTeX errorColor must resolve from the active theme: #cc0000 is
    // illegible on the dark chat surface (2.8:1), so a failed math token would
    // vanish in dark mode.  katexRenderOptions(isDarkMode) picks the readable
    // per-theme red (D-052/D-017).
    const { isDarkMode } = useTheme();

    useEffect(() => {
        const loadKatex = async () => {
            try {
                const katexModule = await import('katex');
                // mhchem extends KaTeX with \ce{} / \pu{} for chemical
                // equations and units.  It mutates the KaTeX singleton by
                // registering macros, so it must be imported AFTER katex and
                // its return value is intentionally unused.  Failure to load
                // is non-fatal: math still renders, only \ce{} degrades.
                try {
                    await import('katex/contrib/mhchem');
                } catch (e) {
                    console.warn('mhchem extension unavailable; \\ce{} will not render', e);
                }
                setKatex(katexModule);
            } catch (error) {
                console.warn('Failed to load KaTeX:', error);
            } finally {
                setIsLoading(false);
            }
        };
        loadKatex();
    }, []);

    // Register with the shared copy handler instead of per-instance listener
    useEffect(() => {
        _installMathCopyListener();
        const el = mathRef.current;
        if (!el) return;
        _mathCopyRegistry.set(el, { math, displayMode });
        return () => { _mathCopyRegistry.delete(el); };
    }, [math, displayMode]);

    if (isLoading || !katex) {
        // Fallback while KaTeX is loading or if it fails
        return displayMode ?
            <div className="math-fallback" style={{ fontFamily: 'monospace', padding: '4px' }}>{math}</div> :
            <span className="math-fallback" style={{ fontFamily: 'monospace' }}>{math}</span>;
    }

    try {
        const sanitized = sanitizeMathForKatex(math);

        const html = katex.renderToString(sanitized, {
            displayMode,
            ...katexRenderOptions(isDarkMode),
        });

        // Create accessible label for screen readers
        const ariaLabel = `Math equation: ${math}`;

        const Element = displayMode ? 'div' : 'span';
        return displayMode ?
            <Element
                ref={mathRef as React.RefObject<HTMLDivElement>}
                className={displayMode ? "math-display" : "math-inline"}
                role="img"
                aria-label={ariaLabel}
                data-math-original={math}
                title="Select and copy to get LaTeX source"
                dangerouslySetInnerHTML={{ __html: html }}
            /> :
            <Element
                ref={mathRef as React.RefObject<HTMLDivElement>}
                className="math-inline"
                role="img"
                aria-label={ariaLabel}
                data-math-original={math}
                title="Select and copy to get LaTeX source"
                dangerouslySetInnerHTML={{ __html: html }}
            />;
    } catch (error) {
        // Silently handle math errors and render as plain text instead of showing error
        console.debug('KaTeX rendering error (handled):', error);
        return displayMode ?
            <div className="math-fallback" style={{ fontFamily: 'monospace', padding: '4px' }}>{math}</div> :
            <span className="math-fallback" style={{ fontFamily: 'monospace' }}>{math}</span>;
    }
};

/**
 * No-chrome inline music notation, mirroring MathRenderer's pattern for
 * KaTeX: lazy-loads VexFlow, renders a bare small SVG staff with no
 * border/card/download button, and falls back to the raw DSL text as
 * monospace while loading or on error.  Triggered by a codespan whose text
 * starts with `music:` (see the 'codespan' case in renderTokens).
 *
 * dsl is VexFlow EasyScore note syntax, e.g. "C4/q, D4/q ^\"Cmaj7\"".
 */
// Exported for testing: the markdown path to this component runs through
// ``marked``, which is ESM-only and must be stubbed in jest, so a test that
// went through the full pipeline could not reach it.  Driving the component
// directly is what makes its ref-mount lifecycle testable at all.
export const MusicInlineRenderer: React.FC<{ dsl: string; isDarkMode: boolean }> = ({ dsl, isDarkMode }) => {
    const containerRef = useRef<HTMLSpanElement>(null);
    const [isReady, setIsReady] = useState(false);
    const [hasError, setHasError] = useState(false);

    useEffect(() => {
        let cancelled = false;
        const renderInline = async () => {
            try {
                // Only VexFlow is needed here.  A parallel `import('d3')` used
                // to be awaited alongside it, but its module object was never
                // read -- it pulled the whole of d3 into the inline-staff load
                // path, and under jest d3's ESM-only build throws
                // "Unexpected token 'export'", failing every draw.
                const vexMod = await import('vexflow');
                const { Factory, Renderer, Voice } = vexMod as any;
                if (cancelled || !containerRef.current) return;
                containerRef.current.innerHTML = '';
                // ~32px per note plus room for the treble clef.  The height is
                // only the drawing surface: the SVG's viewBox is fitted to the
                // drawn notation after draw() (see below).  A fixed 60px box
                // cropped the staff, because System places it at y=10 with 40px
                // of headroom, putting the five lines at y=50..90.
                const width = Math.max(160, 80 + dsl.split(',').length * 32);
                const DRAW_HEIGHT = 200;
                const factory = new (Factory as any)({
                    // 1 is CANVAS and throws on a <span> container; SVG is 2.
                    renderer: {
                        elementId: containerRef.current, width, height: DRAW_HEIGHT,
                        backend: Renderer.Backends.SVG,
                    },
                });
                const score = factory.EasyScore();
                const system = factory.System({ width: width - 10 });
                // Reject an out-of-range/unknown duration BEFORE handing the DSL
                // to EasyScore.  An unrecognised code (e.g. "C4/999") does not
                // error there -- it builds a 0/NaN-tick note and VexFlow's
                // Formatter then spins forever, hanging the page with a blank
                // staff.  Fail fast into the error fallback instead.  Each token
                // is "PITCH/DURATION[/...]"; the duration is the 2nd segment,
                // minus any trailing dots.
                for (const token of dsl.split(',')) {
                    const seg = token.trim().split('/')[1];
                    if (seg == null) continue;
                    const base = seg.replace(/\.*$/, '').toLowerCase();
                    if (base && !VALID_DURATION_BASES.has(base)) {
                        throw new Error(
                            `unknown duration "${seg}" in inline music (use w h q 8 16 32 64 128, optionally dotted)`,
                        );
                    }
                    // Reject an out-of-range or malformed PITCH before EasyScore,
                    // for the SAME reason as the duration guard above: a runaway
                    // octave such as "C99" builds a StaveNote whose ledger-line
                    // draw loop iterates one stave-line at a time from the staff
                    // out to the notehead (hundreds of thousands of times for a
                    // 99th-octave pitch), FREEZING the browser main thread for
                    // ~30s on a blank staff -- and a mistyped accidental ("ef4",
                    // 'f' where a digit is expected) builds a NaN-position note
                    // that spins VexFlow's Formatter the same way.  The fenced
                    // block neutralises both via clampKeyOctave / sanitizePitch,
                    // but this inline path hands the DSL straight to EasyScore
                    // and so bypasses them; guard here and fail fast into the
                    // text fallback (exactly as the duration guard does).  The
                    // pitch is the FIRST "/"-segment; a chord token "(c4 e4)"
                    // carries several, so strip the parens and check each.
                    const pitchSeg = token.trim().split('/')[0];
                    for (const p of pitchSeg.replace(/[()]/g, ' ').trim().split(/\s+/)) {
                        if (!p) continue;
                        // EasyScore pitch grammar: letter + optional accidental
                        // (n, #, ##, b, bb) + signed octave, no slash.  Anything
                        // else is unrenderable and would hang, not error.
                        const pm = /^[a-gA-G](?:n|#{1,2}|b{1,2})?(-?\d+)$/.exec(p);
                        if (!pm) {
                            throw new Error(
                                `unrenderable pitch "${p}" in inline music `
                                + '(spell accidentals as # ## b bb n -- e.g. "eb4")',
                            );
                        }
                        const oct = Number(pm[1]);
                        if (!Number.isFinite(oct) || oct < MIN_OCTAVE || oct > MAX_OCTAVE) {
                            throw new Error(
                                `octave ${oct} in "${p}" is outside `
                                + `[${MIN_OCTAVE}, ${MAX_OCTAVE}] (inline music) `
                                + '-- would hang the render on ledger lines',
                            );
                        }
                    }
                }
                // Reject EasyScore annotation/modifier syntax (^"text" / _"text")
                // BEFORE parsing.  The inline form supports notes only; when the
                // DSL carries a `^` or `_`, EasyScore's parser stops at that
                // character and SILENTLY drops every note after it, so the staff
                // renders SHORT with no error -- a misleading partial result that
                // reads as "the notes I wrote after the annotation don't exist".
                // Fail fast into the text fallback instead (exactly as the
                // duration guard above does), so the author sees their DSL
                // verbatim and is pointed at the fenced block, which has a real
                // `annotations` field.  `^`/`_` are never valid inside a
                // `key/duration` token (accidentals are #/b/n), so this cannot
                // reject a legal inline phrase.
                if (/[\^_]/.test(dsl)) {
                    throw new Error(
                        'inline music supports notes only; annotation syntax '
                        + '(^"text" / _"text") is not supported -- use a fenced '
                        + '```music``` block with an "annotations" field instead',
                    );
                }
                const notes = score.notes(dsl, { clef: 'treble' });
                if (notes.length === 0) {
                    throw new Error(`EasyScore parsed no notes from "${dsl}"`);
                }
                // SOFT + an explicit voice so a phrase that does not fill a
                // 4/4 bar still renders; an inline snippet is a fragment by
                // nature and almost never sums to a whole measure.
                const voice = new Voice({ numBeats: 4, beatValue: 4 })
                    .setMode(Voice.Mode.SOFT)
                    .addTickables(notes);
                const stave = system.addStave({ voices: [voice] });
                // score.notes({clef}) only positions pitches; without a drawn
                // clef the staff cannot be read.  Added before draw() so the
                // formatter starts the notes after it.
                stave.addClef('treble');
                factory.draw();
                // Fit the visible area to what was drawn: the staff (with clef
                // headroom), every notehead plus a line-space for ledger lines,
                // and every stem tip.  Octaves -1..9 are allowed, so a note can
                // land at negative y; the viewBox follows it there.
                const sp = stave.getSpacingBetweenLines();
                let top = stave.getYForLine(0) - 2 * sp;
                let bottom = stave.getYForLine(4) + 2 * sp;
                for (const n of notes) {
                    for (const y of n.getYs()) {
                        top = Math.min(top, y - sp);
                        bottom = Math.max(bottom, y + sp);
                    }
                    try {
                        const e = n.getStemExtents();
                        top = Math.min(top, e.topY, e.baseY);
                        bottom = Math.max(bottom, e.topY, e.baseY);
                    } catch { /* stemless (whole note): noteheads already counted */ }
                }
                top = Math.floor(top - 4);
                bottom = Math.ceil(bottom + 4);
                const ctx = factory.getContext();
                ctx.resize(width, bottom - top);          // resets viewBox to 0,0
                ctx.setViewBox(0, top, width, bottom - top);
                // VexFlow writes fill/stroke="black" on the root <svg> and has
                // no theme hook, so an untreated inline staff is black ink on a
                // dark background (1.27:1).  Must follow draw(): the elements
                // being recoloured do not exist until then.
                if (isDarkMode) {
                    applyMusicDarkTheme(containerRef.current?.querySelector('svg') ?? null);
                } else {
                    // Light mode: VexFlow draws the stave/barline rules at
                    // #999999 (2.85:1 on white -- below the 3:1 graphical floor,
                    // D-173), so the thin lines drop under the anti-alias
                    // threshold as the inline snippet scales down.  Mirror the
                    // fenced-block path (renderMusicSpec) and darken just those
                    // rules to #6b6b6b (5.33:1 on white; still 3.09:1 on the
                    // dark surface, so the value is safe on either background).
                    applyMusicLightTheme(containerRef.current?.querySelector('svg') ?? null);
                }
                if (!cancelled) setIsReady(true);
            } catch (error) {
                console.debug('MusicInlineRenderer: VexFlow render failed (handled):', error);
                if (!cancelled) setHasError(true);
            }
        };
        renderInline();
        return () => { cancelled = true; };
        // isDarkMode is a dependency, not just dsl: the effect READS it to
        // decide whether to run applyMusicDarkTheme, but the VexFlow staff is
        // drawn imperatively into a ref'd node that React never re-reconciles.
        // With only [dsl], a theme toggle re-renders the component yet never
        // re-runs the effect, so the already-drawn SVG keeps its old ink --
        // switching to dark left the black-on-#1f1f1f staff at 1.27:1
        // (invisible), and switching back left dark ink on white.  Listing
        // isDarkMode re-runs the draw (which clears and repaints the node) so
        // the notation is re-themed on every toggle.
    }, [dsl, isDarkMode]);

    // The container is mounted UNCONDITIONALLY and merely hidden until the
    // draw succeeds, rather than being swapped in once loading finishes.
    // Returning the fallback instead of the container while loading means the
    // ref'd element does not exist when the effect runs, so
    // containerRef.current is null, the effect returns early, and nothing is
    // ever drawn -- then the (now empty) container replaces the fallback,
    // rendering neither notation nor text.  MathRenderer can get away with the
    // swap because KaTeX returns a markup string it hands to
    // dangerouslySetInnerHTML during render; VexFlow needs a live DOM node to
    // draw into, so the node must precede the draw.
    //
    // The container also deliberately has no JSX children: React must not
    // reconcile a subtree that VexFlow owns imperatively.
    const showFallback = !isReady || hasError;
    return (
        <>
            <span
                ref={containerRef}
                className="music-inline"
                role="img"
                aria-label={`Music notation: ${dsl}`}
                title={dsl}
                style={{
                    display: showFallback ? 'none' : 'inline-block',
                    verticalAlign: 'middle',
                }}
            />
            {showFallback && (
                <span className="music-inline-fallback" style={{ fontFamily: 'monospace' }}>
                    {dsl}
                </span>
            )}
        </>
    );
};

/**
 * Detects and normalizes indented diff blocks that Gemini sometimes produces
 * @param content The markdown content to process
 * @returns Normalized content with indented diffs fixed
 */
const normalizeIndentedDiffs = (content: string): string => {
    const lines = content.split('\n');
    const result: string[] = [];
    let i = 0;

    while (i < lines.length) {
        const line = lines[i];

        // Look for indented diff headers (common patterns from Gemini)
        const indentedDiffMatch = line.match(/^(\s{4,})```diff$/);
        if (indentedDiffMatch) {
            const indentLevel = indentedDiffMatch[1].length;
            console.log(`Found indented diff block with ${indentLevel} spaces of indentation`);

            // Add the diff header without indentation
            result.push('```diff');
            i++;

            // Process the diff content, removing the same amount of indentation
            while (i < lines.length) {
                const diffLine = lines[i];

                // Check for end of diff block
                if (diffLine.match(/^\s*```\s*$/)) {
                    result.push('```');
                    i++;
                    break;
                }

                // Remove the indentation from diff content lines
                if (diffLine.startsWith(' '.repeat(indentLevel))) {
                    // Remove exactly the same amount of indentation as the opening ```diff
                    const normalizedLine = diffLine.substring(indentLevel);
                    result.push(normalizedLine);
                } else if (diffLine.trim() === '') {
                    // Preserve empty lines
                    result.push('');
                } else {
                    // Line has less indentation than expected - might be end of block or malformed
                    result.push(diffLine);
                }
                i++;
            }
        } else {
            result.push(line);
            i++;
        }
    }

    return result.join('\n');
};

// Shared throttle-button observer (module singleton).
// Previously each MarkdownRenderer mounted its own MutationObserver +
// 4 document-level listeners.  This singleton installs ONE observer on
// document.body and ONE set of event listeners; the latest scanFn is
// called on mutations/events so the active component always handles it.

let _throttleObserverInstalled = false;
let _throttleObserver: MutationObserver | null = null;
let _throttleScanFn: (() => void) | null = null;

function _installThrottleObserver(scanFn: () => void) {
    _throttleScanFn = scanFn;
    if (_throttleObserverInstalled) return;
    _throttleObserverInstalled = true;

    let _timer: ReturnType<typeof setTimeout> | null = null;
    const debouncedScan = (records?: MutationRecord[]) => {
        // Only scan when a throttle/auth-error button was actually added to the DOM.
        // Scanning on every mutation causes a feedback loop: scan → setState → render
        // → DOM mutation → scan again, spinning the CPU indefinitely.
        if (records && records.length > 0) {
            const relevant = records.some(r =>
                Array.from(r.addedNodes).some(n => {
                    if (n.nodeType !== Node.ELEMENT_NODE) return false;
                    const el = n as Element;
                    return el.matches('.throttle-retry-button, .auth-error-retry-button, .context-error-retry-button') ||
                        el.querySelector('.throttle-retry-button, .auth-error-retry-button, .context-error-retry-button') !== null;
                })
            );
            if (!relevant) return;
        }
        if (_timer) return;
        _timer = setTimeout(() => { _timer = null; _throttleScanFn?.(); }, 300);
    };

    const handleThrottleEvent = () => {
        setTimeout(() => _throttleScanFn?.(), 50);
        setTimeout(() => _throttleScanFn?.(), 200);
    };
    document.addEventListener('throttlingError', handleThrottleEvent as EventListener);
    document.addEventListener('throttleButtonRendered', handleThrottleEvent as EventListener);

    _throttleObserver = new MutationObserver(debouncedScan);
    _throttleObserver.observe(document.body, { childList: true, subtree: true });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            _throttleObserver?.disconnect();
        } else {
            _throttleObserver?.observe(document.body, { childList: true, subtree: true });
            setTimeout(() => _throttleScanFn?.(), 100);
        }
    });
}

/**
 * While a message streams, hide a tool call that is still arriving: cut
 * from its opening sentinel to the end of the text and show a placeholder.
 *
 * Only a sentinel in prose counts.  One inside a fenced block (a tool
 * result, a code block still being written) or an inline code span is
 * quoted text, and cutting there removed every later tool block and the
 * answer from the streaming view.  The cut starts at the last prose
 * sentinel, and only when no closing sentinel follows it.
 */
const TOOL_SENTINEL_OPEN = '<TOOL_SENTINEL>';
const TOOL_SENTINEL_CLOSE = '</TOOL_SENTINEL>';
/** Offsets of every opening sentinel written in prose: outside fenced
 *  blocks and inline code spans. */
function proseSentinelOffsets(markdown: string): number[] {
    const found: number[] = [];
    if (!markdown.includes(TOOL_SENTINEL_OPEN)) return found;
    const lines = markdown.split('\n');
    const classes = classifyFenceLines(markdown);
    let offset = 0;
    let i = 0;
    while (i < lines.length) {
        if (classes[i]?.kind !== 'text') {
            offset += lines[i].length + 1;
            i += 1;
            continue;
        }
        // A run of prose lines: code spans may cross line breaks within it.
        const start = offset;
        const run: string[] = [];
        while (i < lines.length && classes[i]?.kind === 'text') {
            run.push(lines[i]);
            offset += lines[i].length + 1;
            i += 1;
        }
        const prose = run.join('\n');
        const spans = findCodeSpans(prose);
        let at = prose.indexOf(TOOL_SENTINEL_OPEN);
        while (at !== -1) {
            if (!spans.some(([s, e]) => at >= s && at < e)) found.push(start + at);
            at = prose.indexOf(TOOL_SENTINEL_OPEN, at + 1);
        }
    }
    return found;
}

function hideArrivingToolCall(markdown: string): string {
    const offsets = proseSentinelOffsets(markdown);
    const cut = offsets.length > 0 ? offsets[offsets.length - 1] : -1;
    if (cut === -1 || markdown.indexOf(TOOL_SENTINEL_CLOSE, cut) !== -1) return markdown;
    return markdown.slice(0, cut) + '\n\n🔧 Preparing tool execution...\n';
}

/**
 * The first complete tool call written in prose, or null.  A call quoted in
 * a fenced block or a code span (a tool result printing a prompt file or a
 * fixture) is text, not a call.
 */
function firstProseToolCall(
    markdown: string,
): { at: number; call: NonNullable<ReturnType<typeof parseToolCall>> } | null {
    for (const at of proseSentinelOffsets(markdown)) {
        const close = markdown.indexOf(TOOL_SENTINEL_CLOSE, at);
        if (close === -1) break;
        const call = parseToolCall(markdown.slice(at, close + TOOL_SENTINEL_CLOSE.length));
        if (call) return { at, call };
    }
    return null;
}

export const MarkdownRenderer: React.FC<MarkdownRendererProps> = memo(({ markdown: rawMarkdown, enableCodeApply, isStreaming: externalStreaming = false, forceRender = false, isSubRender = false, breaks = false, onOpenShellConfig, role, superseded = false }) => {
    const markdown = useClaimCitations(rawMarkdown, !externalStreaming && !isSubRender && role !== 'human');
    const { isDarkMode } = useTheme();
    const containerRef = useRef<HTMLDivElement>(null);

    // All refs declared at the top to ensure they're in scope for useMemo
    const previousTokensRef = useRef<(Tokens.Generic | TokenWithText)[]>([]);
    const parseTimeoutRef = useRef<NodeJS.Timeout>();
    const markdownRef = useRef<string>(markdown);

    // State for the tokens that are currently displayed with stable reference
    const [displayTokens, setDisplayTokens] = useState<(Tokens.Generic | TokenWithText)[]>([]);

    // Memoize the parsing of markdown into tokens.
    // This is critical for stability - we need to ensure tokens don't change unnecessarily
    const lexedTokens = useMemo(() => {
        if (!markdown?.trim()) {
            clearTimeout(parseTimeoutRef.current);
            return previousTokensRef.current.length > 0 ? previousTokensRef.current : [];
        }

        // Large human messages (>100KB) render as plain text.
        // Pasted documents cause multi-second main thread blocks from O(N²) preprocessing.
        if (role === 'human' && markdown.length > 100000) {
            return [{ type: 'code', lang: 'text', text: markdown }] as TokenWithText[];
        }

        try {
            // No thinking-ref reset needed: blocks live in session state
            // keyed by turn id.  The old shrink heuristic never fired
            // mid-turn (streaming content only grows), which is what latched
            // the single-block bug in place.
            markdownRef.current = markdown;
            // During streaming, if we already have a diff being rendered, keep it stable
            let processedMarkdown = markdown;
            // Pre-process indented diff blocks before any other processing
            processedMarkdown = normalizeIndentedDiffs(processedMarkdown);

            // Pre-process HTML comment tool blocks to prevent marked.js from fragmenting them
            // This handles cases where marked doesn't recognize them as 'html' tokens
            try {
                // Strip out TOOL_MARKER comments before rendering
                // These are internal anchors used by chatApi.ts for replacement logic
                // and should never be visible to users
                //
                // Only strip/convert tool blocks that are NOT inside
                // a code fence.  If a diff or code block quotes tool markers,
                // converting them to backtick fences would break the outer fence.
                const isInsideCodeFence = (src: string, pos: number): boolean => {
                    let open = false;
                    let fenceLen = 0;
                    const lines = src.substring(0, pos).split('\n');
                    for (const line of lines) {
                        const fm = line.match(/^(`{3,})/);
                        if (fm) {
                            if (!open) { open = true; fenceLen = fm[1].length; }
                            else if (fm[1].length >= fenceLen && line.trim() === fm[1]) { open = false; }
                        }
                    }
                    return open;
                };

                processedMarkdown = processedMarkdown.replace(/<!-- TOOL_MARKER:[^>]+ -->\n?/g, '');

                // Format: <!-- TOOL_BLOCK_START:toolName|displayHeader|toolId -->
                // The displayHeader may contain | characters. The tool_id is the final
                // |-delimited segment before " -->"; it is provider-specific (toolu_… for
                // Bedrock/Anthropic, call_… for OpenAI/z.ai) and never contains |, > or whitespace.
                // Matching [^|>\s]+ for the id forces all header pipes into the displayHeader capture.
                const toolBlockRegex = /<!-- TOOL_BLOCK_START:(mcp_\w+)\|(.+?)\|[^|>\s]+ -->\s*([\s\S]*?)\s*<!-- TOOL_BLOCK_END:\1\|[^|>\s]+ -->/g;
                const toolBlocks: Array<{ match: string, toolName: string, displayHeader: string, content: string }> = [];
                const convertedBlocks = new Set<string>(); // Track which blocks were converted

                let match;
                while ((match = toolBlockRegex.exec(processedMarkdown)) !== null) {
                    toolBlocks.push({
                        match: match[0],
                        toolName: match[1],
                        displayHeader: match[2],
                        content: match[3]
                    });
                }

                // Replace tool blocks with markdown code blocks using a special lang tag
                toolBlocks.forEach(({ match, toolName, displayHeader, content }) => {
                    // Skip tool blocks that appear inside a code fence (e.g. inside a diff).
                    // Converting them would inject backtick fences that break the outer block.
                    const matchPos = processedMarkdown.indexOf(match);
                    if (matchPos >= 0 && isInsideCodeFence(processedMarkdown, matchPos)) {
                        return; // Leave as HTML comment — harmless inside a code block
                    }

                    // Shell commands should be left as HTML
                    // because they already have the proper ````shell fence structure inside
                    // Converting them creates double-wrapping and escaped backticks
                    if (toolName === 'mcp_run_shell_command') {
                        // Don't convert - leave the HTML comment as-is for the 'html' token handler
                        // Just return early to skip this tool block
                        // DON'T add to convertedBlocks - we're leaving it as HTML
                        return;
                    }

                    // Check if content is wrapped in code fences and extract
                    const codeFenceMatch = content.trim().match(/^```(\w+)?\n([\s\S]*?)\n```$/);
                    if (codeFenceMatch) {
                        const [, lang, innerContent] = codeFenceMatch;
                        // Pass the language as metadata in the tool fence
                        const langSuffix = lang ? `|lang:${lang}` : '';
                        processedMarkdown = processedMarkdown.replace(
                            match,
                            `\toolName}|${displayHeader}${langSuffix}\n${innerContent.trim()}\n\`\`\``
                        );
                        convertedBlocks.add(match);
                    } else {
                        processedMarkdown = processedMarkdown.replace(
                            match,
                            `\`\`\`tool:${toolName}|${displayHeader}\n${content}\n\`\`\``
                        );
                        convertedBlocks.add(match);
                    }
                });

                // AFTER tool block processing, strip only TOOL_BLOCK markers that we actually converted
                // Leave shell command blocks as HTML comments so the 'html' token handler can process them
                // We can't strip shell blocks here because we skipped conversion above

                // Instead of blanket removal, only remove markers for blocks we converted
                // Shell blocks were skipped and should remain as HTML for the 'html' case handler
                // Don't strip anything - let the 'html' token handler process shell blocks
                // and the 'tool' token handler process converted blocks
            } catch (toolBlockError) {
                console.debug('Tool block preprocessing error (handled):', toolBlockError);
            }

            // Fix: Upgrade fenced code blocks whose content contains lines that
            // would prematurely close the fence under the commonmark spec.
            // This commonly happens in `diff` blocks where context lines are
            // prefixed with a single space: " ```" matches the closing fence
            // pattern (up to 3 spaces indent + 3+ backticks + nothing else).
            // We scan for such collisions and increase the outer fence length.
            // Upgrade outer fences that contain colliding nested fences (e.g. a
            // ```diff patching a file with its own ```sql/```json) so the block
            // parses as one unit. See upgradeNestedFences in fenceScanner.ts.
            processedMarkdown = upgradeNestedFences(processedMarkdown);
            // Fix 0: Code fence immediately after bold/emphasis markers (e.g., "**text**\n```language")
            processedMarkdown = applyOutsideFences(processedMarkdown, (s) =>
                s.replace(/(\*\*[^*]+\*\*|\*[^*]+\*|__[^_]+__|_[^_]+_)\n(```[a-zA-Z0-9_-]*)/gm, '$1\n\n$2')
            );

            // Fix 0b: Code fence after any markdown formatting without blank line
            // Fix 3: Code fence glued directly to preceding text with NO newline at all
            // e.g., "curve:
            processedMarkdown = applyOutsideFences(processedMarkdown, (s) =>
                s.replace(/(\*\*)\n(```)/g, '$1\n\n$2')
            );

            // Fix 1: Code fence on same line as heading (e.g., "### Title ```language")
            processedMarkdown = applyOutsideFences(processedMarkdown, (s) =>
                s.replace(/(^#{1,6}\s+[^\n`]+?)\s+(`{3,}[a-zA-Z0-9_-]*)(?=\s|$)/gm, '$1\n\n$2')
            );

            // Fix 2: Code fence immediately after numbered list (e.g., "1. Item ```language")
            processedMarkdown = applyOutsideFences(processedMarkdown, (s) =>
                s.replace(/(\d+\.\s+[^\n`]+?)\s+(`{3,}[a-zA-Z0-9_-]*)(?=\s|$)/gm, '$1\n\n$2')
            );

            // Also fix after paragraphs or text that directly precedes code fences
            processedMarkdown = applyOutsideFences(processedMarkdown, (s) =>
                s.replace(/([^\n])\n(`{3,}[a-zA-Z0-9_-]*)(?=\s|$)/g, '$1\n\n$2')
            );

            // Fix: Code fence directly concatenated to text with no newline at
            // all, e.g. a prose line ending in ':' immediately followed by a
            // vega-lite opener.  Iterated rather than single-pass: a glued
            // opener inverts fence parity for the rest of the message, so one
            // pass only ever repaired the first occurrence in a message.
            processedMarkdown = repairGluedFenceOpeners(processedMarkdown);

    // Split JSON-spec blocks (plotly, vega-lite, …) whose fence was
    // never closed after the JSON value, so trailing prose — or an
    // entire second fenced block — got swallowed as block content.
    // Closes the fence at the first balanced JSON boundary and
    // re-emits the remainder as ordinary markdown. Streaming
    // (unterminated) blocks are left untouched.
    processedMarkdown = splitJsonSpecTrailingContent(processedMarkdown);

    // Repair runs of atomic diagram/mockup blocks in which one closing
    // fence is missing.  A single omission inverts every fence that
    // follows: the next block's opener is absorbed as content, its close
    // is consumed as the unterminated block's close, and the stray bare
    // fence after it becomes an opener -- so a whole sequence of diagrams
    // is destroyed by one absent line (the packet block reports "Invalid
    // JSON" because it is handed the tail of an html-mockup).
    //
    // Must run BEFORE stripBareProseFences: that pass removes the orphan
    // bare fences one at a time without restoring the missing close, which
    // leaves the run still mis-paired (verified: it recovers 3 of 4
    // openers in the four-block case, not 4).
    processedMarkdown = repairAtomicFenceRuns(processedMarkdown);

    // Strip bare code fences that wrap markdown prose instead of code,
    // via the shared CommonMark-aware scanner (fenceScanner.ts).  The
    // former inline implementation detected lang-tagged openers with
    // a single-char negative class, which accepted the tail of a
    // wrapped inline-code span as a real opener; stripBareProseFences
    // uses matchFenceOpen, which rejects backtick-in-info-string openers.
    processedMarkdown = stripBareProseFences(processedMarkdown);

    // G-CHAT-RECOVERY / D-022 (chat-message-w4-12): pad a near-miss GFM table
    // delimiter row that is one or more columns short of its header so marked
    // recognises the table instead of dropping it to a paragraph (which the
    // CommonMark breaks:false lexing then collapses into one-line "pipe soup").
    // Applied outside code fences; only APPENDS `---` cells, so a valid table
    // and any non-table content pass through byte-for-byte unchanged.
    processedMarkdown = applyOutsideFences(processedMarkdown, (s) => repairNearMissTableSeparator(s));

    // Pre-process tool calls to handle both <n> and <name> formats
    // Only a call written in prose is a call.  The text before it, which may
    // quote calls, is set aside so the replacement below acts on the real
    // one, and is put back afterwards.
    const proseCall = firstProseToolCall(processedMarkdown);
    const beforeCall = proseCall ? processedMarkdown.slice(0, proseCall.at) : '';
    if (proseCall) processedMarkdown = processedMarkdown.slice(proseCall.at);
    const toolCallMatch = proseCall ? proseCall.call : null;
    if (toolCallMatch) {
        // Replace the tool call with a formatted display version
        const formattedToolCall = formatToolCallForDisplay(toolCallMatch);
        processedMarkdown = processedMarkdown.replace(
            /<TOOL_SENTINEL>[\s\S]*?<\/TOOL_SENTINEL>/,
            formattedToolCall
        );
    }
    processedMarkdown = beforeCall + processedMarkdown;
    if (externalStreaming) {
        // A tool call still arriving is hidden until it is complete.
        processedMarkdown = hideArrivingToolCall(processedMarkdown);
    }

    // Thinking is no longer extracted from the text stream: the executor
    // emits it as a discrete 'thinking' chunk and chatApi holds it in an
    // ephemeral sidecar, leaving only a positional marker in the content.
    //
    // The removed block carried a one-shot ``thinkingRenderedRef`` latch
    // that processed only the FIRST complete block per message.  With
    // display:"summarized" there is one block per tool-calling iteration,
    // so every later block fell through to a branch that merely stripped
    // tags: mid-stream its regex could not match an unclosed tag (raw
    // opener leaked into the bubble) and on close it deleted the block
    // without emitting a marker (content vanished silently).
    //
    // removeThinkingTags is still applied for BACKWARD COMPATIBILITY:
    // conversations recorded before this change hold literal
    // <thinking-data> tags inside message.content and would otherwise
    // render them raw.
    processedMarkdown = removeThinkingTags(processedMarkdown);

    // A bead record the model typed into its reply is not content.  Human
    // messages are exempt: a user may paste one in a bug report.
    if (role !== 'human') {
        processedMarkdown = stripBeadRecords(processedMarkdown);
    }

    // Escape backticks inside diff code blocks before markdown parsing
    // This prevents backticks in diff content from being interpreted as fence delimiters

    // IMPORTANT: Extract and protect math blocks BEFORE fence escaping
    // Store them temporarily and restore after fence processing
    // The store owns both directions; see createMathPlaceholderStore for why
    // restore cannot be a string replacement and why the token is per-store.
    const mathStore = createMathPlaceholderStore();


    //
    // Why iterative approach: The old regex /<span class="diff-rewind-marker" data-marker="DIFF_START_MARKER: 34" style="display:none;"></span>

    // contains backticks because non-greedy *? matches the FIRST ``` even if inside content.
    // Per CommonMark spec, a closing fence must be at line start with >= opening fence length.

    // Extract display math ($...$) before fence processing.
    // Base64-encode the content so that markdown escape processing
    // cannot corrupt LaTeX characters like \\ (row separators in
    // matrices/aligned environments) or & (column separators).
    // The encoded content is stored in a data attribute and decoded
    // in the 'html' token handler below.

    // Unwrap ```markdown fences — the content should be rendered as
    // markdown, not displayed as a literal code block.
    processedMarkdown = processedMarkdown.replace(
        /```markdown\s*\n([\s\S]*?)\n\s*```/g, '\n\n$1\n\n');
    // Normalise the LaTeX bracket/paren math dialects to the dollar dialects
    // the pipeline below understands (D-017 w3-07). KaTeX auto-render treats
    // \[ ... \] as display math and \( ... \) as inline math, but this
    // renderer only recognised $$...$$, $...$, and ```math/```latex fences —
    // so \(..\)/\[..\] leaked their LaTeX source verbatim. Convert them to
    // the $$/$ forms BEFORE the extraction passes, OUTSIDE fenced code blocks
    // and inline code spans (a literal "\[" written in code must survive), and
    // BEFORE the "[" ReDoS guards further down so no stray bracket remains for
    // them to escape. A backslash-escaped delimiter (\\[, \\() is left alone
    // so a "\\" line break followed by a bracket is not misread as an opener.
    processedMarkdown = applyOutsideFences(processedMarkdown, part =>
        applyOutsideCodeSpans(part, convertLatexDelimiterDialects));
    // D-017 (w3-05/w3-06): normalise less-travelled markdown dialects — footnotes,
    // definition lists, and blank-line-split raw <details> blocks — into raw HTML
    // the existing raw-HTML token path renders through DOMPurify. Done OUTSIDE
    // fenced code (so a literal [^1]/": " line/<details> in code survives) and
    // BEFORE the "[" ReDoS guards below (footnote syntax contains "[").
    // convertMarkdownDialects handles inline-code-span protection INTERNALLY:
    // <details>/definition-list transforms run outside code spans, while
    // footnotes run on the full segment so a footnote definition body ending in
    // an inline `code` span is not truncated (D-328 w3-05). It must therefore
    // NOT be wrapped in applyOutsideCodeSpans here.
    processedMarkdown = applyOutsideFences(processedMarkdown, part =>
        convertMarkdownDialects(part));
    // Split by code fences first so we don't replace $$ inside them.
    // Odd-indexed segments are code blocks; only process even segments.
    {
        // First, convert ```latex/```math fences that contain $$...$$ into
        // display math. Models often wrap KaTeX in these fences; we need
        // to extract and render them as math, not as code blocks.
        processedMarkdown = processedMarkdown.replace(
            /```(?:latex|math)\s*\n\s*\$\$([\s\S]*?)\$\$\s*\n\s*```/g,
            (_match, innerContent) => {
                const encoded = btoa(unescape(encodeURIComponent(innerContent.trim())));
                return `\n\n<div class="math-display-encoded" data-math="${encoded}"></div>\n\n`;
            }
        );

        // Also handle ```latex/```math fences without $$ delimiters —
        // models sometimes emit raw LaTeX without wrapping in $$.
        processedMarkdown = processedMarkdown.replace(
            /```(?:latex|math)\s*\n([\s\S]*?)\n\s*```/g,
            (_match, innerContent) => {
                const encoded = btoa(unescape(encodeURIComponent(innerContent.trim())));
                return `\n\n<div class="math-display-encoded" data-math="${encoded}"></div>\n\n`;
            }
        );

        // Replace standalone $$...$$ OUTSIDE fenced code blocks. Routed through
        // the CommonMark-aware fenceScanner (applyOutsideFences) rather than a
        // backtick-only split, so a TILDE (~~~) fenced block is protected
        // exactly as a backtick fence is. With the old split a ~~~ fence was
        // not recognised as code, so $$...$$ in its body was encoded into a
        // math-display-encoded div and the literal expression was dropped from
        // the rendered code block.
        processedMarkdown = applyOutsideFences(processedMarkdown, part =>
            // Inline code spans are NOT fences, so applyOutsideFences does not
            // protect them. A display-math delimiter written inside backticks
            // would otherwise have an encoded div substituted into the code
            // span, showing renderer internals instead of the literal text.
            applyOutsideCodeSpans(part, segment =>
                segment.replace(/\$\$([\s\S]*?)\$\$/g, (_match, innerContent) => {
                    const encoded = btoa(unescape(encodeURIComponent(innerContent.trim())));
                    return `\n\n<div class="math-display-encoded" data-math="${encoded}"></div>\n\n`;
                })));
    }

    // Extract inline math ($...$) before fence processing
    // Use negative lookbehind/lookahead to avoid matching $$ delimiters
    // Split by code fences so we don't extract $...$ from inside them.
    {
        // Route through the CommonMark-aware fenceScanner so a TILDE (~~~)
        // fence protects its body from the inline-$ protect pass, matching the
        // backtick-fence behavior. protect/restore round-trips losslessly, so
        // the practical effect is agreement with the tilde-aware marker pass
        // below about which spans are eligible.
        processedMarkdown = applyOutsideFences(processedMarkdown, part =>
            // Skip code spans for the same reason as the $$ pass above: a code
            // span's $...$ must not be lifted out here and restored into text
            // the later pass would treat as eligible.
            applyOutsideCodeSpans(part, segment => mathStore.protect(segment)));
    }

    // Now run fence escaping (won't affect math since it's been extracted)

    // Escape nested backtick fences inside backtick code blocks via the
    // shared CommonMark-aware scanner (fenceScanner.ts). The previous
    // private line-walker had no concept of tilde fences or the
    // backtick-in-info-string rule, so a `~~~`-wrapped diff whose body
    // contained a ``` run — or an inline-code-span tail beginning with
    // ``` — corrupted fence state and broke mid-diff rendering.
    processedMarkdown = escapeNestedBacktickFences(processedMarkdown);

    // Restore math blocks after fence escaping
    processedMarkdown = mathStore.restore(processedMarkdown);

    // Now math processing will work normally on the restored $$...$$ and $...$ delimiters

    // First check if this is a diff or code block that shouldn't have math processing
    const isDiff = processedMarkdown.includes('diff --git') ||
        (processedMarkdown.includes('```diff') && processedMarkdown.includes('+++')) ||
        (processedMarkdown.match(/^---\s+\S+/m) && processedMarkdown.match(/^\+\+\+\s+\S+/m)) ||
        // Skip processing for content containing tool sentinels or template variables
        // TODO: Get actual sentinel values from backend instead of hardcoding
        processedMarkdown.includes('<TOOL_SENTINEL>') ||
        processedMarkdown.includes('</TOOL_SENTINEL>');

    // Check for template variables separately, but exclude LaTeX commands
    const hasTemplateVars = !processedMarkdown.includes('\\') && /\{[A-Z_][A-Z_0-9]*\}/g.test(processedMarkdown);

    // Only process math expressions if this doesn't look like a diff
    if (!isDiff && !hasTemplateVars) {
        try {
            // Process math OUTSIDE fenced code blocks via the CommonMark-aware
            // fenceScanner (applyOutsideFences) rather than a backtick-only
            // split. This protects TILDE (~~~) fenced blocks exactly as backtick
            // fences are: with the old split, $$/$ inside a ~~~ block was
            // extracted into a marker div and the literal expression was dropped.
            processedMarkdown = applyOutsideFences(processedMarkdown, segment => {
                try {
                    // Handle display math $$...$$
                    let processed = segment.replace(
                        /\$\$([\s\S]+?)\$\$/g,
                        (match, captured) => {
                            return '\n<div class="math-display-block">MATH_DISPLAY:' + captured + '</div>\n';
                        }
                    );

                    // Handle inline math $...$ — classifier + KaTeX-adjacency
                    // match regex live in inlineMathClassifier.ts (unit-tested).
                    //
                    // Wrapped in the code-span guard: this pass runs before
                    // marked's lexer, so without it a `$x$` written in backticks
                    // became a marker and the code span rendered that marker
                    // verbatim instead of the user's literal text.
                    processed = applyOutsideCodeSpans(processed, processInlineMath);
                    return processed;
                } catch (mathError) {
                    console.debug('Math processing error (handled):', mathError);
                    // Return original segment if math processing fails
                    return segment;
                }
            });
        } catch (mathProcessingError) {
            console.debug('Math segment processing error (handled):', mathProcessingError);
            // Continue without math processing if there's an error
        }
    }

    // Pre-process MathML blocks to prevent fragmentation
    const mathMLRegex = /<math[^>]*>[\s\S]*?<\/math>/gi;
    const mathMLBlocks = processedMarkdown.match(mathMLRegex);

    if (mathMLBlocks) {
        mathMLBlocks.forEach((mathBlock, _index) => {
            // Add namespace if missing and wrap in a way that preserves it as a single token
            const mathWithNamespace = mathBlock.includes('xmlns=')
                ? mathBlock
                : mathBlock.replace('<math', '<math xmlns="http://www.w3.org/1998/Math/MathML"');

            // Replace with a placeholder that won't be fragmented
            processedMarkdown = processedMarkdown.replace(mathBlock, `<div class="mathml-block">${mathWithNamespace}</div>`);
        });
    }

    // Defensive fix: Reabsorb content that leaked outside a closing code fence.
    // LLMs sometimes miscount braces and close the fence too early, producing:
    //   ```           <-- fence close (premature)
    //   });           <-- leaked content (code, or even a stray word)
    //   ```diff       <-- next code block's opening fence
    //
    // If not caught, leaked content corrupts the fence-open/close tracker,
    // causing ALL subsequent code fences to be escaped as &#96; entities.
    //
    // Two passes:
    // 1. Mid-message: leaked content between a closing fence and the next opening fence
    // 2. End-of-string: leaked content after the last closing fence

    // Pass 1: Mid-message — short orphaned content between consecutive fences
    processedMarkdown = processedMarkdown.replace(
        // (?<!`) lookbehind prevents matching ``` inside longer fences
        // like ```` (4-backtick tool blocks). Without this, the regex
        // splits ```` fences and incorrectly reabsorbs legitimate text.
        /(?<!`)```([ \t]*\n)((?:[^\n]{0,80}\n){1,5})((?<!`)```[a-zA-Z])/g,
        (_match, _nl, leaked, nextFence) => {
            const trimmed = leaked.trim();
            if (!trimmed || trimmed.length > 120) return _match;
            // Legitimate prose between code blocks has blank-line separation.
            // Check _nl+leaked because the blank line's first \n can land in
            // group 1 (after ```), making the \n\n invisible to group 2 alone.
            if ((_nl + leaked).includes('\n\n')) return _match;
            // If the captured "leak" contains a fence marker, the regex matched
            // across a code-block boundary — not an actual leak. Leave it alone.
            if (leaked.includes('```')) return _match;
            console.debug('🔧 Fence fix (mid): reabsorbed leaked content:', trimmed);
            return trimmed + '\n```\n\n' + nextFence;
        }
    );

    // Pass 2: End-of-string — short orphaned content after last closing fence.
    // Lives in fenceScanner so its regex can be unit-tested for time as well
    // as output: the inline version's optional-newline repetition was
    // exponential on a long final line (39.5 s on a real 40 KB message —
    // the 23 s conversation-switch freeze), which the 1000-char tail window
    // did not bound. See reabsorbLeakedTailContent.
    processedMarkdown = reabsorbLeakedTailContent(processedMarkdown);

    // Fix code fences with invalid language tags.
    // LLMs sometimes produce fences like 
    // ```unmount. or ```after where
    // a stray word ends up as the "language" identifier.  marked.js
    // treats any text after ``` on the same line as a language tag,
    // which swallows all subsequent content into a bogus code block.
    //
    // Valid language tags are short alphanumeric identifiers, optionally
    // with hyphens/colons (e.g. "diff", "vega-lite", "tool:mcp_xyz").
    // Anything containing periods at the end, spaces, or unreasonable
    // length is not a real language — strip it so the content isn't lost.
    processedMarkdown = processedMarkdown.replace(
        /^(`{3,})([^\n`]+)$/gm,
        (_match, backticks, langTag) => {
            const trimmed = langTag.trim();
            if (!trimmed) return _match;
            // Tool fences (tool:mcp_xxx|Header|syntax) are our own format —
            // always valid regardless of spaces/emoji in the display header.
            if (trimmed.startsWith('tool:')) return _match;

            // A recognised base language followed by a variant modifier
            // ("html-mockup figure") is a real opener, not prose. The space
            // test below cannot tell the two apart, and rewriting the opener
            // as a BARE fence plus an orphaned info line loses the block's
            // language entirely: it renders as an anonymous plaintext code
            // block with "html-mockup figure" as body line 1, which is the
            // reported failure. Mirrors the reduction
            // app/text_delta_processor.py already performs for the streaming
            // tracker. This was the FIFTH site comparing the WHOLE info
            // string and the only one that rewrites the source text, so it
            // was the one missed when the other four moved to base-language
            // matching — and the only one whose symptom was a lost renderer.
            if (parseMockupFence(trimmed).isMockup) return _match;

            // Allow legitimate patterns: alphanumeric, hyphens, underscores,
            // colons (tool:), pipes (tool labels), dots (draw.io)
            const isValidLangTag = /^[a-zA-Z][a-zA-Z0-9._:|\-]*$/.test(trimmed)
                && trimmed.length <= 60
                && !/\.\s*$/.test(trimmed)   // rejects "unmount."
                && !/\s/.test(trimmed);        // rejects "Skip GC when..."
            if (isValidLangTag) return _match;
            // Invalid tag — push the text into the code block body
            // instead of letting marked treat it as a language
            console.debug('🔧 Fence lang fix: stripped invalid language tag:', trimmed);
            return backticks + '\n' + trimmed;
        }
    );


    // ReDoS guard for marked's inline link tokenizer.
    //
    // marked 16.4.2's inline.link regex backtracks catastrophically on a
    // dense run of unclosed "[x](" openers on a single line: ~500 reps take
    // 220ms, 1000 reps 1.6s, 2000 reps never returns (a single link.exec()
    // pegs the main thread forever). Content pasted into conversations
    // (stack traces, serialized arrays, truncated link fragments) can hit
    // this shape. Well-formed closed links "[a](url)" do NOT backtrack, so a
    // conservative per-line cap on "](" density defuses the pathological
    // input without altering legitimate markdown. Fenced code is skipped
    // because its content is never fed to the inline lexer.
    const MAX_LINK_OPENERS_PER_LINE = 40;
    if (processedMarkdown.includes('](')) {
        let inFence = false;
        processedMarkdown = processedMarkdown.split('\n').map((line) => {
            const fenceToggle = /^\s*(`{3,}|~{3,})/.test(line);
            if (fenceToggle) { inFence = !inFence; return line; }
            if (inFence) return line;
            // Count "](" adjacencies — the marker of chained link openers.
            const openers = (line.match(/\]\(/g) || []).length;
            if (openers <= MAX_LINK_OPENERS_PER_LINE) return line;
            console.warn(
                `🛡️ Link ReDoS guard: neutralized line with ${openers} "](" ` +
                `sequences (cap ${MAX_LINK_OPENERS_PER_LINE}) to prevent lexer hang`
            );
            // Escape every unescaped "[" on this line so marked treats them
            // as literal text instead of link-label starts.
            return line.replace(/(^|[^\\])\[/g, '$1\\[');
        }).join('\n');
    }

    // ReDoS guard #2: an unclosed '[' together with wide backtick runs.
    //
    // The guard above only recognizes the '](' shape. A different shape is
    // just as fatal and far more common: a paragraph holding a '[' that never
    // completes as '](' or '][', plus several runs of 3+ backticks. Measured
    // marked.lexer times with a dangling '[' present, by run width and count n:
    //   width 1: flat 0-6ms through n=24 (codespans tokenize cleanly)
    //   width 3: n=12 3ms, n=20 3656ms, n=24 129456ms
    //   width 6: n=8 44ms, n=12 33443ms
    // With no dangling '[' every width stays flat at any n, and width-1 spans
    // never contribute, so all three conditions are required. A pasted Python
    // list literal ("cases = [" plus fence strings) hits this at 1101 bytes
    // with 27 wide runs and does not return within 45s, pegging the main
    // thread. The '](' cap above cannot see it: there is no '](' at all.
    //
    // Scope is the paragraph, not the line: the cost is cumulative across the
    // lines marked joins into a single paragraph token.
    const MIN_WIDE_RUNS = 8;
    const CLOSED_LINK = /!?\[[^\[\]\n]*\](\([^\s)]*\)|\[[^\]\n]*\])/g;
    if (processedMarkdown.includes('[') && /`{3,}/.test(processedMarkdown)) {
        const srcLines = processedMarkdown.split('\n');
        const outLines = srcLines.slice();
        let inCodeFence = false;
        let para: number[] = [];
        const flushPara = () => {
            if (para.length === 0) return;
            const text = para.map((i) => srcLines[i]).join('\n');
            // Strip complete links; a '[' left over cannot close, which is the
            // state that makes the inline tokenizer backtrack exponentially.
            // Only runs AFTER that '[' are backtracked over, so counting the
            // whole paragraph over-reports and demotes safe content: three
            // paragraphs in one real conversation carry 19-29 wide runs yet lex
            // in 0-6ms because every dangling '[' sits after all of them. The
            // leftmost dangling '[' bounds the count, so no later bracket can
            // raise it -- verified identical to an every-bracket scan over 230
            // real paragraphs, at O(n) instead of O(n^2).
            const stripped = text.replace(CLOSED_LINK, (m) => ' '.repeat(m.length));
            const firstDangling = stripped.indexOf('[');
            const wide = firstDangling === -1
                ? null
                : stripped.slice(firstDangling).match(/`{3,}/g);
            if (wide && wide.length >= MIN_WIDE_RUNS) {
                console.warn(
                    `🛡️ Link ReDoS guard: neutralized paragraph with ${wide.length} ` +
                    `wide backtick runs and an unclosed '[' to prevent lexer hang`
                );
                for (const i of para) {
                    outLines[i] = srcLines[i].replace(/(^|[^\\])\[/g, '$1\\[');
                }
            }
            para = [];
        };
        srcLines.forEach((line, i) => {
            if (/^\s*(`{3,}|~{3,})/.test(line)) { flushPara(); inCodeFence = !inCodeFence; return; }
            if (inCodeFence) return;
            if (line.trim() === '') { flushPara(); return; }
            para.push(i);
        });
        flushPara();
        processedMarkdown = outLines.join('\n');
    }

    // Debug: capture what reaches the lexer when a vega/vega-lite block is present.
    // Remove after root cause is confirmed.
    if (processedMarkdown.includes('$schema') &&
        (processedMarkdown.includes('```vega') || processedMarkdown.includes('```vegalite'))) {
        const fenceEnd = processedMarkdown.lastIndexOf('```');
        console.log('[VEGA_DEBUG] chars before last fence (last 120):',
            JSON.stringify(processedMarkdown.slice(Math.max(0, fenceEnd - 120), fenceEnd + 3)));
    }

    // Lex AFTER both guards. Previously this call sat above them, so the
    // sanitized string was computed and thrown away -- the guards were dead
    // code and the hang they exist to prevent still occurred.
    // Spread marked.defaults FIRST: unlike marked.parse(), marked.lexer(src,
    // opts) REPLACES the instance defaults with `opts` instead of merging, so
    // a bare options object silently DROPS every marked.use() override --
    // including the double-tilde-only `del` tokenizer -- reviving single-tilde
    // strikethrough ("(~56%) ... (~79%)" struck through end to end).
    const lexedTokens = marked.lexer(processedMarkdown, { ...marked.defaults, ...markedOptions, breaks });
    return lexedTokens as (Tokens.Generic | TokenWithText)[] || [];
} catch (error) {
    // Don't create fallback code blocks for empty content
    if (!markdown || markdown.trim() === '') {
        return [];
    }
    console.error("Error lexing markdown:", error);
    // Fallback to rendering the raw markdown in a code block on error
    return [{ type: 'code', lang: 'text', text: markdown }] as TokenWithText[];
}
    }, [markdown, externalStreaming, breaks]);

// Cleanup timeout on unmount
useEffect(() => {
    return () => clearTimeout(parseTimeoutRef.current);
}, []);

// Update tokens state when the memoized tokens change
useEffect(() => {
    if (lexedTokens.length > 0) {
        previousTokensRef.current = lexedTokens;

        if (externalStreaming) {
            // Throttle display updates during streaming to ~5fps
            clearTimeout(parseTimeoutRef.current);
            parseTimeoutRef.current = setTimeout(() => {
                setDisplayTokens(prev =>
                    prev.length === lexedTokens.length && prev.every((t, i) => t === lexedTokens[i]) ? prev : lexedTokens
                );
            }, 200);
        } else {
            // Immediate update when not streaming (final render)
            setDisplayTokens(prev =>
                prev.length === lexedTokens.length && prev.every((t, i) => t === lexedTokens[i]) ? prev : lexedTokens
            );
        }
    }
}, [lexedTokens, externalStreaming]);

// Only memoize the rendered content when not streaming or when streaming completes
const renderedContent = useMemo(() => {
    return renderTokens(displayTokens, enableCodeApply, isDarkMode, isSubRender, externalStreaming, onOpenShellConfig, superseded);
// externalStreaming is a real input to renderTokens (it reaches the Apply
// button gate), so omitting it froze the tokens rendered mid-stream: the
// true→false transition at stream end produced no re-render.
// The reasoning map is deliberately not threaded through renderTokens at all:
// it gets a new identity on every thinking delta, and as a dep here that made
// this memo re-run renderTokens over the whole message hundreds of times per
// reasoning-heavy iteration. LiveThinkingBlock subscribes to the map itself.
}, [displayTokens, enableCodeApply, isDarkMode, forceRender, isSubRender, superseded, externalStreaming]);

// Attach event listeners to throttle retry buttons after render
const { currentConversationId, currentMessages,
    addStreamingConversation, throttlingRecoveryData,
    setThrottlingRecoveryData } = useActiveChat();
const { send } = useSendPayload();

// Track attached handlers to prevent duplicates
const attachedHandlersRef = useRef<Set<Element>>(new Set());
// Track if we've done initial scan
const hasScannedInitiallyRef = useRef(false);

// Separate function to attach handler with proper closure
const attachThrottleRetryHandler = useCallback((button: HTMLButtonElement) => {
    const conversationId = button.getAttribute('data-conversation-id');
    const throttleWait = button.getAttribute('data-throttle-wait');

    if (!conversationId) return;

    console.log(`✅ Attaching throttle retry handler to button for conversation: ${conversationId}`);

    // Mark as attached immediately to prevent duplicates
    button.dataset.handlerAttached = 'true';
    attachedHandlersRef.current.add(button);

    const handleClick = async () => {
        console.log('🔄 RETRY: User clicked retry button after throttling');

        // Disable button and show loading state
        button.disabled = true;
        const originalText = button.textContent;

        // Enforce the server-suggested wait before retrying.
        // Immediate retry after a rate-limit will usually be throttled again.
        const waitSeconds = parseInt(throttleWait || '0', 10);
        if (waitSeconds > 0) {
            for (let remaining = waitSeconds; remaining > 0; remaining--) {
                button.textContent = `⏳ Retry in ${remaining}s`;
                await new Promise(resolve => setTimeout(resolve, 1000));
            }
        }

        button.textContent = '⏳ Retrying...';

        try {
            // Get the throttling recovery data for this conversation
            const recoveryData = throttlingRecoveryData.get(conversationId);

            // Build message history including partial response if available
            const messagesForRetry = [...currentMessages.filter(msg => !msg.muted)];

            // If we have recovery data with partial content, include it
            if (recoveryData?.partialContent && recoveryData.partialContent.trim()) {
                messagesForRetry.push({
                    role: 'assistant',
                    content: recoveryData.partialContent,
                    _timestamp: Date.now()
                });
                console.log('🔄 RETRY: Including partial response from recovery data:',
                    recoveryData.partialContent.length, 'characters');
            }

            // If we have tool results, add them
            if (recoveryData?.toolResults && recoveryData.toolResults.length > 0) {
                console.log('📦 RETRY: Including', recoveryData.toolResults.length, 'tool results');
                recoveryData.toolResults.forEach((toolResult, index) => {
                    messagesForRetry.push({
                        role: 'assistant',
                        content: `Tool execution result ${index + 1}:\n\`\`\`tool:result\n${toolResult}\n\`\`\``,
                        _timestamp: Date.now(),
                        _isToolResult: true
                    });
                });
            }

            // Get the last user message as the question to continue with
            const lastUserMessage = messagesForRetry.filter(msg => msg.role === 'human').pop();

            if (!lastUserMessage) {
                message.error('No message to retry');
                button.disabled = false;
                button.textContent = originalText;
                return;
            }

            // Start the retry
            addStreamingConversation(conversationId);
            await send({
                messages: messagesForRetry,
                question: lastUserMessage.content,
                conversationId,
            });

            const next = new Map(throttlingRecoveryData);
            next.delete(conversationId);
            setThrottlingRecoveryData(next);

            message.success({
                content: 'Retrying request...',
                duration: 2
            });
        } catch (error) {
            console.error('Retry failed:', error);
            message.error('Failed to retry request');
            button.disabled = false;
            button.textContent = originalText;
        }
    };

    button.addEventListener('click', handleClick);
}, [currentMessages, throttlingRecoveryData,
    addStreamingConversation, setThrottlingRecoveryData, send]);

// Attach handler to auth-error retry buttons
const attachAuthRetryHandler = useCallback((button: HTMLButtonElement) => {
    const conversationId = button.getAttribute('data-conversation-id');
    if (!conversationId) return;

    console.log(`✅ Attaching auth retry handler to button for conversation: ${conversationId}`);
    button.dataset.handlerAttached = 'true';
    attachedHandlersRef.current.add(button);

    const handleClick = () => {
        console.log('🔄 Auth error retry button clicked for conversation:', conversationId);
        button.textContent = '🔄 Retrying...';
        button.disabled = true;
        button.style.opacity = '0.6';
        button.style.cursor = 'not-allowed';

        window.dispatchEvent(new CustomEvent('retryAuthError', {
            detail: { conversationId }
        }));
    };

    button.addEventListener('click', handleClick);
}, []);

// Attach handler to context-error retry buttons.  Same pattern as
// auth-retry: dispatch a window event that StreamedContent listens for,
// so the resend runs inside the component tree where `send` and conversation
// state are accessible.
const attachContextRetryHandler = useCallback((button: HTMLButtonElement) => {
    const conversationId = button.getAttribute('data-conversation-id');
    if (!conversationId) return;

    console.log(`✅ Attaching context retry handler to button for conversation: ${conversationId}`);
    button.dataset.handlerAttached = 'true';
    attachedHandlersRef.current.add(button);

    const handleClick = () => {
        console.log('🔄 Context error retry button clicked for conversation:', conversationId);
        button.textContent = '🔄 Retrying...';
        button.disabled = true;
        button.style.opacity = '0.6';
        button.style.cursor = 'not-allowed';

        window.dispatchEvent(new CustomEvent('retryContextError', {
            detail: { conversationId }
        }));
    };

    button.addEventListener('click', handleClick);
}, []);

// Helper to attach handlers to all buttons
const scanAndAttachHandlers = useCallback(() => {
    const allButtons = document.querySelectorAll('.throttle-retry-button');
    allButtons.forEach(button => {
        if (!(button as HTMLButtonElement).dataset.handlerAttached) {
            attachThrottleRetryHandler(button as HTMLButtonElement);
        }
    });

    // Also scan for auth-error retry buttons
    const authButtons = document.querySelectorAll('.auth-error-retry-button');
    authButtons.forEach(button => {
        if (!(button as HTMLButtonElement).dataset.handlerAttached) {
            attachAuthRetryHandler(button as HTMLButtonElement);
        }
    });

    // Also scan for context-error retry buttons
    const contextButtons = document.querySelectorAll('.context-error-retry-button');
    contextButtons.forEach(button => {
        if (!(button as HTMLButtonElement).dataset.handlerAttached) {
            attachContextRetryHandler(button as HTMLButtonElement);
        }
    });

    // Prune stale DOM references that are no longer in the document.
    // Elements removed from the DOM stay in the Set and prevent GC
    // of their closures and associated DOM trees.
    for (const el of attachedHandlersRef.current) {
        if (!document.body.contains(el)) {
            attachedHandlersRef.current.delete(el);
        }
    }

    // Mark that we've done at least one scan
    hasScannedInitiallyRef.current = true;
}, [attachThrottleRetryHandler, attachAuthRetryHandler, attachContextRetryHandler]);

// Setup MutationObserver to watch for dynamically added throttle buttons
useLayoutEffect(() => {
    // Shared singleton handles MutationObserver + throttle event listeners
    _installThrottleObserver(scanAndAttachHandlers);

    // Recovery data listener remains per-instance (writes to component state)
    const handleThrottlingRecoveryData = (event: CustomEvent) => {
        const { conversationId, toolResults, partialContent } = event.detail;
        if (conversationId && toolResults) {
            console.log('📦 RECOVERY_DATA: Storing tool results for conversation:', conversationId);
            const next = new Map(throttlingRecoveryData);
            next.set(conversationId, { toolResults, partialContent });
            setThrottlingRecoveryData(next);
        }
    };
    document.addEventListener('throttlingRecoveryData', handleThrottlingRecoveryData as unknown as EventListener);

    const initialScanTimer = setTimeout(scanAndAttachHandlers, 200);

    return () => {
        clearTimeout(initialScanTimer);
        document.removeEventListener('throttlingRecoveryData', handleThrottlingRecoveryData as unknown as EventListener);
        attachedHandlersRef.current.clear();
    };
}, [currentConversationId]);

const isMultiFileDiff = markdown?.includes('diff --git') && markdown.split('diff --git').length > 2;
return isMultiFileDiff && !isSubRender && displayTokens.length === 1 && displayTokens[0].type === 'code' && (displayTokens[0] as TokenWithText).lang === 'diff' ?
    renderMultiFileDiff(displayTokens[0] as TokenWithText, 0, enableCodeApply, isDarkMode, onOpenShellConfig, undefined, externalStreaming) :
    <div ref={containerRef}>{renderedContent}</div>;
}, (prevProps, nextProps) => prevProps.markdown === nextProps.markdown && prevProps.enableCodeApply === nextProps.enableCodeApply && prevProps.role === nextProps.role && prevProps.isStreaming === nextProps.isStreaming);
// Note: forceRender prop is intentionally not included in the memo comparison to ensure re-rendering during streaming

const cleanDiffContent = (content: string): string => {
    const lines = content.split('\n');
    const cleanedLines = lines.map(line => {
        // Preserve diff headers unchanged
        if (line.startsWith('diff --git') ||
            line.startsWith('index ') ||
            line.startsWith('--- ') ||
            line.startsWith('+++ ') ||
            line.startsWith('@@ ')) {
            return line;
        }

        // Reverse escapeNestedBacktickFences' escaping. That pass rewrites
        // the leading backtick run of every fence-shaped CONTENT line inside
        // a diff block to &#96; entities (fenceScanner.ts) so marked's lexer
        // doesn't prematurely close the outer diff fence. The diff rendering
        // path never decodes entities -- rawDiffText reaches us straight off
        // the token -- so without this the user sees literal "&#96;&#96;&#96;bash"
        // instead of the original backticks.
        //
        // Only &#96;/&#x60; are decoded here: this runs on diff bodies, where
        line = line.replace(/`/g, '`').replace(/`/gi, '`');

        // No inline-math un-expansion here: math processing is skipped
        // wholesale for diff content (the isDiff guard), and a digits-only
        // span is rejected by isInlineMathContent, so the `$1`-back-reference
        // case this once repaired cannot reach a diff line.

        // Handle offset diff format lines
        // Pattern: optional leading spaces + optional +/- + [number + optional modifier] + space + content
        // Examples: [001 ], [002+], [003*], [004,+], +[005 ], -[006 ]
        const offsetMatch = line.match(/^(\s*)([+-]?)?\[(\d+)([+*,\s]*)\]\s(.*)$/);
        if (offsetMatch) {
            const [_, leadingSpace, diffMarker, lineNum, modifier, content] = offsetMatch;

            // Determine the actual diff marker based on the modifier or explicit marker
            let actualMarker = '';
            if (diffMarker) {
                // Explicit +/- before the bracket
                actualMarker = diffMarker;
            } else if (modifier.includes('+')) {
                // [NNN+] format - addition
                actualMarker = '+';
            } else if (modifier.includes('*')) {
                // [NNN*] format - modification (treat as context)
                actualMarker = ' ';
            } else {
                // [NNN ] format - context line
                actualMarker = ' ';
            }

            return `${actualMarker}${content}`;
        }

        // Handle lines that might have been partially processed or malformed
        const simpleOffsetMatch = line.match(/^\s*\[(\d+)[+*\s]*\]\s*(.*)$/);
        if (simpleOffsetMatch) {
            const [_, lineNum, content] = simpleOffsetMatch;
            return ` ${content}`;
        }

        // Return line unchanged if no offset format detected
        return line;
    });
    return cleanedLines.join('\n');
};
export default MarkdownRenderer;

