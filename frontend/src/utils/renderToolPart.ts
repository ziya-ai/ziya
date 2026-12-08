/**
 * Tool parts: the saved form of a tool call inside an assistant message, and
 * the one function that turns a part into the markdown the chat renders.
 *
 * design/conversation-single-writer.md, "save facts, render at display
 * time".  The server will save an assistant turn as `parts` (text segments
 * and tool calls, as they happened) instead of the browser's rendering of
 * them.  To keep the streaming experience identical, the live stream and the
 * saved-message renderer must produce the same string for the same tool
 * call.  They do so by construction: the live `tool_display` handler in
 * chatApi.ts builds a ToolPart from the event and calls renderToolPart, and
 * the saved renderer calls renderToolPart on the stored part.
 *
 * Extracted verbatim from chatApi.ts's tool_display handler (2026-09-25).
 * The splice that replaces the TOOL_MARKER placeholder stays in chatApi.ts:
 * it is a live-stream concern, and a saved part has no placeholder.
 */
import { formatMCPOutput, stripRedundantCdForDisplay } from './mcpFormatter';
import { MEMBER_PREFIX } from './toolGroupDisplay';

/** A text segment of an assistant turn, in emission order. */
export interface TextPart {
  type: 'text';
  text: string;
}

/** One tool call: everything the server knew when it ran it. */
export interface ToolPart {
  type: 'tool';
  toolId: string;
  /** As the server named it (the renderer normalizes the `mcp_` prefix). */
  toolName: string;
  /** Raw result text, before any display formatting or truncation. */
  result: unknown;
  /** Arguments as sent on the tool_start event. */
  startArgs?: Record<string, any>;
  /** Header as sent on the tool_start event. */
  startHeader?: string;
  /** Arguments echoed on the tool_display event, when present. */
  args?: Record<string, any>;
  /** Header echoed on the tool_display event, when present. */
  displayHeader?: string;
  verified?: boolean;
  verificationError?: string;
  /** Backend syntax hint for highlighting the result body. */
  syntax?: string;
  /** Base64 data URI for an inline rendered image (diagram_render). */
  imageData?: string;
  /** An image saved on the server and shown by URL (app/utils/image_store.py). */
  imageRef?: { id: string; url: string };
  /** Server-issued receipt, kept independently of output formatting. */
  retainedResult?: { handle: string; total_chars: number; sha256: string; notice: string };
}

export type MessagePart = TextPart | ToolPart;

/** How a turn ended, as recorded by the server. */
export type TurnStatus =
  | 'streaming' | 'complete' | 'stopped' | 'superseded' | 'error' | 'interrupted';

/** Build the part the live stream is about to render, from a tool_display
 *  event and the tool_start facts chatApi keeps in toolInputsMap. */
export function toolPartFromEvent(
  event: any,
  toolInputsMap: { get(key: string): any },
): ToolPart {
  return {
    type: 'tool',
    toolId: event.tool_id,
    toolName: event.tool_name,
    result: event.result,
    startArgs: toolInputsMap.get(event.tool_id),
    startHeader: toolInputsMap.get(`${event.tool_id}_header`),
    args: event.args,
    displayHeader: event.display_header,
    verified: event.verified === true,
    verificationError: event.verification_error,
    syntax: event.syntax,
    imageData: event.image_data,
    imageRef: event.image_ref,
    retainedResult: event.retained_result,
  };
}

/** The only URL shape accepted for a referenced image: it goes into an
 *  attribute of the message text. */
const IMAGE_REF_URL = /^\/api\/chat-images\/[A-Za-z0-9_-]+\/img-[0-9a-f]{16}\?size=view$/;

export function imageRefUrl(ref: unknown): string | undefined {
  const url = (ref as { url?: unknown } | null | undefined)?.url;
  return typeof url === 'string' && IMAGE_REF_URL.test(url) ? url : undefined;
}

/** First line of a show_document body (app/utils/show_document.py). */
export const DOCUMENT_CAPTION_PREFIX = '<!-- ziya:show_document ';

export interface DocumentCaption {
  fields: Record<string, string>;
  /** The markdown after the caption line. */
  body: string;
}

/**
 * Undo MarkdownRenderer's escapeNestedBacktickFences on a show_document body.
 *
 * The body travels inside the four-backtick tool fence, so the outer pass
 * rewrites the leading backtick run of every line in it to HTML entities
 * (ampersand, "#96;").
 * Those lines are the document's own fences (```mermaid, ```vega-lite, code),
 * and left escaped they render as literal text.  Only a column-0 run of three
 * or more entities is decoded: that is exactly what the pass writes.
 *
 * The entity is assembled at runtime rather than written literally: the
 * diff/apply path decodes HTML entities, which once turned this function
 * into a backtick-to-backtick no-op.
 */
