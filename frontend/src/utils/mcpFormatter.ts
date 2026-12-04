/**
 * Utility for pretty-printing MCP tool outputs
 */

/**
 * Generic function to create tool display headers with parameters
 * Plugin interface allows internal formatter to override for Amazon-specific tools
 */
let enhanceToolHeaderPlugin: ((toolName: string, baseHeader: string, args: Record<string, any>) => string | null) | null = null;

export function registerToolHeaderEnhancer(enhancer: (toolName: string, baseHeader: string, args: Record<string, any>) => string | null) {
  enhanceToolHeaderPlugin = enhancer;
}

/**
* The shell tool (run_shell_command) always executes in a fresh subprocess
* rooted at the active project directory: the workspace-scoped shell server is
* spawned with ZIYA_USER_CODEBASE_DIR = currentProject.path, which the frontend
* mirrors on `window.__ZIYA_CURRENT_PROJECT_PATH__` (updated by ProjectContext
* on every project switch). That global is therefore the authoritative,
* always-current shell cwd, so display helpers consult it to recognise a
* redundant leading `cd <cwd>` and hide it. This is a DISPLAY concern only;
* the executed command is never modified.
*
* `knownShellCwd` is an optional override used mainly by tests; when unset the
* resolver falls back to the window global.
 */
let knownShellCwd: string | null = null;

export function setKnownShellCwd(cwd: string | null | undefined): void {
  knownShellCwd = cwd && typeof cwd === 'string' ? cwd.replace(/\/+$/, '') : null;
}

function resolveShellCwd(): string | null {
 if (knownShellCwd !== null) return knownShellCwd;
 const globalPath = typeof window !== 'undefined'
   ? (window as any).__ZIYA_CURRENT_PROJECT_PATH__
   : null;
 return globalPath && typeof globalPath === 'string'
   ? globalPath.replace(/\/+$/, '')
   : null;
}

/**
 * Strip a leading `cd <path> && ` (or `cd <path> ; `) prefix from a shell
 * command FOR DISPLAY PURPOSES ONLY. The prefix is removed ONLY when the
 * `cd` would not actually change directory from the known shell cwd — i.e.
 * <path> equals the project root, or is a `.` / `./` no-op. If the cwd is
 * unknown, only the unambiguous `.`/`./` no-op is stripped, so a real
 * `cd somewhere/else && ...` is always preserved.
 *
 * A bare `cd foo` (no following command) is never touched, since there the
 * cd IS the command the user ran.
 */
export function stripRedundantCdForDisplay(command: string): string {
  if (!command || typeof command !== 'string') return command;
  const match = command.match(
    /^\s*cd\s+("([^"]*)"|'([^']*)'|[^\s&;|]+)\s*(?:&&|;)\s*(\S[\s\S]*)$/
  );
  if (!match) return command;
  // Unquote the path (double, single, or bare token).
  const rawPath = match[2] !== undefined ? match[2]
    : match[3] !== undefined ? match[3]
    : match[1];
  const rest = match[4];
  if (!rest || rest.trim().length === 0) return command;

  const normalizedPath = rawPath.replace(/\/+$/, '');
  const isNoOp = normalizedPath === '.' || normalizedPath === './' || normalizedPath === '';
 const cwd = resolveShellCwd();
 const isCwd = cwd !== null && normalizedPath === cwd;

  if (isNoOp || isCwd) {
    return rest.trim();
  }
  return command;
}

/**
 * Enhance tool display header with arguments for better visibility
 * Generic implementation that can be overridden by internal formatter
 */
export function enhanceToolDisplayHeader(
  toolName: string,
  baseHeader: string,
  args: Record<string, any>
): string {
  // Try internal formatter first if registered
  if (enhanceToolHeaderPlugin) {
    const internalResult = enhanceToolHeaderPlugin(toolName, baseHeader, args);
    if (internalResult) return internalResult;
  }

  // Generic fallback: extract the most meaningful parameter
  // Common parameter names that indicate what was searched/queried
  const meaningfulParams = [
    'query', 'searchQuery', 'command', 'url',
    'acronym', 'taskId', 'ticketId', 'pipelineName'
  ];

  for (const param of meaningfulParams) {
    if (args[param] && typeof args[param] === 'string') {
      // Truncate long values
      let value = args[param];
      if (value.length > 60) {
        value = value.substring(0, 60) + '...';
      }

      // Format the header with the parameter
      const paramLabel = param.replace(/([A-Z])/g, ' $1').trim();
      return `${baseHeader}: ${value}`;
    }
  }

  // No meaningful parameters found, return base header
  return baseHeader;
}

/**
 * Detect and parse rich text formats in tool outputs
 */
function detectAndParseRichContent(content: string): {
  hasRichContent: boolean;
  format: 'html' | 'markdown' | 'ansi' | 'none';
  parsed?: string;
} {
  if (!content || typeof content !== 'string') {
    return { hasRichContent: false, format: 'none' };
  }

  // Detect HTML with code blocks (like workspace search results)
  if (content.includes('<pre><code class="language-')) {
    const parsedMarkdown = parseHtmlCodeBlocksToMarkdown(content);
    if (parsedMarkdown) {
      return {
        hasRichContent: true,
        format: 'html',
        parsed: parsedMarkdown
      };
    }
  }

  // Detect general HTML content
  if (content.includes('<div') || content.includes('<p>') || content.includes('<table')) {
    return {
      hasRichContent: true,
      format: 'html',
      parsed: content
    };
  }

  // Detect markdown formatting
  const hasMarkdownIndicators = (
    content.includes('```') || // Code blocks
    /^#{1,6}\s/.test(content) || // Headers
    /^\*\s/.test(content) || // Unordered lists
    /^\d+\.\s/.test(content) || // Ordered lists
    content.includes('**') || // Bold
    content.includes('__') || // Bold alternative
    /\[.*\]\(.*\)/.test(content) // Links
  );

  if (hasMarkdownIndicators) {
    return {
      hasRichContent: true,
      format: 'markdown',
      parsed: content
    };
  }

  // Detect ANSI escape codes (colored terminal output)
  if (content.includes('\x1b[') || content.includes('\u001b[')) {
    return {
      hasRichContent: true,
      format: 'ansi',
      parsed: content
    };
  }

  return { hasRichContent: false, format: 'none' };
}

/**
 * Parse HTML code blocks to markdown
 */
function parseHtmlCodeBlocksToMarkdown(htmlContent: string): string | null {
  // Extract result blocks: "N. /path/to/file ... <pre><code class="language-X">...</code></pre>"
  const resultRegex = /(\d+)\.\s+([^\n]+)\n\s+(\d+\s+matching\s+lines?)\s*\n<pre><code\s+class="language-(\w+)">([^]*?)<\/code><\/pre>/g;

  const matches = [...htmlContent.matchAll(resultRegex)];
  if (matches.length === 0) return null;

  let markdown = '';
  matches.forEach((match, index) => {
    const [, fileNumber, filePath, matchCount, language, code] = match;
    markdown += `### ${fileNumber}. ${filePath}\n\n`;
    markdown += `*${matchCount}*\n\n`;
    markdown += `\`\`\`${language || 'text'}\n${code.trim()}\n\`\`\`\n\n`;

    if (index < matches.length - 1) {
      markdown += `---\n\n`;
    }
  });

  return markdown;
}

export interface FormattedOutput {
  content: string;
  type: 'json' | 'text' | 'table' | 'list' | 'error' | 'search_results' | 'html_content';
  showInput?: boolean;
  summary?: string;
  collapsed?: boolean;
  metadata?: Record<string, any>;
  hierarchicalResults?: Array<{
    title: string;
    content: string;
    language?: string;
    metadata?: Record<string, any>;
    /** compact layout: rows sharing a group render under one header */
    group?: string;
    /** compact layout: right-aligned secondary text */
    detail?: string;
    /** compact layout: de-emphasised row */
    dim?: boolean;
  }>;
  /** 'compact': one line per hierarchical row (utils/hierarchicalGroups.ts) */
  layout?: 'compact';
  // Verification status propagated from structured tool results.
  verified?: boolean;
  verificationError?: string;
  // When set to 'diff', `content` is a unified-diff string suitable for
  // react-diff-view's parseDiff().  ToolBlock routes this to the diff
  // renderer instead of marked.parse / pre.
  // When set to 'memory', `memory` carries the structured card data and
  // ToolBlock renders <MemoryCard> instead of the generic tool chrome.
  renderAs?: 'diff' | 'memory';
  memory?: MemoryCardData;
}

/** One memory as listed by memory_search / memory_expand. */
export interface MemoryEntry {
  id: string;
  layer: string;
  content: string;
  tags: string[];
  /** 'contested' or 'probationary — unverified' when the store flagged it. */
  flag?: string;
}

export interface MemoryCardData {
  kind: 'proposed' | 'saved' | 'deleted' | 'retracted' | 'recalled';
  /** Single-memory kinds: the memory text.  recalled: the raw tool text. */
  content: string;
  layer: string;
  tags: string[];
  id: string;
  pendingCount?: number;
  /** recalled: parsed memories, in result order. */
  entries?: MemoryEntry[];
  /** recalled: the count the tool reported (includes probationary hits). */
  count?: number;
  /** recalled: what was looked up — the query or node id. */
  subject?: string;
  /** deleted: the reason the model gave. */
  reason?: string;
}

/**
 * Parse a Python literal (dict / list / tuple / str / bool / None / number)
 * as emitted by `repr()`.  Builtin tool results reach the renderer as the
 * Python repr of the return dict, e.g. `{'success': True, 'content': "it's"}`.
 * The naive quote-swap fallback in ToolBlock corrupts any string containing
 * a quote or the words True/False/None, so memory content (free prose) needs
 * a real parser.  Throws on malformed input.
 */
export function parsePythonLiteral(src: string): any {
  const s = src;
  let i = 0;
  const fail = (msg: string): never => { throw new Error(`parsePythonLiteral: ${msg} at ${i}`); };
  const ws = () => { while (i < s.length && /\s/.test(s[i])) i++; };

  const str = (): string => {
    const q = s[i];
    const close = s.startsWith(q + q + q, i) ? q + q + q : q;
    i += close.length;
    let out = '';
    while (i < s.length) {
      if (s.startsWith(close, i)) { i += close.length; return out; }
      const c = s[i++];
      if (c !== '\\') { out += c; continue; }
      const e = s[i++];
      switch (e) {
        case 'n': out += '\n'; break;
        case 't': out += '\t'; break;
        case 'r': out += '\r'; break;
        case '\\': out += '\\'; break;
        case "'": out += "'"; break;
        case '"': out += '"'; break;
        case 'x': out += String.fromCharCode(parseInt(s.substr(i, 2), 16)); i += 2; break;
        case 'u': out += String.fromCharCode(parseInt(s.substr(i, 4), 16)); i += 4; break;
        default: out += e === undefined ? '' : e;
      }
    }
    return fail('unterminated string');
  };

  const value = (): any => {
    ws();
    const c = s[i];
    if (c === undefined) return fail('unexpected end');
    if (c === '{') {
      i++;
      const obj: Record<string, any> = {};
      ws();
      if (s[i] === '}') { i++; return obj; }
      for (;;) {
        const k = value();
        ws();
        if (s[i] !== ':') fail('expected :');
        i++;
        obj[String(k)] = value();
        ws();
        if (s[i] === ',') { i++; ws(); if (s[i] === '}') { i++; return obj; } continue; }
        if (s[i] === '}') { i++; return obj; }
        fail('expected , or }');
      }
    }
    if (c === '[' || c === '(') {
      const end = c === '[' ? ']' : ')';
      i++;
      const arr: any[] = [];
      ws();
      if (s[i] === end) { i++; return arr; }
      for (;;) {
        arr.push(value());
        ws();
        if (s[i] === ',') { i++; ws(); if (s[i] === end) { i++; return arr; } continue; }
        if (s[i] === end) { i++; return arr; }
        fail(`expected , or ${end}`);
      }
    }
    if (c === '"' || c === "'") return str();
    if (s.startsWith('True', i)) { i += 4; return true; }
    if (s.startsWith('False', i)) { i += 5; return false; }
    if (s.startsWith('None', i)) { i += 4; return null; }
    const num = /^-?\d+(\.\d+)?([eE][-+]?\d+)?/.exec(s.slice(i));
    if (num) { i += num[0].length; return Number(num[0]); }
    return fail('unexpected token');
  };

  const v = value();
  ws();
  if (i !== s.length) fail('trailing content');
  return v;
}

/** Object result, or JSON / Python-repr string result parsed to an object; null otherwise. */
export function coerceToolResultObject(result: any): Record<string, any> | null {
  if (result && typeof result === 'object') return result;
  if (typeof result !== 'string') return null;
  const t = result.trim();
  if (!t.startsWith('{')) return null;
  try { return JSON.parse(t); } catch { /* not JSON */ }
  try { return parsePythonLiteral(t); } catch { /* not a Python literal either */ }
  return null;
}

export const MEMORY_TOOL_KIND: Record<string, MemoryCardData['kind']> = {
  memory_propose: 'proposed', mcp_memory_propose: 'proposed',
  memory_save: 'saved', mcp_memory_save: 'saved',
  memory_delete: 'deleted', mcp_memory_delete: 'deleted',
  memory_retract_proposal: 'retracted', mcp_memory_retract_proposal: 'retracted',
  memory_search: 'recalled', mcp_memory_search: 'recalled',
  memory_expand: 'recalled', mcp_memory_expand: 'recalled',
  memory_context: 'recalled', mcp_memory_context: 'recalled',
};

/** Tool names the memory card handles; ToolBlock routes these to formatMCPOutput. */
export const MEMORY_TOOL_NAMES: string[] = Object.keys(MEMORY_TOOL_KIND);

// `[m_1a2b] (layer) [flag] text…` — the entry line memory_search and
// memory_expand emit (memory_tools.py).  The flag is optional.
const MEMORY_ENTRY_RE = /^\[([^\]\n]+)\]\s+\(([^)\n]+)\)\s+(?:\[([^\]\n]+)\]\s+)?([\s\S]*)$/;
const MEMORY_TAGS_RE = /\s{2,}tags:\s*([^\n]*)$/;

/**
 * Parse the entry list memory_search / memory_expand return.  Entries are
 * blank-line separated; a paragraph that does not open with `[id] (layer)`
 * is a continuation of the previous entry's content (memory text may hold
 * blank lines).  Returns [] when nothing parses, so the caller shows the
 * text as-is.
 */
export function parseMemoryEntries(text: string): MemoryEntry[] {
  const entries: MemoryEntry[] = [];
  const paras = text.replace(/\r\n/g, '\n').split(/\n\s*\n/);
  for (const para of paras) {
    const p = para.trim();
    if (!p) continue;
    const m = p.match(MEMORY_ENTRY_RE);
    if (m) {
      entries.push({ id: m[1].trim(), layer: m[2].trim(), flag: m[3]?.trim() || undefined, content: m[4], tags: [] });
    } else if (entries.length) {
      entries[entries.length - 1].content += `\n\n${p}`;
    } else {
      return [];
    }
  }
  for (const e of entries) {
    const t = e.content.match(MEMORY_TAGS_RE);
    if (t) {
      e.tags = t[1].split(',').map(s => s.trim()).filter(Boolean);
      e.content = e.content.slice(0, t.index).trimEnd();
    }
    e.content = e.content.trim();
  }
  return entries;
}

function formatMemoryRecall(obj: Record<string, any>, input: any, raw: string): FormattedOutput {
  const content = typeof obj.content === 'string' ? obj.content : '';
  if (!content) return { content: obj.message || raw, type: 'text', collapsed: false };
  const entries = parseMemoryEntries(content);
  const count = typeof obj.count === 'number' ? obj.count : entries.length;
  const subject = typeof input?.query === 'string' ? input.query
    : (typeof input?.node_id === 'string' ? input.node_id : undefined);
  // `content` stays the full tool text: the chat record persists it and the
  // model reads it on later turns.
  return {
    content,
    type: 'text',
    collapsed: false,
    renderAs: 'memory',
    memory: { kind: 'recalled', content, layer: '', tags: [], id: '', entries, count, subject },
  };
}