const BACKTICK_ENTITY = '&' + '#96;';
const LEADING_ENTITY_RUN = new RegExp(`^(?:${BACKTICK_ENTITY}){3,}`, 'gm');

export function unescapeNestedFenceEntities(text: string): string {
  if (!text.includes(BACKTICK_ENTITY)) return text;
  return text.replace(LEADING_ENTITY_RUN, (m) => '`'.repeat(m.length / BACKTICK_ENTITY.length));
}

/** Split a show_document body into its caption fields and markdown. */
export function parseDocumentCaption(content: string): DocumentCaption {
  if (!content.startsWith(DOCUMENT_CAPTION_PREFIX)) return { fields: {}, body: content };
  const nl = content.indexOf('\n');
  const line = nl === -1 ? content : content.slice(0, nl);
  const fields: Record<string, string> = {};
  for (const m of line.matchAll(/(\w+)="([^"]*)"/g)) fields[m[1]] = m[2];
  return { fields, body: nl === -1 ? '' : unescapeNestedFenceEntities(content.slice(nl + 1)) };
}

export interface RenderedToolPart {
  /** The markdown block for this tool call, including leading/trailing newlines. */
  display: string;
  /** Normalized (`mcp_`-prefixed) tool name, used to locate the live placeholder. */
  toolName: string;
  /** Final header text, used to locate a legacy placeholder. */
  displayHeader: string;
  isShellCommandTool: boolean;
}

/**
 * Render one tool part.
 *
 * `contentSoFar` is the message text this block is being added to.  Only its
 * ending is read: the block starts with one or two newlines depending on
 * whether the text already ends in a blank line.
 */