function formatMemoryResult(toolName: string, result: any, input: any): FormattedOutput {
  const kind = MEMORY_TOOL_KIND[toolName];
  const obj = coerceToolResultObject(result);
  const raw = typeof result === 'string' ? result : JSON.stringify(result);
  if (!obj) return { content: raw, type: 'text', collapsed: false };
  if (obj.error) {
    const errText = typeof obj.error === 'string' ? obj.error : (obj.message || 'Unknown error');
    return { content: `❌ Error: ${errText}`, type: 'error', collapsed: false };
  }
  if (kind === 'recalled') return formatMemoryRecall(obj, input, raw);
  // Content comes from the result (backend echoes it) or, failing that, the
  // tool input.  Results persisted before the echo was added have neither;
  // those keep the plain message line rather than an empty card.
  const content = typeof obj.content === 'string' ? obj.content
    : (typeof input?.content === 'string' ? input.content : '');
  if (!content) return { content: obj.message || raw, type: 'text', collapsed: false };
  const tagsSrc = Array.isArray(obj.tags) ? obj.tags : (Array.isArray(input?.tags) ? input.tags : []);
  const layer = typeof obj.layer === 'string' && obj.layer ? obj.layer : (input?.layer || 'domain_context');
  const id = String(obj.proposal_id || obj.memory_id || '');
  const pendingCount = typeof obj.pending_count === 'number' ? obj.pending_count : undefined;
  const reason = kind === 'deleted' && typeof input?.reason === 'string' ? input.reason : undefined;
  return {
    content: obj.message || content,
    type: 'text',
    collapsed: false,
    renderAs: 'memory',
    memory: { kind, content, layer, tags: tagsSrc.map(String), id, pendingCount, reason },
  };
}

/**
 * Convert plain text URLs to markdown links
 */
function convertUrlsToMarkdownLinks(content: string): string {
  // Match URLs that aren't already in markdown link format [text](url)
  // This regex looks for URLs not preceded by ]( to avoid double-converting
  const urlRegex = /(?<!\]\()https?:\/\/[^\s<>]+/g;

  return content.replace(urlRegex, (url) => {
    // Extract a readable display name from the URL
    let displayText = url;

    // Remove trailing punctuation that might not be part of the URL
    const trailingPunct = url.match(/[.,;:!?)]+$/);
    if (trailingPunct) {
      url = url.slice(0, -trailingPunct[0].length);
      displayText = url;
    }

    // For long URLs, show domain + truncated path
    if (url.length > 60) {
      try {
        const urlObj = new URL(url);
        const pathSnippet = urlObj.pathname.length > 25
          ? urlObj.pathname.substring(0, 25) + '...'
          : urlObj.pathname;
        displayText = `${urlObj.hostname}${pathSnippet}`;
      } catch {
        displayText = `${url.substring(0, 60)}...`;
      }
    }

    // Return markdown link format
    return `[${displayText}](${url})${trailingPunct ? trailingPunct[0] : ''}`;
  });
}

/**
 * Convert HTML details/summary tags to markdown-friendly format
 * This prevents HTML from breaking out of TOOL_BLOCK fences
 */
function convertDetailsToMarkdown(content: string): string {
  // Match <details><summary>...</summary>...</details> patterns
  const detailsRegex = /<details>\s*<summary>(.*?)<\/summary>\s*([\s\S]*?)<\/details>/g;

  let result = content.replace(detailsRegex, (match, summary, body) => {
    // Strip HTML tags from summary
    const cleanSummary = summary.replace(/<[^>]+>/g, '');

    // Strip HTML tags from body but preserve code blocks
    const cleanBody = body.replace(/<[^>]+>/g, '').trim();

    // Convert URLs in the body to clickable links
    const bodyWithLinks = convertUrlsToMarkdownLinks(cleanBody);

    // Format as expandable section with bold header
    return `<details>\n<summary><strong>${cleanSummary}</strong></summary>\n\n${bodyWithLinks}\n\n</details>`;
  });

  // Convert URLs that are outside details blocks
  result = convertUrlsToMarkdownLinks(result);

  return result;
}

export function formatMCPOutput(
  toolName: string,
  result: any,
  input?: any,
  options: {
    maxLength?: number;
    showInput?: boolean;
    compact?: boolean;
    defaultCollapsed?: boolean;
    fadeLastLine?: boolean;
  } = {}
): FormattedOutput {
  // Missing output is not proof that the tool succeeded or failed.
  // Guard before plugins and per-tool formatters dereference the payload.
  if (result == null) {
    return {
      content: 'Tool result unavailable; execution outcome unknown.',
      type: 'error',
      showInput: false,
      collapsed: false,
    };
  }

  const { maxLength = 5000, showInput = false, compact = false, defaultCollapsed = true, fadeLastLine = false } = options;

  // Create a generic tool summary from input parameters
  const toolSummary = createToolSummary(toolName, input);

  // CRITICAL: If result is a string with HTML, convert details tags to markdown
  // This prevents HTML from breaking out of TOOL_BLOCK fences
  if (typeof result === 'string' && (result.includes('<details>') || result.includes('<summary>'))) {
    result = convertDetailsToMarkdown(result);
  }

  // EARLY CHECK: Detect rich content and render it appropriately
  if (typeof result === 'string') {
    const richContent = detectAndParseRichContent(result);

    if (richContent.hasRichContent && richContent.parsed) {
      const lines = richContent.parsed.split('\n');
      const shouldCollapse = richContent.parsed.length > 1000 || lines.length > 20;

      // Also convert URLs to links in rich content
      if (richContent.parsed) {
        richContent.parsed = convertUrlsToMarkdownLinks(richContent.parsed);
      }

      return {
        content: richContent.parsed,
        type: 'text', // Will be rendered as markdown through ToolBlock
        collapsed: shouldCollapse && defaultCollapsed,
        summary: shouldCollapse ? `${toolSummary ? `${toolSummary} - ` : ''}Rich content (${lines.length} lines)` : toolSummary
      };
    }
  }

  // Try FormatterRegistry (plugin system)
  if ((window as any).FormatterRegistry) {
    const formatter = (window as any).FormatterRegistry.getFormatter(toolName);
    if (formatter) {
      // A plugin formatter is third-party code.  An exception here reaches
      // chatApi's tool_display handler, which drops the whole event, so the
      // tool block never shows its result.  Use the generic formatting below.
      try {
        const formatterResult = formatter.format(toolName, result, { ...options, input });
        if (formatterResult) return formatterResult;
      } catch (e) {
        console.error(
          `Tool formatter '${formatter.formatterId}' failed for ${toolName}; using generic formatting:`, e);
      }
    }
  }

  // Handle double-encoded JSON strings (common in MCP responses)
  if (typeof result === 'string' && result.startsWith('{') && result.includes('\\n')) {
    try {
      result = JSON.parse(result);
    } catch (e) {
      // Not valid JSON, continue with string processing
    }
  }

  // Handle pre-structured tool results with hierarchicalResults
  // These come from chatApi.ts when it needs to pass structured data through the tool block
  if (result && typeof result === 'object' && result._isStructuredToolResult) {
    return {
      content: result.summary || '',
      type: result.type || 'search_results',
      collapsed: true,
      summary: result.summary,
      hierarchicalResults: result.hierarchicalResults,
      layout: result.layout
    };
  }

  // Handle error responses.
  //
  // Backends signal failure two ways: `error` as a human-readable string, or
  // `error: true` paired with the text in `message`.  Interpolating `error`
  // directly renders the useless "Error: true" for the latter (132 such
  // returns across app/mcp), discarding the real reason, so prefer `message`
  // whenever `error` is not itself a string.
  //
  // Runs before per-tool dispatch and claims every failing result, so it has
  // to carry the context the per-tool formatters used to add themselves:
  //
  //   1. A JSON *string* result slips past an object-only guard.  MarkdownRenderer
  //      routes plain-text file_* / ast_* output straight here, so an unparsed
  //      error object used to leak to the user as raw JSON.  Parse it first.
  //   2. `input.path` is appended when the message does not already name the
  //      file, preserving the context formatFileWrite's local branch provided.
  let errResult = result;
  if (typeof errResult === 'string' && errResult.trimStart().startsWith('{')) {
    try { errResult = JSON.parse(errResult); } catch { /* not JSON — leave as-is */ }
  }
  if (errResult && typeof errResult === 'object' && errResult.error) {
    const errText =
      typeof errResult.error === 'string'
        ? errResult.error
        : (errResult.message || errResult.detail || 'Unknown error');
    const detail = errResult.detail && errResult.detail !== errText ? `\n${errResult.detail}` : '';
    const pathCtx = input?.path && !errText.includes(input.path) ? ` (${input.path})` : '';
    return {
      content: `❌ Error: ${errText}${pathCtx}${detail}`,
      type: 'error',
      collapsed: false
    };
  }

  // Handle shell command outputs specially
  if (toolName === 'mcp_run_shell_command' && typeof result === 'string') {
    // For shell commands, the result should already include the command line
    // so we don't need to add it again
    const lines = result.split('\n');
    const shouldCollapse = lines.length > 5;

    let content = result;
    if (shouldCollapse && fadeLastLine && lines.length > 3) {
      const visibleLines = lines.slice(0, 3);
      const remainingLines = lines.slice(3);
      const lastVisibleLine = visibleLines[visibleLines.length - 1];
      const otherLines = visibleLines.slice(0, -1);

      content = otherLines.join('\n') + '\n' +
        `<span style="opacity: 0.6; font-style: italic;">${lastVisibleLine}</span>\n` +
        `<span style="opacity: 0.4; font-size: 0.9em;">... ${remainingLines.length} more lines ...</span>`;
    }

    return {
      content,
      type: 'text',
      showInput: false,
      collapsed: shouldCollapse && defaultCollapsed,
      summary: shouldCollapse ? `Output (${lines.length} lines, ${result.length} chars)` : undefined
    };
  }

  // Handle sequential thinking tool outputs specially
  if (toolName === 'mcp_sequentialthinking' || toolName === 'sequentialthinking') {
    return formatSequentialThinking(result, input, options);
  }

  // Handle time tool outputs specially (public builtin tool)
  if (toolName === 'mcp_get_current_time' || toolName === 'get_current_time') {
    let cleanResult = typeof result === 'string' ? result : String(result);

    // Clean up common formatting patterns
    cleanResult = cleanResult.replace(/^Input:\s*\{\}\s*\n*/, '');
    cleanResult = cleanResult.replace(/^Result:\s*\n*/, '');
    cleanResult = cleanResult.replace(/\n*Result:\s*\n*/, '\n');
    cleanResult = cleanResult.trim();

    // If it still contains "Result:" at the start, remove it
    if (cleanResult.startsWith('Result:')) {
      cleanResult = cleanResult.substring(7).trim();
    }

    return {
      content: cleanResult,
      type: 'text',
      showInput: false,
      collapsed: false
    };
  }

  // Handle file_read outputs (builtin tool)
  if (toolName === 'file_read' || toolName === 'mcp_file_read') {
    return formatFileRead(result, input, options);
  }

  // Handle memory_propose / memory_save outputs (builtin tools)
  if (MEMORY_TOOL_KIND[toolName]) {
    return formatMemoryResult(toolName, result, input);
  }

  // Handle file_write outputs (builtin tool)
  if (toolName === 'file_write' || toolName === 'mcp_file_write') {
    return formatFileWrite(result, input, options);
  }

  // Handle file_list outputs (builtin tool)
  if (toolName === 'file_list' || toolName === 'mcp_file_list') {
    return formatFileList(result, input, options);
  }

  // Handle AST tool outputs (builtin tools)
  if (toolName === 'ast_get_tree' || toolName === 'mcp_ast_get_tree' ||
      toolName === 'ast_search' || toolName === 'mcp_ast_search' ||
      toolName === 'ast_references' || toolName === 'mcp_ast_references') {
    return formatAstTool(toolName, result, input, options);
  }

  // Handle wrapped response pattern (common in MCP responses)
  if (result.content && typeof result.content === 'object') {
    return formatMCPOutput(toolName, result.content, input, options);
  }

  // Generic list/array formatting
  if (Array.isArray(result)) {
    return formatGenericArray(result, toolName, { showInput, input, maxLength });
  }

  // Generic room/team/group formatting
  if (hasRoomOrGroupPattern(result)) {
    return formatRoomOrGroupData(result, { showInput, input, maxLength });
  }

  // Generic user/employee data formatting  
  if (hasUserDataPattern(result)) {
    return formatUserData(result, { showInput, input, maxLength });
  }

  // Generic HTML content pattern detection  
  if (hasHtmlContentPattern(result)) {
    return formatHtmlContent(result.content, { showInput, input, maxLength });
  }

  // Generic status wrapper pattern detection
  if (hasStatusWrapperPattern(result)) {
    return formatStatusWrapper(result, { showInput, input, maxLength });
  }

  // Generic multi-repository pattern detection
  if (hasRepositoryPattern(result)) {
    return formatRepositoryData(result, { showInput, input, maxLength });
  }

  // Generic team/user hierarchy pattern detection
  if (hasTeamHierarchyPattern(result)) {
    return formatTeamHierarchy(result, { showInput, input, maxLength });
  }

  // Generic time-series/metrics pattern detection
  if (hasMetricsPattern(result)) {
    return formatMetrics(result, { showInput, input, maxLength });
  }

  // Handle string results
  if (typeof result === 'string') {
    // Convert URLs to markdown links
    result = convertUrlsToMarkdownLinks(result);

    // Check if it's a large text output that should be collapsed
    const lines = result.split('\n');
    const shouldCollapse = result.length > 500 || lines.length > 5;

    let content = result;
    if (shouldCollapse && fadeLastLine && lines.length > 3) {
      const visibleLines = lines.slice(0, 3);
      const remainingLines = lines.slice(3);
      const lastVisibleLine = visibleLines[visibleLines.length - 1];
      const otherLines = visibleLines.slice(0, -1);

      content = otherLines.join('\n') + '\n' +
        `<span style="opacity: 0.6; font-style: italic;">${lastVisibleLine}</span>\n` +
        `<span style="opacity: 0.4; font-size: 0.9em;">... ${remainingLines.length} more lines ...</span>`;
    }

    // Check if it's JSON-like
    if ((result.startsWith('{') || result.startsWith('[')) && result.length > 2) {
      try {
        const parsed = JSON.parse(result);
        return formatObject(parsed, { maxLength, showInput, input, compact, defaultCollapsed, toolSummary, fadeLastLine });
      } catch (e) {
        // Not JSON, treat as plain text
        return {
          content,
          type: 'text',
          showInput: false,
          collapsed: shouldCollapse && defaultCollapsed,
          summary: shouldCollapse ? `Output (${result.length} chars, ${lines.length} lines)` : undefined
        };
      }
    }
    return {
      content: showInput ? `Input: ${formatInput(input)}\n\nResult:\n${content}` : content,
      type: 'text',
      showInput: false,
      collapsed: shouldCollapse && defaultCollapsed,
      summary: shouldCollapse ? `Output (${result.length} chars, ${lines.length} lines)` : undefined
    };
  }

  // Handle object/array results
  if (typeof result === 'object' && result !== null) {
    return formatObject(result, { maxLength, showInput: false, input, compact, defaultCollapsed, toolSummary, fadeLastLine });
  }

  // Handle primitive types
  const stringResult = String(result);
  return {
    content: stringResult,
    type: 'text',
    showInput: false,
    collapsed: false,
    summary: undefined
  };
}

// Generic pattern detection functions (public-safe)
function hasSearchResultsPattern(result: any): boolean {
  return result &&
    typeof result === 'object' &&
    result.content &&
    Array.isArray(result.content.results);
}

function hasRoomOrGroupPattern(result: any): boolean {
  return result && (
    (result.rooms && Array.isArray(result.rooms)) ||
    (result.data && result.data.groups && Array.isArray(result.data.groups)) ||
    (Array.isArray(result) && result[0] && (result[0].teamName || result[0].name || result[0].roomName))
  );
}

function hasUserDataPattern(result: any): boolean {
  return result && typeof result === 'object' &&
    (result.login || result.name || result.ownerLogin) &&
    (result.department_name || result.job_title || result.managerLogin);
}

function hasHtmlContentPattern(result: any): boolean {
  return result &&
    typeof result === 'object' &&
    result.content &&
    typeof result.content.content === 'string';
}

function hasStatusWrapperPattern(result: any): boolean {
  return result &&
    typeof result === 'object' &&
    result.status === 'success' &&
    result.data;
}

function hasRepositoryPattern(result: any): boolean {
  return result &&
    (result.gitRepositories ||
      (Array.isArray(result) && result[0]?.repositoryName) ||
      (result.repositories && Array.isArray(result.repositories)));
}

function hasTeamHierarchyPattern(result: any): boolean {
  return result &&
    ((Array.isArray(result.data) && result.data[0]?.members && result.data[0]?.owners) ||
      (Array.isArray(result) && result[0]?.members && result[0]?.owners) ||
      (result.teams && Array.isArray(result.teams)));
}

function hasMetricsPattern(result: any): boolean {
  return result &&
    typeof result === 'object' &&
    (result.totalCount || result.metrics || result.data?.totalCount);
}