export function renderToolPart(part: ToolPart, contentSoFar: string): RenderedToolPart {
  const isVerified = part.verified === true;
  const verificationError = part.verificationError;
  let toolName = part.toolName;
  const storedInput = part.startArgs;
  const storedHeader = part.startHeader;

  // Normalize tool name
  if (!toolName.startsWith('mcp_')) {
    toolName = `mcp_${toolName}`;
  }
  toolName = toolName.replace(/^mcp_mcp_/, 'mcp_');

  const actualToolName = toolName.replace('mcp_', '');
  const isShellCommandTool = actualToolName === 'run_shell_command';

  // Build display header with proper fallback chain
  let displayHeader = storedHeader;
  if (!displayHeader) {
    displayHeader = part.displayHeader;
  }
  if (!displayHeader) {
    displayHeader = toolName.replace('mcp_', '').replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase());
  }

  // Enhance shell command headers with the actual command.  The rebuilt
  // header keeps the ⫽ parallel-group mark the start block carried, so a
  // member still reads as one when its result replaces the placeholder.
  if (isShellCommandTool && storedInput?.command) {
    const displayCommand = stripRedundantCdForDisplay(storedInput.command);
    const cmdPreview = displayCommand.length > 50
      ? displayCommand.substring(0, 47) + '...'
      : displayCommand;
    const mark = storedHeader && storedHeader.startsWith(MEMBER_PREFIX) ? MEMBER_PREFIX : '';
    displayHeader = `${mark}Shell: ${cmdPreview}`;
  }

  // Sanitize shell headers after all header logic: newlines in the header
  // break HTML comments and regex matching.
  if (isShellCommandTool && displayHeader) {
    displayHeader = displayHeader
      .replace(/\n/g, ' ')
      .replace(/\s+/g, ' ')
      // A backtick in the header lands in the ````tool:…|<header>|syntax
      // fence info string, which CommonMark (and our fenceScanner /
      // marked.js) reject as an opener — inverting fence state so the
      // block never closes and following prose is absorbed into it.
      .replace(/`/g, "'")
      .trim();
  }

  // Non-shell tools reach the same fence info string, so a backtick in ANY
  // tool's header poisons it identically.
  if (displayHeader) {
    displayHeader = displayHeader.replace(/`/g, "'");
  }

  // show_document: the body is the document the user asked to see.  It must
  // not go through formatMCPOutput, which collapses and truncates at 10,000
  // characters, nor through the JSON parse below (a JSON file would become
  // an object).  The server already made it safe inside a four-backtick fence.
  if (actualToolName === 'show_document' && typeof part.result === 'string'
      && part.result.startsWith(DOCUMENT_CAPTION_PREFIX)) {
    const header = isVerified ? `🔐 ${displayHeader}` : displayHeader;
    const lead = !contentSoFar.endsWith('\n\n') ? '\n\n' : '\n';
    return {
      display: `${lead}${'`'.repeat(4)}tool:${toolName}|${header}|markdown\n${part.result}\n${'`'.repeat(4)}\n\n`,
      toolName, displayHeader: header as string, isShellCommandTool,
    };
  }

  // Keep display separate from the live model projection. Bypass JSON
  // pretty-printing, hierarchy extraction and shell-echo insertion: each can
  // change the stored page or push its receipt beyond the saved-body cap.
  if (typeof part.result === 'string' && (part.retainedResult || actualToolName === 'tool_result_read')) {
    const notice = part.retainedResult?.notice || '';
    const fullBody = notice && !part.result.startsWith(notice) ? notice + part.result : part.result;
    const suffix = '\n[Display truncated; read retained text with the receipt above.]';
    const body = part.retainedResult && fullBody.length > 10000
      ? fullBody.slice(0, 10000 - suffix.length) + suffix : fullBody;
    const header = isVerified ? `🔐 ${displayHeader}` : displayHeader;
    const longest = Math.max(3, ...Array.from(body.matchAll(/^(`+)/gm), m => m[1].length));
    const fence = '`'.repeat(Math.max(4, longest + 1));
    const lead = !contentSoFar.endsWith('\n\n') ? '\n\n' : '\n';
    // The hint the server's saved copy uses (render_tool_block), so a large
    // file read keeps its highlighting.  A diff stays plain text: the diff
    // view has not been checked against the receipt line that leads the
    // body.  A reader page is a JSON envelope and is shown as it arrived.
    const syntax = part.retainedResult && part.syntax && part.syntax !== 'diff'
      ? part.syntax.split('|')[0] : 'text';
    return {
      display: `${lead}${fence}tool:${toolName}|${header}|${syntax}\n${body}\n${fence}\n\n`,
      toolName, displayHeader: header as string, isShellCommandTool,
    };
  }

  let displayContent: any = part.result;

  // Parse result if it's a JSON string to extract the actual content
  if (typeof displayContent === 'string' && (displayContent.startsWith('{') || displayContent.startsWith('['))) {
    try {
      displayContent = JSON.parse(displayContent);
    } catch (e) {
      // Keep as string if parsing fails
    }
  }

  // For shell commands, add command as first line if not present
  if (actualToolName === 'run_shell_command' && storedInput?.command
      && typeof displayContent === 'string' && !displayContent.startsWith('$ ')) {
    displayContent = `$ ${stripRedundantCdForDisplay(storedInput.command)}\n${displayContent}`;
  }

  // Lock icon only when the backend verified the tool response signature
  if (isVerified) {
    displayHeader = `🔐 ${displayHeader}`;
  }

  const inputForFormatter = part.args || storedInput;
  const imageDataUri: string | undefined = imageRefUrl(part.imageRef) ?? part.imageData;

  const formatted = formatMCPOutput(toolName, displayContent, inputForFormatter, {
    showInput: false,
    maxLength: 10000,
    defaultCollapsed: true
  });

  let toolResultContent: string;
  let toolResultDisplay: string;
  // When the formatter produced a unified diff (file_write patch mode) the
  // body is a diff, not the file's language, so the fence says so.
  const resultSyntax = formatted.renderAs === 'diff'
    ? 'diff'
    : (part.syntax || 'text');
  const resultFence = '`'.repeat(4);
  const needsExtraNewline = !contentSoFar.endsWith('\n\n');

  if (formatted.hierarchicalResults && formatted.hierarchicalResults.length > 0) {
    // Hierarchical results travel as a JSON structure, NOT as serialized
    // markdown, so MarkdownRenderer can show them (and the lock icon).
    toolResultContent = JSON.stringify({
      _isStructuredToolResult: true,
      _verified: isVerified,
      _verificationError: verificationError,
      summary: formatted.summary || formatted.content,
      type: formatted.type,
      hierarchicalResults: formatted.hierarchicalResults,
      layout: formatted.layout
    });
    toolResultDisplay = `${needsExtraNewline ? '\n\n' : '\n'}<!-- TOOL_BLOCK_START:${toolName}|${displayHeader}|${part.toolId} -->\n${toolResultContent}\n<!-- TOOL_BLOCK_END:${toolName}|${part.toolId} -->\n\n`;
  } else {
    // Default for ALL tools: code fence with syntax hint
    toolResultContent = formatted.content;
    toolResultDisplay = `${needsExtraNewline ? '\n\n' : '\n'}` +
      `${resultFence}tool:${toolName}|${displayHeader}|${resultSyntax}\n${toolResultContent}\n${resultFence}\n\n`;
  }

  // Inline image for diagram render results.
  if (imageDataUri) {
    const imgTag = `\n\n<img src="${imageDataUri}" alt="Rendered diagram" style="max-width:100%;border-radius:8px;margin:8px 0;" />\n\n`;
    toolResultDisplay = imgTag + toolResultDisplay;
  }

  return { display: toolResultDisplay, toolName, displayHeader: displayHeader as string, isShellCommandTool };
}