// Generic formatting functions (public-safe)
function formatShellCommand(result: string, options: any): FormattedOutput {
  const { input, toolSummary, fadeLastLine = false, defaultCollapsed = true } = options;
  const commandExecuted = toolSummary?.replace(/^\$ /, '') || input?.command || '';

  // Extract command from result if not in input (fallback)
  let displayCommand = commandExecuted;
  if (!displayCommand && result.startsWith('$ ')) {
    const firstLine = result.split('\n')[0];
    displayCommand = firstLine.substring(2); // Remove '$ ' prefix
  }

  const lines = result.split('\n');
  const lineCount = lines.length;
  const shouldCollapse = lineCount > 5;

  let content = result;
  if (shouldCollapse && fadeLastLine && lines.length > 3) {
    const visibleLines = lines.slice(0, 3);
    const remainingLines = lines.slice(3);
    const lastVisibleLine = visibleLines[visibleLines.length - 1];
    const otherLines = visibleLines.slice(0, -1);

    content = otherLines.join('\n') + '\n' +
      `<span style="opacity: 0.6; font-style: italic;">${lastVisibleLine}</span>\n` +
      `<span style="opacity: 0.4; font-size: 0.9em;">... ${remainingLines.length} more lines ...</span>`;
  }

  // Create a more descriptive summary that includes the command
  let summaryText: string | undefined = undefined;
  if (shouldCollapse && displayCommand) {
    summaryText = `$ ${displayCommand} - Output (${lineCount} lines, ${result.length} chars)`;
  } else if (shouldCollapse) {
    summaryText = `Command output (${lineCount} lines)`;
  }

  return {
    content,
    type: 'text',
    showInput: false,
    collapsed: shouldCollapse && defaultCollapsed,
    summary: shouldCollapse && displayCommand
      ? `${toolSummary || `$ ${displayCommand}`} - Output (${lineCount} lines, ${result.length} chars)`
      : shouldCollapse ? `Command output (${lineCount} lines)` : undefined
  };
}

function formatSequentialThinking(result: any, input: any, options: any): FormattedOutput {
  const thinkingContent = result?.thought || input?.thought || result?.content || '';
  const thoughtNumber = Number(result?.thoughtNumber || input?.thoughtNumber || 1);
  const totalThoughts = Number(result?.totalThoughts || input?.totalThoughts || 1);
  const nextThoughtNeeded = result?.nextThoughtNeeded;

  const statusSuffix = nextThoughtNeeded ? '\n\n_Continuing..._' : '';
  const content = `🤔 **Thought ${thoughtNumber}/${totalThoughts}**\n\n${thinkingContent}${statusSuffix}`;

  return {
    content,
    type: 'text',
    collapsed: false,
    summary: `Thought ${thoughtNumber}/${totalThoughts}`
  };
}

// Map file extensions to language identifiers for syntax highlighting
function getLanguageFromPath(filePath: string): string {
  const ext = filePath.split('.').pop()?.toLowerCase() || '';
  const extMap: Record<string, string> = {
    ts: 'typescript', tsx: 'tsx', js: 'javascript', jsx: 'jsx',
    py: 'python', rs: 'rust', go: 'go', java: 'java', rb: 'ruby',
    c: 'c', cpp: 'cpp', h: 'c', hpp: 'cpp', cs: 'csharp',
    json: 'json', yaml: 'yaml', yml: 'yaml', toml: 'toml',
    md: 'markdown', css: 'css', scss: 'scss', html: 'html',
    xml: 'xml', sql: 'sql', sh: 'bash', bash: 'bash', zsh: 'bash',
    kt: 'kotlin', swift: 'swift', r: 'r', lua: 'lua', perl: 'perl',
    tf: 'hcl', dockerfile: 'docker', makefile: 'makefile',
  };
  return extMap[ext] || '';
}

function formatFileRead(result: any, input: any, options: any): FormattedOutput {
  const { defaultCollapsed = true } = options;

  // When result arrives as a string (JSON-serialised by the backend),
  // parse it into a structured object so we can extract content/metadata/path.
  if (typeof result === 'string') {
    try {
      const parsed = JSON.parse(result);
      if (parsed && typeof parsed === 'object') {
        return formatFileRead(parsed, input, options);
      }
    } catch {
      // Unparseable string — treat as raw file content
      let fileText = result;

      // Defensive: strip Python dict wrapper if the backend returned str()
      // instead of json.dumps().  Pattern: {'content': '...', 'path': '...'}
      const pyDictMatch = fileText.match(/^\{'content':\s*'([\s\S]*)',\s*'(?:metadata|path)':/);
      if (pyDictMatch) {
        fileText = pyDictMatch[1].replace(/\\n/g, '\n').replace(/\\t/g, '\t').replace(/\\'/g, "'");
      }

      const lines = fileText.split('\n');
      const shouldCollapse = fileText.length > 600 || lines.length > 8;
      const filePath = input?.path || '';
      const fileName = filePath.split('/').pop() || '';
      let summary: string;
      if (fileName) {
        summary = `📄 **${fileName}** — ${lines.length} line${lines.length !== 1 ? 's' : ''}`;
      } else {
        summary = `📄 Output (${lines.length} lines)`;
      }
      return {
        content: fileText,
        type: 'text',
        showInput: false,
        collapsed: shouldCollapse && defaultCollapsed,
        summary: shouldCollapse ? summary : undefined,
      };
    }
  }

  // Handle structured result: {content, metadata, path}
  const filePath = result.path || input?.path || '';
  const metadata = result.metadata || '';
  const fileContent = result.content || '';
  const fileName = filePath.split('/').pop() || filePath;

  if (!fileContent) {
    return { content: `📄 ${filePath} — (empty file)`, type: 'text', collapsed: false };
  }

  const lines = fileContent.split('\n');
  const lineCount = lines.length;
  const shouldCollapse = lineCount > 8 || fileContent.length > 600;

  // Build a concise summary for the collapsed header
  let summary = `📄 **${fileName}**`;
  if (metadata) {
    summary += ` — ${metadata}`;
  } else {
    summary += ` — ${lineCount} line${lineCount !== 1 ? 's' : ''}`;
  }

  // Return raw file content — ToolBlock handles syntax highlighting
  // via the backend's syntax hint in the tool fence header.
  return {
    content: fileContent,
    type: 'text',
    showInput: false,
    collapsed: shouldCollapse && defaultCollapsed,
    summary: shouldCollapse ? summary : undefined,
  };
}

function formatFileWrite(result: any, input: any, options: any): FormattedOutput {
  const { defaultCollapsed = true } = options || {};
  // Parse string results into structured objects
  if (typeof result === 'string') {
    try {
      const parsed = JSON.parse(result);
      if (parsed && typeof parsed === 'object') {
        return formatFileWrite(parsed, input, options);
      }
    } catch {
      // Not JSON.  chatApi persists `formatted.content` -- for a patch that
      // is the unified diff synthesized below -- as the tool fence body and
      // drops `renderAs`; on reload ToolBlock hands that string back here.
      // Without this branch it fell through as plain text and was Prism-
      // highlighted as the file's language, so an already-applied write
      // looked like a raw diff.  Recognise our own output and re-route it.
      if (/^diff --git /.test(result)) {
        const pathMatch = result.match(/^diff --git a\/(\S+) b\//);
        const diffPath = pathMatch ? pathMatch[1] : (input?.path || 'file');
        const hunkLines = result.split('\n').filter(l => /^[+-](?![+-]{2} )/.test(l)).length;
        const shouldCollapse = hunkLines > 6 || result.length > 400;
        return {
          content: result,
          type: 'text',
          showInput: false,
          collapsed: shouldCollapse && defaultCollapsed,
          summary: `✏️ **${diffPath}** (patched)`,
          renderAs: 'diff',
        };
      }
      return { content: result, type: 'text', collapsed: false };
    }
  }

  const filePath = result.path || input?.path || '';
  const bytesWritten = result.bytes_written;
  const message = result.message || '';
  const isPatch = !!input?.patch;

  let icon = '📝';
  if (message.startsWith('Created')) icon = '🆕';
  else if (isPatch) icon = '✏️';

  let summary = `${icon} **${filePath}**`;
  if (bytesWritten != null) {
    summary += ` — ${bytesWritten.toLocaleString()} bytes`;
  }
  if (isPatch) {
    const occMatch = message.match(/replaced (\d+) of (\d+)/);
    if (occMatch) {
      summary += ` (${occMatch[1]} of ${occMatch[2]} occurrence${occMatch[2] !== '1' ? 's' : ''} replaced)`;
    } else {
      summary += ' (patched)';
    }
  } else if (message.startsWith('Created')) {
    summary += ' (new file)';
  }

  // Build an expandable body so the reader can inspect what was actually
  // written, not just the byte count.  Two cases:
  //
  //   1. Patch mode: synthesize a unified diff with `patch` as removals
  //      and `content` as additions, then mark renderAs='diff' so
  //      ToolBlock routes through react-diff-view.  Real diff coloring,
  //      no `+ `/`- ` prefix noise on the displayed lines.
  //
  //   2. Full write / new file: we don't have the previous file content,
  //      so a synthetic diff would be all-additions and misleading.
  //      Show the new content as plain text instead (same UX as file_read).
  const writtenContent = typeof input?.content === 'string' ? input.content : '';
  const patchFind = typeof input?.patch === 'string' ? input.patch : '';

  if (isPatch && patchFind) {
    const diffPath = filePath || 'file';
    const findLines = patchFind.split('\n');
    const replaceLines = writtenContent.split('\n');
    const diffStr =
      `diff --git a/${diffPath} b/${diffPath}\n` +
      `--- a/${diffPath}\n` +
      `+++ b/${diffPath}\n` +
      `@@ -1,${findLines.length} +1,${replaceLines.length} @@\n` +
      findLines.map(l => '-' + l).join('\n') + '\n' +
      replaceLines.map(l => '+' + l).join('\n');
    const totalLines = findLines.length + replaceLines.length;
    const shouldCollapse = totalLines > 6 || diffStr.length > 400;
    return {
      content: diffStr,
      type: 'text',
      showInput: false,
      collapsed: shouldCollapse && defaultCollapsed,
      summary,
      renderAs: 'diff',
    };
  }

  if (writtenContent) {
    const lines = writtenContent.split('\n');
    const shouldCollapse = writtenContent.length > 600 || lines.length > 8;
    return {
      content: writtenContent,
      type: 'text',
      showInput: false,
      collapsed: shouldCollapse && defaultCollapsed,
      summary,
    };
  }

  // No content available (odd backend response) — keep prior compact form.
  return {
    content: summary,
    type: 'text',
    showInput: false,
    collapsed: false,
  };
}

function formatFileList(result: any, input: any, options: any): FormattedOutput {
  const { defaultCollapsed = true } = options;

  // Parse string results into structured objects
  if (typeof result === 'string') {
    try {
      const parsed = JSON.parse(result);
      if (parsed && typeof parsed === 'object') {
        return formatFileList(parsed, input, options);
      }
    } catch {
      // Plain text listing — use as-is
    }
  }

  const listContent = result.content || (typeof result === 'string' ? result : '');
  if (!listContent) {
    return { content: '📁 (empty directory)', type: 'text', collapsed: false };
  }

  const lines = listContent.split('\n');
  const header = lines[0] || '';
  const entryLines = lines.slice(1);
  const shouldCollapse = entryLines.length > 10;

  // Extract count from header like "Contents of ./  [15 entries]"
  const countMatch = header.match(/\[(\d+) entries/);
  const dirPath = input?.path || '.';
  const pattern = input?.pattern;
  let summaryText = `📁 **${dirPath}/**`;
  if (countMatch) summaryText += ` — ${countMatch[1]} entries`;
  if (pattern) summaryText += ` (${pattern})`;

  return {
    content: listContent,
    type: 'text',
    showInput: false,
    collapsed: shouldCollapse && defaultCollapsed,
    summary: shouldCollapse ? summaryText : undefined,
  };
}

function formatAstTool(toolName: string, result: any, input: any, options: any): FormattedOutput {
  const { defaultCollapsed = true } = options;

  const content = typeof result === 'string' ? result : JSON.stringify(result, null, 2);
  const lines = content.split('\n');
  const shouldCollapse = lines.length > 10 || content.length > 800;

  const cleanName = toolName.replace('mcp_', '').replace(/_/g, ' ');
  let summary = `🌳 **${cleanName}**`;
  if (input?.path) summary += `: ${input.path}`;
  else if (input?.query) summary += `: "${input.query}"`;
  else if (input?.name) summary += `: ${input.name}`;
  if (lines.length > 1) summary += ` — ${lines.length} lines`;

  return {
    content,
    type: 'text',
    showInput: false,
    collapsed: shouldCollapse && defaultCollapsed,
    summary: shouldCollapse ? summary : undefined,
  };
}

function formatStatusWrapper(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input, maxLength } = options;

  // Extract the actual data from status wrapper
  const data = result.data;

  // If data is an array with team/user-like objects
  if (Array.isArray(data) && data[0]?.name) {
    const items = data.map(item => formatGenericItem(item)).join('\n\n');
    return {
      content: showInput ? `Input: ${formatInput(input)}\n\nResults:\n\n${items}` : `Results:\n\n${items}`,
      type: 'list',
      showInput,
      collapsed: data.length > 5,
      summary: data.length > 5 ? `${data.length} items` : undefined
    };
  }

  // If data has groups (common pattern)
  if (data.groups && Array.isArray(data.groups)) {
    const groups = data.groups.map(group => formatGenericGroup(group)).join('\n\n');
    return {
      content: showInput ? `Input: ${formatInput(input)}\n\nGroups:\n\n${groups}` : `Groups:\n\n${groups}`,
      type: 'list',
      showInput,
      collapsed: data.groups.length > 5
    };
  }

  // Fallback to JSON for complex status wrappers
  return formatObject(data, { maxLength: maxLength, showInput, input, compact: false, defaultCollapsed: true });
}

function formatRepositoryData(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input } = options;

  const repos = result.gitRepositories || result.repositories || result;
  if (!Array.isArray(repos)) return formatObject(result, { maxLength: options.maxLength, showInput, input, compact: false, defaultCollapsed: true });

  const repoList = repos.map((repo: any) => {
    let info = `• **${repo.repositoryName || repo.name}**`;
    if (repo.repositoryPath || repo.path) {
      info += ` (${repo.repositoryPath || repo.path})`;
    }
    info += '\n';

    // Generic status formatting
    if (repo.gitStatus || repo.status) {
      const status = repo.gitStatus || repo.status;
      const statusPreview = typeof status === 'string' ?
        status.split('\n').slice(0, 2).join(' | ') : String(status);
      info += `  Status: ${statusPreview}\n`;
    }

    // Generic diff/changes formatting
    if (repo.gitDiff || repo.diff || repo.changes) {
      const diff = repo.gitDiff || repo.diff || repo.changes;
      if (typeof diff === 'string') {
        if (diff.includes('too large')) {
          info += `  Changes: Large changes (too large to display)\n`;
        } else if (diff.length > 100) {
          info += `  Changes: ${diff.split('\n').length} lines\n`;
        } else if (diff.trim()) {
          info += `  Changes: Present\n`;
        } else {
          info += `  Changes: None\n`;
        }
      }
    }

    return info;
  }).join('\n');

  return {
    content: showInput ? `Input: ${formatInput(input)}\n\nRepositories (${repos.length}):\n\n${repoList}` : `Repositories (${repos.length}):\n\n${repoList}`,
    type: 'list',
    showInput,
    collapsed: repos.length > 5,
    summary: repos.length > 5 ? `${repos.length} repositories` : undefined
  };
}

function formatTeamHierarchy(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input } = options;

  const teams = result.data || result.teams || result;
  if (!Array.isArray(teams)) return formatObject(result, { maxLength: options.maxLength, showInput, input, compact: false, defaultCollapsed: true });

  const teamList = teams.map((team: any) => {
    let info = `• **${team.teamName || team.name}**\n`;

    if (team.description) {
      info += `  Description: ${team.description}\n`;
    }

    // Generic member/owner formatting
    if (team.members) {
      const memberCount = typeof team.members === 'string' ?
        team.members.split(' ').length :
        Array.isArray(team.members) ? team.members.length : 0;
      info += `  Members: ${memberCount} member${memberCount === 1 ? '' : 's'}\n`;
    }

    if (team.owners) {
      const ownerCount = typeof team.owners === 'string' ?
        team.owners.split(' ').length :
        Array.isArray(team.owners) ? team.owners.length : 0;
      info += `  Owners: ${ownerCount} owner${ownerCount === 1 ? '' : 's'}\n`;
    }

    return info;
  }).join('\n');

  return {
    content: showInput ? `Input: ${formatInput(input)}\n\nTeams (${teams.length}):\n\n${teamList}` : `Teams (${teams.length}):\n\n${teamList}`,
    type: 'list',
    showInput,
    collapsed: teams.length > 5
  };
}

function formatMetrics(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input } = options;

  // Extract metrics from various common patterns
  const metrics = result.totalCount || result.metrics || result.data?.totalCount || result;

  if (typeof metrics === 'object' && metrics) {
    const metricsList = Object.entries(metrics)
      .filter(([key, value]) => typeof value === 'object' && value !== null)
      .map(([category, data]: [string, any]) => {
        const categoryName = category.replace(/_/g, ' ').toLowerCase()
          .replace(/\b\w/g, l => l.toUpperCase()); // Title case

        let categoryInfo = `• **${categoryName}**\n`;

        // Format numeric metrics generically
        Object.entries(data).forEach(([metricName, value]) => {
          if (typeof value === 'number') {
            const displayName = metricName.replace(/([A-Z])/g, ' $1')
              .replace(/^./, str => str.toUpperCase());
            categoryInfo += `  ${displayName}: ${value}\n`;
          }
        });

        return categoryInfo;
      }).join('\n');

    return {
      content: showInput ? `Input: ${formatInput(input)}\n\nMetrics Summary:\n\n${metricsList}` : `Metrics Summary:\n\n${metricsList}`,
      type: 'table',
      showInput,
      collapsed: Object.keys(metrics).length > 5
    };
  }

  return formatObject(result, { maxLength: options.maxLength, showInput, input, compact: false, defaultCollapsed: true });
}

function formatGenericArray(arr: any[], toolName: string, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input, maxLength } = options;

  if (!arr.length) {
    // Extract query information from input to show what was searched
    let queryInfo = '';
    if (input) {
      // For workspace search
      if (input.searchQuery) {
        queryInfo = `"${input.searchQuery}"`;
        if (input.searchType) queryInfo += ` (${input.searchType})`;
        if (input.globPatterns?.length) queryInfo += `\n**Files:** ${input.globPatterns.join(', ')}`;
      }
      // For generic searches
      else if (input.query) {
        queryInfo = `"${input.query}"`;
      }
      // Fallback: show formatted input
      else if (showInput) {
        queryInfo = `**Search parameters:**\n${formatInput(input)}`;
      }
    }

    const message = queryInfo ? `${queryInfo}\n\nNo results found` : 'No results found';
    return { content: message, type: 'text', collapsed: false };
  }

  // Format based on common patterns
  const items = arr.map((item, index) => {
    if (typeof item === 'object' && item) {
      return formatGenericItem(item);
    }
    return `${index + 1}. ${item}`;
  }).join('\n\n');

  const content = showInput ? `Input: ${formatInput(input)}\n\nResults (${arr.length}):\n\n${items}` : `Results (${arr.length}):\n\n${items}`;

  return {
    content: content.length > maxLength ? content.substring(0, maxLength) + '\n...\n[Results truncated]' : content,
    type: 'list',
    showInput,
    collapsed: arr.length > 10,
    summary: arr.length > 10 ? `${arr.length} items` : undefined
  };
}

function formatRoomOrGroupData(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input, maxLength } = options;

  // Extract rooms or groups
  const rooms = result.rooms || (result.data && result.data.groups) || (Array.isArray(result) ? result : []);

  if (!rooms.length) {
    return { content: 'No rooms or groups found', type: 'text', collapsed: false };
  }

  const roomList = rooms.map((room: any) => {
    let info = `• **${room.name || room.details?.label || room.teamName || 'Unnamed'}**\n`;

    if (room.description || room.details?.description) {
      info += `  Description: ${room.description || room.details.description}\n`;
    }

    // Add type-specific info
    if (room.enableSprints !== undefined) {
      info += `  Features: Sprints ${room.enableSprints ? '✓' : '✗'}, Kanban ${room.enableKanban ? '✓' : '✗'}\n`;
    }

    if (room.members && Array.isArray(room.members)) {
      info += `  Members: ${room.members.length} member${room.members.length === 1 ? '' : 's'}\n`;
    }

    if (room.owners && Array.isArray(room.owners)) {
      info += `  Owners: ${room.owners.length} owner${room.owners.length === 1 ? '' : 's'}\n`;
    }

    if (room.id || room.details?.ticketyId) {
      info += `  ID: ${room.id || room.details.ticketyId}\n`;
    }

    return info;
  }).join('\n');

  const title = result.rooms ? 'Taskei Rooms' : result.data?.groups ? 'Resolver Groups' : 'Teams';
  const content = showInput ? `Input: ${formatInput(input)}\n\n${title} (${rooms.length}):\n\n${roomList}` : `${title} (${rooms.length}):\n\n${roomList}`;

  return {
    content: content.length > maxLength ? content.substring(0, maxLength) + '\n...\n[Content truncated]' : content,
    type: 'list',
    showInput,
    collapsed: rooms.length > 10
  };
}

function formatUserData(result: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input } = options;

  // Handle both direct user data and wrapped responses
  const userData = result.content || result;

  let userInfo = '';

  if (userData.name || userData.ownerName) {
    userInfo += `**${userData.name || userData.ownerName}** (${userData.login || userData.ownerLogin})\n\n`;
  }

  // Add role/position info
  if (userData.job_title) {
    userInfo += `• **Position:** ${userData.job_title}\n`;
  }
  if (userData.department_name) {
    userInfo += `• **Department:** ${userData.department_name}\n`;
  }
  if (userData.manager || userData.managerName || userData.managerLogin) {
    const managerInfo = userData.manager ? userData.manager.login : (userData.managerName || userData.managerLogin);
    userInfo += `• **Manager:** ${userData.managerName || managerInfo} (${userData.managerLogin || managerInfo})\n`;
  }

  // Add location info
  if (userData.building) {
    userInfo += `• **Location:** ${userData.building}\n`;
  }
  if (userData.city && userData.country) {
    userInfo += `• **City:** ${userData.city}, ${userData.country}\n`;
  }

  // Add tenure info
  if (userData.total_tenure_formatted) {
    userInfo += `• **Tenure:** ${userData.total_tenure_formatted}\n`;
  }

  // Add contact info
  if (userData.email) {
    userInfo += `• **Email:** ${userData.email}\n`;
  }

  const content = showInput ? `Input: ${formatInput(input)}\n\nUser Information:\n\n${userInfo}` : `User Information:\n\n${userInfo}`;

  return {
    content,
    type: 'list',
    showInput,
    collapsed: false
  };
}

function formatGenericItem(item: any): string {
  let info = `• **${item.name || item.title || item.displayName || 'Unnamed'}**\n`;

  if (item.description) {
    info += `  Description: ${item.description}\n`;
  }

  // Format common fields generically
  ['id', 'type', 'status', 'owner', 'created', 'modified'].forEach(field => {
    if (item[field]) {
      const displayName = field.charAt(0).toUpperCase() + field.slice(1);
      let value = item[field];

      // Format timestamps
      if (typeof value === 'number' && value > 1000000000) {
        value = new Date(value * 1000).toLocaleDateString();
      }

      info += `  ${displayName}: ${value}\n`;
    }
  });

  return info;
}

function formatGenericGroup(group: any): string {
  const name = group.details?.label || group.name || 'Unnamed Group';
  const description = group.details?.description || group.description || '';

  let info = `• **${name}**\n`;
  if (description) {
    info += `  Description: ${description}\n`;
  }
  if (group.id || group.details?.ticketyId) {
    info += `  ID: ${group.id || group.details.ticketyId}\n`;
  }

  return info;
}

// Helper to extract query from search results content
function extractQueryFromSearchResults(content: any): string | null {
  // Try to parse search metadata from various formats
  if (typeof content === 'string') {
    // Look for "Query: X" pattern in search results
    const queryMatch = content.match(/Query:\s*"([^"]+)"/);
    if (queryMatch) return queryMatch[1];

    // Look for search results header with query
    const headerMatch = content.match(/Search results for "([^"]+)"/i);
    if (headerMatch) return headerMatch[1];
  }

  // Check if it's in the metadata
  if (content.query) return content.query;
  if (content.searchQuery) return content.searchQuery;

  return null;
}

function formatSearchResults(searchContent: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input, maxLength } = options;
  const results = searchContent.results || [];

  // Extract query information for display (needed for both success and no-results cases)
  const query = input?.query || input?.searchQuery || extractQueryFromSearchResults(searchContent) || '';
  const domain = input?.domain || 'ALL';

  if (!results.length) {
    // Show query information BEFORE no results message
    let queryInfo = '';
    if (query) {
      queryInfo = `🔍 "${query}"${domain !== 'ALL' ? ` in **${domain}**` : ''}`;
    } else if (showInput && input) {
      queryInfo = `**Search parameters:**\n${formatInput(input)}`;
    }

    const message = queryInfo ? `${queryInfo}\n\nNo results found` : 'No results found';

    return {
      content: message,
      type: 'search_results',
      collapsed: false
    };
  }

  // Create a summary with query information
  let summaryPrefix = '';
  if (query) {
    summaryPrefix = `🔍 "${query}"${domain !== 'ALL' ? ` in ${domain}` : ''}\n\n`;
  }

  // Create results summary
  const summary = `Found ${results.length} result${results.length === 1 ? '' : 's'}${searchContent.totalResults ? ` (${searchContent.totalResults} total)` : ''}`;

  // Format results in a more readable way
  let formattedResults = '';

  // Handle different result formats
  if (results[0].filepath) {
    // Workspace search format
    formattedResults = results.map((result: any, index: number) => {
      const lineCount = result.lines ? result.lines.length : 0;
      return `${index + 1}. ${result.filepath}\n   ${lineCount} matching line${lineCount === 1 ? '' : 's'}`;
    }).join('\n\n');
  } else if (results[0].url) {
    // Internal search format  
    formattedResults = results.map((result: any, index: number) => {
      const domain = result.domain ? `[${result.domain}]` : '';
      const date = result.modificationDate ? new Date(result.modificationDate).toLocaleDateString() : '';
      const title = result.displayTitle || 'Untitled';
      const url = result.url || '';

      // Create markdown link for the title
      const titleLink = url ? `[${title}](${url})` : title;

      return `${index + 1}. ${titleLink} ${domain}\n   ${date ? `Modified: ${date}` : ''}`;
    }).join('\n\n');
  } else {
    // Generic object format
    formattedResults = JSON.stringify(results, null, 2);
  }

  const content = showInput
    ? `Input: ${formatInput(input)}\n\n${summaryPrefix}${summary}\n\n${formattedResults}`
    : `${summaryPrefix}${summary}\n\n${formattedResults}`;

  return {
    content: content.length > maxLength ? content.substring(0, maxLength) + '\n...\n[Results truncated]' : content,
    type: 'search_results',
    showInput,
    summary,
    collapsed: true,
    metadata: { resultCount: results.length, totalResults: searchContent.totalResults }
  };
}

function formatHtmlContent(contentObj: any, options: { showInput: boolean; input?: any; maxLength: number }): FormattedOutput {
  const { showInput, input, maxLength } = options;
  const htmlContent = contentObj.content || '';

  // Extract meaningful info from HTML
  const summary = `HTML content (${htmlContent.length} chars)`;

  // For HTML content, provide a much shorter preview
  const preview = htmlContent.substring(0, 200) + (htmlContent.length > 200 ? '...' : '');

  const content = showInput
    ? `Input: ${formatInput(input)}\n\nHTML Content Preview:\n${preview}\n\n[Full content available in collapsed view]`
    : `HTML Content Preview:\n${preview}\n\n[Full content available in collapsed view]`;

  return {
    content: htmlContent.length > maxLength ? htmlContent.substring(0, maxLength) + '\n...\n[Content truncated]' : htmlContent,
    type: 'html_content',
    showInput,
    summary,
    collapsed: true
  };
}

function formatObject(obj: any, options: { maxLength: number; showInput: boolean; input?: any; compact: boolean; defaultCollapsed: boolean; toolSummary?: string; fadeLastLine?: boolean }): FormattedOutput {
  const { maxLength, showInput, input, compact, defaultCollapsed, toolSummary, fadeLastLine = false } = options;

  try {
    const jsonString = JSON.stringify(obj, null, compact ? 0 : 2);
    const lines = jsonString.split('\n');
    const shouldCollapse = jsonString.length > 1000 || lines.length > 5;

    let content = jsonString;
    if (shouldCollapse && fadeLastLine && lines.length > 3) {
      const visibleLines = lines.slice(0, 3);
      const remainingLines = lines.slice(3);
      const lastVisibleLine = visibleLines[visibleLines.length - 1];
      const otherLines = visibleLines.slice(0, -1);

      content = otherLines.join('\n') + '\n' +
        `<span style="opacity: 0.6; font-style: italic;">${lastVisibleLine}</span>\n` +
        `<span style="opacity: 0.4; font-size: 0.9em;">... ${remainingLines.length} more lines ...</span>`;
    }

    // Truncate if too long
    const truncated = content.length > maxLength
      ? content.substring(0, maxLength) + '\n...\n[Output truncated]'
      : content;

    const finalContent = showInput
      ? `Input: ${formatInput(input)}\n\nResult:\n${truncated}`
      : truncated;

    return {
      content: finalContent,
      type: 'json',
      showInput,
      collapsed: shouldCollapse && defaultCollapsed,
      summary: shouldCollapse ? `${toolSummary ? `${toolSummary} - ` : ''}JSON object (${lines.length} lines, ${Object.keys(obj).length} properties)` : toolSummary
    };
  } catch (e) {
    return { content: String(obj), type: 'text', showInput, collapsed: false };
  }
}

function formatInput(input: any): string {
  return input ? JSON.stringify(input, null, 2) : 'None';
}

// Generic tool summary generator
function createToolSummary(toolName: string, input: any): string {
  if (!input || typeof input !== 'object') return '';

  const cleanToolName = toolName.replace(/^mcp_/, '');

  // Tool-specific parameter extraction
  const toolSummaries: Record<string, (input: any) => string> = {
    'run_shell_command': (input) => input.command ? `$ ${stripRedundantCdForDisplay(input.command)}` : '',
    'WorkspaceSearch': (input) => {
      const query = input.searchQuery || '';
      const type = input.searchType || 'contentLiteral';
      return query ? `"${query}" (${type})` : '';
    },
    'InternalSearch': (input) => {
      const query = input.query || '';
      const domain = input.domain || 'ALL';
      const domainDisplay = domain !== 'ALL' ? ` in ${domain}` : '';
      return query ? `"${query}"${domainDisplay}` :
        domain !== 'ALL' ? `Search in ${domain}` : '';
    },
    'file_read': (input) => input.path ? `📄 ${input.path}${input.offset ? ` (from line ${input.offset})` : ''}` : '',
    'file_write': (input) => input.path ? (input.patch ? `✏️ ${input.path} (patch)` : `📝 ${input.path}`) : '',
    'file_list': (input) => input.path ? `📁 ${input.path}/${input.pattern ? ` (${input.pattern})` : ''}` : '📁 ./',
    'ast_get_tree': (input) => input.path ? `🌳 ${input.path}` : '🌳 project overview',
    'ast_search': (input) => input.query ? `🔍 "${input.query}"${input.node_type ? ` (${input.node_type})` : ''}` : '',
    'ast_references': (input) => input.name ? `🔗 ${input.action || 'definitions'}: ${input.name}` : '',
    'ReadInternalWebsites': (input) => {
      const inputs = input.inputs || [];
      if (inputs.length === 1) return `${inputs[0]}`;
      if (inputs.length > 1) return `${inputs.length} URLs`;
      return '';
    },
    'InternalCodeSearch': (input) => {
      const query = input.query || '';
      const searchType = input.searchType || 'code';
      return query ? `"${query}" (${searchType})` : '';
    },
    'TicketingReadActions': (input) => {
      const action = input.action || '';
      if (action === 'search-tickets' && input.input?.fullText) {
        return `${action}: "${input.input.fullText}"`;
      }
      if (action === 'get-ticket' && input.input?.ticketId) {
        return `${action}: ${input.input.ticketId}`;
      }
      return action;
    },
    'TaskeiListTasks': (input) => {
      const filters: string[] = [];
      if (input.name?.value) filters.push(`name: "${input.name.value}"`);
      if (input.assignee) filters.push(`assignee: ${input.assignee}`);
      if (input.status) filters.push(`status: ${input.status}`);
      return filters.length ? filters.join(', ') : 'list tasks';
    }
  };

  // Try tool-specific summary first
  const specificSummary = toolSummaries[cleanToolName];
  if (specificSummary) {
    const summary = specificSummary(input);
    if (summary) return summary;
  }

  // Generic fallback: extract most likely meaningful parameters
  const meaningfulParams = [
    'query', 'searchQuery', 'command', 'action', 'name', 'id', 'taskId', 'ticketId',
    'pipelineName', 'environmentName', 'deploymentId', 'resourceName', 'username',
    'teamName', 'groupName', 'roomId', 'conversationId'
  ];

  // Find the first meaningful parameter with a value
  for (const param of meaningfulParams) {
    if (input[param] && typeof input[param] === 'string') {
      return `${param}: ${input[param]}`;
    }
  }

  // If no meaningful params found, try to create a summary from available keys
  const keys = Object.keys(input).slice(0, 3);
  if (keys.length > 0) {
    return keys.join(', ');
  }

  return '';
}
