/**
 * Mermaid Enhancer
 * 
 * A generic enhancement layer for Mermaid diagrams that:
 * 1. Preprocesses diagram definitions to fix common syntax issues
 * 2. Provides error recovery mechanisms for rendering failures
 * 3. Allows for extensible preprocessing rules
 */

import { hexToRgb } from '../../utils/colorUtils';
import { contrastRatio, ensureReadableFill, CHART_DARK_BG, chartSurface } from './chartTheme';
import { escapeSequenceMessageSemicolons } from './mermaidSequenceSemicolons';
import { withUnzoomedMeasureHost } from '../../utils/uiScale';
import { flattenNestedClassGenerics } from './mermaidClassGenerics';
import { escapeClassDiagramLabelSemicolons } from './mermaidClassSemicolons';
import { collapseClassDiagramDoubleBraces, collapseErDiagramDoubleBraces } from './mermaidClassDoubleBraces';
import { escapeGanttTaskNameColons } from './mermaidGanttTaskColons';
import { escapeStateLabelText } from './mermaidStateLabelText';
import { quoteXychartAxisLabels } from './mermaidXychartAxisLabels';

// Types for preprocessors and error handlers
interface Preprocessor {
  process: (definition: string, diagramType: string) => string;
  priority: number;
  diagramTypes: string[];
  name: string;
  // Optional postcondition. `detects` describes the offending syntax shape
  // this pass exists to eliminate; capture group 1 is the region that must be
  // entity-escaped. If the shape is still present in the pass's OUTPUT, the
  // pass silently failed its own contract -- see runPostcondition.
  detects?: RegExp;
  escapes?: string[];
}

interface ErrorHandler {
  handle: (error: Error, context: ErrorContext) => boolean;
  priority: number;
  errorTypes: string[];
  name: string;
}

interface ErrorContext {
  container?: HTMLElement;
  definition: string;
  diagramType: string;
  error: Error;
}

interface PreprocessorOptions {
  name?: string;
  priority?: number;
  diagramTypes?: string[];
  detects?: RegExp;
  escapes?: string[];
}

interface ErrorHandlerOptions {
  name?: string;
  priority?: number;
  errorTypes?: string[];
}

// Registry of preprocessors that can be extended
const preprocessors: Preprocessor[] = [];

// Registry of error handlers that can be extended
const errorHandlers: ErrorHandler[] = [];

// Cache for supported diagram types
let supportedDiagramTypes: Set<string> | null = null;
let mermaidInstance: any = null;

/**
 * Dynamically detect supported diagram types from the current Mermaid instance
 * @param mermaid - The mermaid library instance
 * @returns Set of supported diagram type names
 */
export function detectSupportedDiagramTypes(mermaid: any): Set<string> {
  if (supportedDiagramTypes && mermaidInstance === mermaid) {
    console.log('🔍 TYPE-DETECTION: Using cached types:', Array.from(supportedDiagramTypes));
    return supportedDiagramTypes;
  }

  const supportedTypes = new Set<string>();

  // Don't run detection if mermaid is not properly initialized
  if (!mermaid || !mermaid.parse) {
    console.warn('Mermaid not properly initialized for type detection');
    console.warn('Mermaid object:', mermaid);
    return supportedTypes;
  }

  // Test diagram types with minimal valid syntax
  const testCases = [
    // Stable diagram types
    { type: 'flowchart', def: 'flowchart TD\n    A --> B' },
    { type: 'graph', def: 'graph TD\n    A --> B' },
    { type: 'sequenceDiagram', def: 'sequenceDiagram\n    A->>B: message' },
    { type: 'classDiagram', def: 'classDiagram\n    class A' },
    { type: 'stateDiagram', def: 'stateDiagram-v2\n    [*] --> A' },
    { type: 'erDiagram', def: 'erDiagram\n    A { int id }' },
    { type: 'journey', def: 'journey\n    title Test\n    section A\n        Task: 5: User' },
    { type: 'gantt', def: 'gantt\n    title Test\n    dateFormat YYYY-MM-DD\n    Task: 2024-01-01, 1d' },
    { type: 'pie', def: 'pie title Test\n    "A": 50\n    "B": 50' },
    { type: 'gitgraph', def: 'gitgraph\n    commit id: "Initial"' },
    { type: 'requirementDiagram', def: 'requirementDiagram\n    requirement test {\n        id: 1\n        text: test\n        risk: low\n        verifymethod: test\n    }' },
    { type: 'timeline', def: 'timeline\n    title Test\n    2024: Event' },
    { type: 'mindmap', def: 'mindmap\n    root\n        A\n        B' },
    { type: 'quadrantChart', def: 'quadrantChart\n    title Test\n    x-axis Low --> High\n    y-axis Low --> High\n    "A": [0.5, 0.5]' },

    // Beta diagram types - test both with and without -beta suffix
    { type: 'xychart', def: 'xychart-beta\n    title Test\n    x-axis [A, B]\n    y-axis Test 0 --> 10\n    line Test [1, 2]' },
    { type: 'xychart-beta', def: 'xychart-beta\n    title Test\n    x-axis [A, B]\n    y-axis Test 0 --> 10\n    line Test [1, 2]' },
    { type: 'sankey', def: 'sankey-beta\n    A,B,10' },
    { type: 'sankey-beta', def: 'sankey-beta\n    A,B,10' },
    { type: 'block', def: 'block-beta\n    A[Test]' },
    { type: 'block-beta', def: 'block-beta\n    A[Test]' },
    { type: 'packet', def: 'packet-beta\n    title Test\n    0-7: Test' },
    { type: 'packet-beta', def: 'packet-beta\n    title Test\n    0-7: Test' },
    { type: 'architecture', def: 'architecture-beta\n    service test[Test]' },
    { type: 'architecture-beta', def: 'architecture-beta\n    service test[Test]' }
  ];

  for (const testCase of testCases) {
    try {
      mermaid.parse(testCase.def);
      console.log('✅ TYPE-DETECTION: Supported:', testCase.type);
      supportedTypes.add(testCase.type);
    } catch (error) {
      // Type not supported - this is expected for beta types
      console.log('❌ TYPE-DETECTION: Not supported:', testCase.type, error instanceof Error ? error.message : String(error));
    }
  }

  supportedDiagramTypes = supportedTypes;
  mermaidInstance = mermaid;

  console.log('Detected supported diagram types:', Array.from(supportedTypes));
  return supportedTypes;
}

/**
 * Normalize diagram type name by checking for beta promotion
 * @param diagramType - The diagram type to normalize
 * @param mermaid - The mermaid library instance
 * @returns The correct diagram type name to use
 */
export function normalizeDiagramType(diagramType: string, mermaid: any): string {
  const supportedTypes = detectSupportedDiagramTypes(mermaid);

  console.log('🔍 TYPE-NORMALIZE: Normalizing type:', {
    input: diagramType,
    supportedTypes: Array.from(supportedTypes),
    hasExact: supportedTypes.has(diagramType),
    hasWithoutBeta: supportedTypes.has(diagramType.replace('-beta', ''))
  });

  // If the exact type is supported, use it
  if (supportedTypes.has(diagramType)) {
    console.log('✅ TYPE-NORMALIZE: Exact match found');
    return diagramType;
  }

  // Check for beta promotion (beta type promoted to stable)
  if (diagramType.endsWith('-beta')) {
    const stableType = diagramType.replace('-beta', '');
    if (supportedTypes.has(stableType)) {
      console.log('✅ TYPE-NORMALIZE: Beta promoted to stable:', stableType);
      return stableType;
    }
  }

  // Check for beta demotion (stable type needs beta suffix)
  if (!diagramType.endsWith('-beta')) {
    const betaType = diagramType + '-beta';
    if (supportedTypes.has(betaType)) {
      console.log('✅ TYPE-NORMALIZE: Stable needs beta suffix:', betaType);
      return betaType;
    }
  }

  // Case-insensitive fallback: find a supported type that matches ignoring case
  const lowerInput = diagramType.toLowerCase();
  for (const supported of Array.from(supportedTypes)) {
    if ((supported as string).toLowerCase() === lowerInput) {
      console.log('✅ TYPE-NORMALIZE: Case-insensitive match found:', supported);
      return supported as string;
    }
  }

  // Return original if no alternative found
  console.warn('⚠️ TYPE-NORMALIZE: No normalization found, returning original:', diagramType);
  return diagramType;
}

/**
 * Preprocess diagram definition with automatic type normalization
 * @param definition - The diagram definition
 * @param diagramType - The diagram type (will be normalized)
 * @param mermaid - The mermaid library instance
 * @returns Object with normalized type and processed definition
 */
export function preprocessWithTypeNormalization(
  definition: string,
  diagramType: string,
  mermaid: any
): { normalizedType: string; processedDefinition: string } {
  const normalizedType = normalizeDiagramType(diagramType, mermaid);

  // Update the definition if the type changed
  let processedDefinition = definition;
  if (normalizedType !== diagramType) {
    // Replace the first line if it contains the diagram type
    const lines = definition.split('\n');
    if (lines[0].trim().startsWith(diagramType)) {
      lines[0] = lines[0].replace(diagramType, normalizedType);
      processedDefinition = lines.join('\n');
    }
  }

  // Apply standard preprocessing
  processedDefinition = preprocessDefinition(processedDefinition, normalizedType);

  return {
    normalizedType,
    processedDefinition
  };
}

// Character -> HTML entity map used by the auto-repair layer. Each entity is
// assembled from two fragments rather than written as one literal, because a
// one-piece literal is exactly what got collapsed into a bare character and
// turned label-backtick-escape into a silent no-op. Splitting the '&#' from
// the numeric part makes that collapse impossible to reintroduce unnoticed.
const REPAIR_ENTITIES: Record<string, string> = {
  [String.fromCharCode(96)]: '&#' + '96;',   // backtick
  '|': '&#' + '124;',
  '#': '&#' + '35;',
};

// Names of passes that failed their declared postcondition during the most
// recent preprocessDefinition call. Exposed for tests and for diagnostics.
let postconditionViolations: string[] = [];

/** Test/diagnostic accessor: passes that failed their postcondition. */
export function __getPostconditionViolations(): string[] {
  return [...postconditionViolations];
}

/** Test/diagnostic accessor: clear the recorded violations. */
export function __resetPostconditionViolations(): void {
  postconditionViolations = [];
}

/**
 * Escape the declared characters inside capture group 1 of every match of
 * `detects`. Only the captured region is rewritten, so surrounding syntax
 * (arrows, brackets, delimiters) is left byte-identical.
 */
function autoEscapeShape(text: string, detects: RegExp, escapes: string[]): string {
  const flags = detects.flags.includes('g') ? detects.flags : detects.flags + 'g';
  const globalRe = new RegExp(detects.source, flags);

  return text.replace(globalRe, (match: string, group1: string) => {
    if (typeof group1 !== 'string' || group1.length === 0) {
      return match;
    }
    let repaired = group1;
    for (const ch of escapes) {
      const entity = REPAIR_ENTITIES[ch];
      if (!entity) {
        continue;
      }
      repaired = repaired.split(ch).join(entity);
    }
    if (repaired === group1) {
      return match;
    }
    // Splice the repaired region back in at its original offset so nothing
    // outside the capture group can be disturbed.
    const at = match.indexOf(group1);
    return match.slice(0, at) + repaired + match.slice(at + group1.length);
  });
}

/**
 * Verify a preprocessor actually eliminated the shape it declared, and repair
 * its output if it did not.
 *
 * This exists because a preprocessor can degrade into an identity function
 * while still logging success -- the failure mode that shipped in
 * label-backtick-escape, where the replacement emitted a bare backtick instead
 * of its entity. The pass ran, logged "Escaped a leading backtick run", and
 * changed nothing; the user got an empty SVG from a lexer error.
 *
 * The repair is deliberate policy, not belt-and-braces: this layer exists to
 * render whatever an LLM emits, so a broken pass must degrade to "renders,
 * with a warning in the console" rather than to an error shown to the user.
 *
 * Only the pass's own OUTPUT is examined. A shape that was never present does
 * not count as a violation, so passes are not blamed for input they never saw.
 */
function runPostcondition(
  processor: Preprocessor,
  output: string,
): string {
  const { detects, escapes, name } = processor;
  if (!detects || !escapes || escapes.length === 0) {
    return output; // Opt-in: passes without a declared contract are untouched.
  }

  const probe = new RegExp(detects.source, detects.flags.replace('g', ''));
  if (!probe.test(output)) {
    return output; // Contract satisfied.
  }

  postconditionViolations.push(name);
  console.warn(
    `⚠️ POSTCONDITION-VIOLATION: preprocessor '${name}' left the syntax it ` +
    `declares it removes (${probe}) in its output. The pass is likely a ` +
    `no-op -- check that its replacement emits HTML entities and not the ` +
    `bare characters. Auto-repairing so the diagram still renders.`,
  );

  const repaired = autoEscapeShape(output, detects, escapes);

  if (probe.test(repaired)) {
    // Repair could not clear the shape: the declared regex and the declared
    // escape set disagree. Surface it rather than pretending it was handled.
    console.error(
      `⚠️ POSTCONDITION-REPAIR-FAILED: '${name}' still matches after repair. ` +
      `Its 'detects' capture group and 'escapes' set are inconsistent.`,
    );
    return output;
  }

  console.warn(`⚠️ POSTCONDITION-REPAIR: '${name}' output repaired successfully.`);
  return repaired;
}

/**
 * Chain-exit invariants: properties the FINAL definition must hold, checked
 * after every preprocessor has run and immediately before the lexer sees it.
 *
 * This is a different guarantee from runPostcondition, and the difference is
 * the reason it exists. runPostcondition asks one pass about its OWN output,
 * so it cannot see a shape REINTRODUCED downstream: label-backtick-escape runs
 * at priority 730 and correctly emits its entity, but ~20 label passes run
 * after it. If any of them ever unescapes those entities, or truncates a label
 * so a bare backtick run ends up opening it, every per-pass contract still
 * reports clean and the lexer error returns with nothing in the logs pointing
 * at the cause.
 *
 * Invariants are deliberately few and narrow. Each one describes a shape that
 * is known to abort the mermaid lexer, verified against real mermaid 11 rather
 * than inferred, and each carries the character set that makes it safe. A
 * guard that mutates a working diagram is worse than no guard at all, so the
 * bar for adding one is "this shape is a hard lexer error", not "this looks
 * suspicious".
 */
interface ChainExitInvariant {
  name: string;
  detects: RegExp;
  escapes: string[];
  diagramTypes: string[];
}

const CHAIN_EXIT_INVARIANTS: ChainExitInvariant[] = [
  {
    // A 2+ backtick run OPENING a label aborts the lexer. A single backtick is
    // mermaid's markdown-string mode and must survive, hence {2,}; a run later
    // in the same label parses fine, hence the anchoring quote.
    name: 'no-label-opening-backtick-run',
    detects: new RegExp('"(`{2,})'),
    escapes: [String.fromCharCode(96)],
    diagramTypes: ['*'],
  },
  {
    // A literal pipe inside a quoted edge label closes the label early. Group
    // 1 is the label contents, and only matches when a pipe is actually there.
    name: 'no-pipe-inside-quoted-edge-label',
    detects: /(?:==>|-->|-\.->|--[xo]>|---|->>|-->>)\|"([^"]*\|[^"]*)"\|/,
    escapes: ['|'],
    diagramTypes: ['flowchart', 'graph'],
  },
];

// Invariants violated during the most recent preprocessDefinition call.
let chainExitViolations: string[] = [];

/** Test/diagnostic accessor: invariants violated at the chain exit. */
export function __getChainExitViolations(): string[] {
  return [...chainExitViolations];
}

/** Test/diagnostic accessor: clear the recorded chain-exit violations. */
export function __resetChainExitViolations(): void {
  chainExitViolations = [];
}

/**
 * Enforce the chain-exit invariants on the fully-processed definition.
 *
 * A violation here means the preprocessor chain as a whole failed, regardless
 * of every individual pass reporting success. The response is the same policy
 * as the per-pass repair: warn loudly, then fix it, because this layer exists
 * to render whatever an LLM emits rather than to show the user a parse error.
 */
function enforceChainExitInvariants(
  definition: string,
  diagramType: string,
): string {
  let out = definition;
  const lowerType = (diagramType || '').toLowerCase();

  for (const inv of CHAIN_EXIT_INVARIANTS) {
    const applies = inv.diagramTypes.includes('*') ||
      inv.diagramTypes.some(t => t.toLowerCase() === lowerType);
    if (!applies) {
      continue;
    }

    const probe = new RegExp(inv.detects.source, inv.detects.flags.replace('g', ''));
    if (!probe.test(out)) {
      continue; // Invariant holds.
    }

    chainExitViolations.push(inv.name);
    console.warn(
      `⚠️ CHAIN-EXIT-VIOLATION: invariant '${inv.name}' does not hold on the ` +
      `final definition. Some pass reintroduced syntax that aborts the mermaid ` +
      `lexer AFTER the pass that removes it had already run -- per-pass ` +
      `postconditions cannot see this. Auto-repairing so the diagram renders.`,
    );

    const repaired = autoEscapeShape(out, inv.detects, inv.escapes);

    if (probe.test(repaired)) {
      console.error(
        `⚠️ CHAIN-EXIT-REPAIR-FAILED: '${inv.name}' still matches after repair. ` +
        `Its 'detects' capture group and 'escapes' set are inconsistent. ` +
        `Passing the definition through unmodified.`,
      );
      continue;
    }

    console.warn(`⚠️ CHAIN-EXIT-REPAIR: '${inv.name}' repaired successfully.`);
    out = repaired;
  }

  return out;
}

/**
 * Register a preprocessor function
 * @param fn - Function that takes diagram text and returns processed text
 * @param options - Options including priority and diagram types to target
 */
export function registerPreprocessor(
  fn: (definition: string, diagramType: string) => string,
  options: PreprocessorOptions = {}
): () => void {
  const processor: Preprocessor = {
    process: fn,
    priority: options.priority || 10,
    diagramTypes: options.diagramTypes || ['*'], // '*' means all diagram types
    name: options.name || `preprocessor-${preprocessors.length}`,
    detects: options.detects,
    escapes: options.escapes
  };

  preprocessors.push(processor);
  // Sort by priority (higher numbers run first)
  preprocessors.sort((a, b) => b.priority - a.priority);

  return () => {
    // Return function to unregister this preprocessor
    const index = preprocessors.findIndex(p => p === processor);
    if (index !== -1) {
      preprocessors.splice(index, 1);
    }
  };
}

/**
 * Register an error handler function
 * @param fn - Function that takes error and context and returns boolean (true if handled)
 * @param options - Options including priority and error types to target
 */
export function registerErrorHandler(
  fn: (error: Error, context: ErrorContext) => boolean,
  options: ErrorHandlerOptions = {}
): () => void {
  const handler: ErrorHandler = {
    handle: fn,
    priority: options.priority || 10,
    errorTypes: options.errorTypes || ['*'], // '*' means all error types
    name: options.name || `error-handler-${errorHandlers.length}`
  };

  errorHandlers.push(handler);
  // Sort by priority (higher numbers run first)
  errorHandlers.sort((a, b) => b.priority - a.priority);

  return () => {
    // Return function to unregister this handler
    const index = errorHandlers.findIndex(h => h === handler);
    if (index !== -1) {
      errorHandlers.splice(index, 1);
    }
  };
}

/**
 * Process a diagram definition through all applicable preprocessors
 * @param definition - The original diagram definition
 * @param diagramType - The type of diagram (e.g., 'sequence', 'state')
 * @returns - The processed definition
 */
export function preprocessDefinition(definition: string, diagramType?: string, mermaid?: any): string {
  let processedDef = definition;

  // Extract diagram type if not provided
  if (!diagramType) {
    const lines = definition.trim().split('\n');
    let typeLine = '';
    for (const line of lines) {
      const trimmed = line.trim();
      // Skip empty lines, comments, and %%{init:...}%% directives
      if (!trimmed || trimmed.startsWith('%%')) {
        continue;
      }
      typeLine = trimmed;
      break;
    }
    diagramType = typeLine.replace(/^(\w+).*$/, '$1');
  }

  // Normalize diagram type if mermaid instance is available
  let normalizedType = diagramType;
  if (mermaid) {
    normalizedType = normalizeDiagramType(diagramType, mermaid);

    // Update the definition if the type changed
    if (normalizedType !== diagramType) {
      const lines = processedDef.split('\n');
      if (lines[0].trim().startsWith(diagramType)) {
        lines[0] = lines[0].replace(diagramType, normalizedType);
        processedDef = lines.join('\n');
      }
    }
  }

  // Apply each preprocessor in order
  postconditionViolations = [];
  chainExitViolations = [];
  for (const processor of preprocessors) {
    const lowerType = normalizedType.toLowerCase();
    if (processor.diagramTypes.includes('*') || processor.diagramTypes.some(t => t.toLowerCase() === lowerType)) {
      try {
        const before = processedDef.substring(0, 100);
        const result = processor.process(processedDef, normalizedType);
        if (result) {
          const after = result.substring(0, 100);
          if (before !== after && (before.includes('Root["') || after.includes('Root["'))) {
            console.log(`🔍 PROCESSOR ${processor.name} (priority ${processor.priority}) changed Root node:`);
            console.log('  Before:', before.match(/Root\[[^\]]*\]/)?.[0] || 'not found');
            console.log('  After:', after.match(/Root\[[^\]]*\]/)?.[0] || 'not found');
          }
          if (before !== after && (after.includes('graph -->') || after.includes('TB -->'))) {
            console.error(`🔥 CORRUPTION DETECTED by ${processor.name}!`);
            console.error('Before:', before);
            console.error('After:', after);
          }
          processedDef = runPostcondition(processor, result);
        }
      } catch (error) {
        console.warn(`Preprocessor ${processor.name} failed:`, error);
        // A thrown pass cannot have removed anything, so the shape it declares
        // may still be present. Repair rather than let it reach the lexer.
        processedDef = runPostcondition(processor, processedDef);
      }
    }
  }

  // Final gate. Everything above is per-pass; this is the only check that sees
  // what the lexer will actually receive, so it is the only place a shape
  // reintroduced by a later pass can be caught.
  return enforceChainExitInvariants(processedDef, normalizedType);
}

/**
 * Handle rendering errors by passing through registered error handlers
 * @param error - The error that occurred
 * @param context - Context including diagram definition, type, and container
 * @returns - True if the error was handled, false otherwise
 */
export function handleRenderError(error: Error, context: ErrorContext): boolean {
  const errorType = error.name || 'Error';
  let handled = false;

  // Try each handler in order until one handles the error
  for (const handler of errorHandlers) {
    if (handler.errorTypes.includes('*') || handler.errorTypes.includes(errorType)) {
      try {
        if (handler.handle(error, context)) {
          handled = true;
          break;
        }
      } catch (handlerError) {
        console.warn(`Error handler ${handler.name} failed:`, handlerError);
      }
    }
  }
  return handled;
}

/**
 * G-09 / D-037 helper: repair near-miss JSON so mermaid's strict `%%{init}%%`
 * directive parser accepts it. Handles the classic model slips:
 *   - a trailing comma before `}` / `]`
 *   - bare (unquoted) object keys        -> `theme:`      => `"theme":`
 *   - single-quoted strings              -> `'base'`      => `"base"`
 *   - curly/smart quotes (G-20 / D-022)  -> `‘theme’`     => `"theme"`
 * Returns compact strict JSON, or `null` when the body still cannot be parsed
 * after the lenient rewrites (callers must then leave the directive untouched
 * rather than emit something worse).
 */
export function normalizeInitDirectiveJson(text: string): string | null {
  let t = text;
  // Smart quotes first, so the single-quote pass below sees them. The unicode
  // pass (priority 490) runs after this repair (820) and is too late to help.
  t = t.replace(/[\u2018\u2019\u201A\u201B]/g, "'");
  t = t.replace(/[\u201C\u201D\u201E\u201F]/g, '"');
  // single-quoted strings -> double-quoted (escape any inner double quote)
  t = t.replace(/'([^'\\]*(?:\\.[^'\\]*)*)'/g, (_m, inner: string) =>
    '"' + inner.replace(/"/g, '\\"') + '"');
  // quote bare identifier keys that follow `{` or `,`
  t = t.replace(/([{,]\s*)([A-Za-z_$][\w$]*)(\s*:)/g, '$1"$2"$3');
  // drop trailing commas before a closing brace/bracket
  t = t.replace(/,(\s*[}\]])/g, '$1');
  try {
    return JSON.stringify(JSON.parse(t));
  } catch {
    return null;
  }
}

/**
 * Curly double quotes become straight ones only where they can act as
 * delimiters: outside a straight-quoted string (`A[“x”]` => `A["x"]`).
 * Inside a straight-quoted string they are text and are kept; a straight
 * quote there would end the string early (`got 'STR'`). Curly single
 * quotes always become `'`, which never delimits. Quote state is per line.
 */
export function straightenSmartQuotes(definition: string): string {
  return definition.split('\n').map(line => {
    let inString = false;
    let out = '';
    for (const ch of line) {
      if (ch === '"') {
        inString = !inString;
        out += ch;
      } else if (ch === '\u201C' || ch === '\u201D') {
        out += inString ? ch : '"';
      } else if (ch === '\u2018' || ch === '\u2019') {
        out += "'";
      } else {
        out += ch;
      }
    }
    return out;
  }).join('\n');
}

/**
 * G-09 / D-037: rewrite every `%%{init: {...}}%%` directive whose JSON is a
 * near-miss into strict JSON. A directive that cannot be repaired is left
 * byte-for-byte unchanged (degrade, never corrupt).
 */
export function repairInitDirectives(definition: string): string {
  return definition.replace(
    /%%\{\s*init\s*:\s*([\s\S]*?)\}%%/gi,
    (whole: string, body: string) => {
      const normalized = normalizeInitDirectiveJson(body);
      return normalized == null ? whole : `%%{init: ${normalized}}%%`;
    },
  );
}

/**
 * G-09 / D-038: convert an `rgb()`/`rgba()` colour FUNCTION to `#rrggbb`.
 * Alpha is dropped (mermaid style fills are solid and xcolor/CSS style values
 * have no reliable per-property alpha channel). Returns `null` for forms we
 * should not guess at (percentage components, or fewer than three numeric
 * components) so the caller leaves them untouched.
 */
function rgbFunctionToHex(fn: string): string | null {
  if (fn.includes('%')) return null; // don't mis-scale percentage components
  const nums = fn.match(/[\d.]+/g);
  if (!nums || nums.length < 3) return null;
  const clamp = (v: number) => Math.max(0, Math.min(255, Math.round(v)));
  const hx = (v: number) => clamp(v).toString(16).padStart(2, '0');
  const [r, g, b] = nums.slice(0, 3).map((n) => parseFloat(n));
  return `#${hx(r)}${hx(g)}${hx(b)}`;
}

/**
 * G-24 / D-173 (w4-06): convert an `hsl()`/`hsla()` colour FUNCTION to
 * `#rrggbb`. Like `rgb()/rgba()`, an `hsl(h, s%, l%)` value carries commas that
 * fracture mermaid's comma-split style grammar; unlike rgb() its saturation and
 * lightness are percentages, so it needs its own parse. Alpha is dropped (solid
 * fill). Returns `null` for anything that does not parse, so the caller leaves
 * it untouched.
 */
function hslFunctionToHex(fn: string): string | null {
  const m = fn.match(/^hsla?\(([^)]+)\)$/i);
  if (!m) return null;
  const parts = m[1].split(',').map((s) => s.trim());
  if (parts.length < 3) return null;
  const h = parseFloat(parts[0]);
  const s = parseFloat(parts[1]) / 100;
  const l = parseFloat(parts[2]) / 100;
  if ([h, s, l].some((n) => Number.isNaN(n))) return null;
  const hue = ((h % 360) + 360) % 360;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((hue / 60) % 2) - 1));
  const mm = l - c / 2;
  let r = 0, g = 0, b = 0;
  if (hue < 60) [r, g, b] = [c, x, 0];
  else if (hue < 120) [r, g, b] = [x, c, 0];
  else if (hue < 180) [r, g, b] = [0, c, x];
  else if (hue < 240) [r, g, b] = [0, x, c];
  else if (hue < 300) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  const hx = (v: number) => Math.round((v + mm) * 255).toString(16).padStart(2, '0');
  return `#${hx(r)}${hx(g)}${hx(b)}`;
}

/**
 * G-09 / D-038: on `style` / `linkStyle` / `classDef` directive lines, rewrite
 * `rgb()`/`rgba()`/`hsl()`/`hsla()` color FUNCTIONS to `#hex`. Mermaid's
 * style-property grammar splits properties on commas, so the commas INSIDE
 * `rgba(r,g,b,a)` / `hsl(h,s%,l%)` fracture the directive ("Parse error");
 * converting to a comma-free `#hex` value is the minimal repair. Named CSS
 * colors (darkorange, rebeccapurple) parse fine in mermaid and are deliberately
 * left alone, and non-directive lines (node labels, prose) are never touched.
 */
export function convertStyleColorFunctionsToHex(definition: string): string {
  return definition
    .split('\n')
    .map((line) => {
      if (!/^\s*(style|linkStyle|classDef)\b/.test(line)) return line;
      return line
        .replace(/rgba?\(\s*[0-9.\s,%]+?\s*\)/gi, (m) => rgbFunctionToHex(m) ?? m)
        // G-24 / D-173: hsl()/hsla() carry commas too — convert to comma-free #hex.
        .replace(/hsla?\(\s*[0-9.\s,%]+?\s*\)/gi, (m) => hslFunctionToHex(m) ?? m);
    })
    .join('\n');
}

/**
 * G-09 / D-158: CSS3 named colours resolved to `#rrggbb`. Full CSS named-colour
 * table (case-insensitive), so ANY named colour a model emits is resolvable —
 * not a spec-specific whitelist.
 */
const CSS_NAMED_COLORS: Record<string, string> = {
  aliceblue: '#f0f8ff', antiquewhite: '#faebd7', aqua: '#00ffff', aquamarine: '#7fffd4',
  azure: '#f0ffff', beige: '#f5f5dc', bisque: '#ffe4c4', black: '#000000',
  blanchedalmond: '#ffebcd', blue: '#0000ff', blueviolet: '#8a2be2', brown: '#a52a2a',
  burlywood: '#deb887', cadetblue: '#5f9ea0', chartreuse: '#7fff00', chocolate: '#d2691e',
  coral: '#ff7f50', cornflowerblue: '#6495ed', cornsilk: '#fff8dc', crimson: '#dc143c',
  cyan: '#00ffff', darkblue: '#00008b', darkcyan: '#008b8b', darkgoldenrod: '#b8860b',
  darkgray: '#a9a9a9', darkgrey: '#a9a9a9', darkgreen: '#006400', darkkhaki: '#bdb76b',
  darkmagenta: '#8b008b', darkolivegreen: '#556b2f', darkorange: '#ff8c00', darkorchid: '#9932cc',
  darkred: '#8b0000', darksalmon: '#e9967a', darkseagreen: '#8fbc8f', darkslateblue: '#483d8b',
  darkslategray: '#2f4f4f', darkslategrey: '#2f4f4f', darkturquoise: '#00ced1', darkviolet: '#9400d3',
  deeppink: '#ff1493', deepskyblue: '#00bfff', dimgray: '#696969', dimgrey: '#696969',
  dodgerblue: '#1e90ff', firebrick: '#b22222', floralwhite: '#fffaf0', forestgreen: '#228b22',
  fuchsia: '#ff00ff', gainsboro: '#dcdcdc', ghostwhite: '#f8f8ff', gold: '#ffd700',
  goldenrod: '#daa520', gray: '#808080', grey: '#808080', green: '#008000',
  greenyellow: '#adff2f', honeydew: '#f0fff0', hotpink: '#ff69b4', indianred: '#cd5c5c',
  indigo: '#4b0082', ivory: '#fffff0', khaki: '#f0e68c', lavender: '#e6e6fa',
  lavenderblush: '#fff0f5', lawngreen: '#7cfc00', lemonchiffon: '#fffacd', lightblue: '#add8e6',
  lightcoral: '#f08080', lightcyan: '#e0ffff', lightgoldenrodyellow: '#fafad2', lightgray: '#d3d3d3',
  lightgrey: '#d3d3d3', lightgreen: '#90ee90', lightpink: '#ffb6c1', lightsalmon: '#ffa07a',
  lightseagreen: '#20b2aa', lightskyblue: '#87cefa', lightslategray: '#778899', lightslategrey: '#778899',
  lightsteelblue: '#b0c4de', lightyellow: '#ffffe0', lime: '#00ff00', limegreen: '#32cd32',
  linen: '#faf0e6', magenta: '#ff00ff', maroon: '#800000', mediumaquamarine: '#66cdaa',
  mediumblue: '#0000cd', mediumorchid: '#ba55d3', mediumpurple: '#9370db', mediumseagreen: '#3cb371',
  mediumslateblue: '#7b68ee', mediumspringgreen: '#00fa9a', mediumturquoise: '#48d1cc',
  mediumvioletred: '#c71585', midnightblue: '#191970', mintcream: '#f5fffa', mistyrose: '#ffe4e1',
  moccasin: '#ffe4b5', navajowhite: '#ffdead', navy: '#000080', oldlace: '#fdf5e6',
  olive: '#808000', olivedrab: '#6b8e23', orange: '#ffa500', orangered: '#ff4500',
  orchid: '#da70d6', palegoldenrod: '#eee8aa', palegreen: '#98fb98', paleturquoise: '#afeeee',
  palevioletred: '#db7093', papayawhip: '#ffefd5', peachpuff: '#ffdab9', peru: '#cd853f',
  pink: '#ffc0cb', plum: '#dda0dd', powderblue: '#b0e0e6', purple: '#800080',
  rebeccapurple: '#663399', red: '#ff0000', rosybrown: '#bc8f8f', royalblue: '#4169e1',
  saddlebrown: '#8b4513', salmon: '#fa8072', sandybrown: '#f4a460', seagreen: '#2e8b57',
  seashell: '#fff5ee', sienna: '#a0522d', silver: '#c0c0c0', skyblue: '#87ceeb',
  slateblue: '#6a5acd', slategray: '#708090', slategrey: '#708090', snow: '#fffafa',
  springgreen: '#00ff7f', steelblue: '#4682b4', tan: '#d2b48c', teal: '#008080',
  thistle: '#d8bfd8', tomato: '#ff6347', turquoise: '#40e0d0', violet: '#ee82ee',
  wheat: '#f5deb3', white: '#ffffff', whitesmoke: '#f5f5f5', yellow: '#ffff00',
  yellowgreen: '#9acd32',
};

/**
 * G-09 / D-158: resolve a mermaid style colour token — `#rgb`, `#rrggbb`,
 * `rgb()`/`rgba()`, or a CSS named colour — to `{r,g,b}`. Returns `null` for
 * anything we cannot resolve exactly (theme tokens, `transparent`, percentage
 * rgb()), so the caller declines rather than guesses.
 */
export function resolveStyleColorToRgb(
  token: string,
): { r: number; g: number; b: number } | null {
  if (!token) return null;
  let t = token.trim().toLowerCase();
  if (t === 'transparent' || t === 'none' || t === 'inherit' || t === 'currentcolor') return null;
  if (CSS_NAMED_COLORS[t]) t = CSS_NAMED_COLORS[t];
  const hexM = t.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
  if (hexM) {
    let h = hexM[1];
    if (h.length === 3) h = h.split('').map((c) => c + c).join('');
    return { r: parseInt(h.slice(0, 2), 16), g: parseInt(h.slice(2, 4), 16), b: parseInt(h.slice(4, 6), 16) };
  }
  const rgbM = t.match(/^rgba?\(([^)]+)\)$/i);
  if (rgbM) {
    if (rgbM[1].includes('%')) return null; // don't mis-scale percentage components
    const nums = rgbM[1].match(/[\d.]+/g);
    if (!nums || nums.length < 3) return null;
    const c = (v: string) => Math.max(0, Math.min(255, Math.round(parseFloat(v))));
    return { r: c(nums[0]), g: c(nums[1]), b: c(nums[2]) };
  }
  return null;
}

/** WCAG relative luminance of an RGB triple. */
function relLuminance(rgb: { r: number; g: number; b: number }): number {
  const ch = (v: number) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * ch(rgb.r) + 0.7152 * ch(rgb.g) + 0.0722 * ch(rgb.b);
}

/** WCAG contrast ratio (1..21) between two RGB triples. */
export function contrastRatioRgb(
  a: { r: number; g: number; b: number },
  b: { r: number; g: number; b: number },
): number {
  const la = relLuminance(a);
  const lb = relLuminance(b);
  const hi = Math.max(la, lb);
  const lo = Math.min(la, lb);
  return (hi + 0.05) / (lo + 0.05);
}

/** Best-legible text colour (black or white) for a given fill, by contrast. */
function readableTextForFill(fill: { r: number; g: number; b: number }): string {
  const black = { r: 0, g: 0, b: 0 };
  const white = { r: 255, g: 255, b: 255 };
  return contrastRatioRgb(fill, black) >= contrastRatioRgb(fill, white) ? '#000000' : '#ffffff';
}

/**
 * G-09 / D-158: guard against a `style` / `classDef` directive whose text
 * `color:` lands on its OWN `fill:` with too little contrast (e.g.
 * `fill:whitesmoke,color:snow` = 1.05:1, `fill:#ffffff,color:#ffffff` = 1.0:1),
 * which paints an invisible label on a visible card. When BOTH the fill and the
 * text colour resolve to RGB AND their contrast is below `floor`, the text
 * colour is overridden to the black/white that reads best on the fill.
 * Theme-INDEPENDENT (the fill is author-fixed) and deliberately narrow.
 *
 * D-298 / D-159: `floor` defaults to the WCAG 4.5:1 floor for normal text, NOT
 * an arbitrary 2.0. The earlier 2.0 default let any pair in the 2.0-4.5 band
 * pass unfixed — e.g. `fill:tomato,color:white` = 2.95:1 (w4-07) and
 * `fill:hsl(120,60%,45%),color:#fff` = 2.62:1 (w4-06) — labels the headless
 * renderer flags as illegible. At 4.5 those flip to the best mono text on the
 * fill (tomato -> #000000 = 7.13:1; that green -> #000000 = 8.01:1), while a
 * pair already clearing 4.5 (lightgoldenrodyellow/black = 19.67:1) is untouched.
 * The repair maximises contrast with black/white, so raising the floor can only
 * improve legibility, never reduce it; theme-invariant because the fill is
 * author-fixed.
 */
export function remediateStyleFillTextContrast(definition: string, floor = 4.5): string {
  return definition
    .split('\n')
    .map((line) => {
      if (!/^\s*(style|classDef)\b/.test(line)) return line;
      const fillM = line.match(/(^|[,\s])fill:\s*([^,;\s]+)/i);
      const colorM = line.match(/(^|[,\s])color:\s*([^,;\s]+)/i);
      if (!fillM || !colorM) return line;
      const fillRgb = resolveStyleColorToRgb(fillM[2]);
      const textRgb = resolveStyleColorToRgb(colorM[2]);
      if (!fillRgb || !textRgb) return line;
      if (contrastRatioRgb(fillRgb, textRgb) >= floor) return line;
      const fixed = readableTextForFill(fillRgb);
      return line.replace(/((?:^|[,\s])color:\s*)[^,;\s]+/i, `$1${fixed}`);
    })
    .join('\n');
}

/**
 * G-632224 / D-295: keep node/cluster/block box borders AND edge strokes visible
 * against the theme canvas. An author `style`/`init` palette can set a box fill
 * AND its border to values that both match the page surface — w3-08
 * `style a fill:#f5f5f5,stroke:#dddddd` (1.09:1 / 1.36:1 on the light canvas)
 * and `style e fill:#1a1a1a,stroke:#000000` (1.04:1 / 1.26:1 on the dark canvas)
 * lose one box outline PER THEME — or an `%%{init}%%` palette that forces
 * `#ffffff` node fills + `#f8f8f8` lines regardless of theme (w3-13), which
 * leaves every shape/edge at 1.0-1.06:1 on the light surface. The pre-existing
 * text-contrast guards (`remediateStyleFillTextContrast`,
 * `remediateInitThemeVariableContrast`) only reconcile fill-vs-TEXT, never
 * fill/stroke-vs-CANVAS, and the whole visibility pass is skipped for any
 * definition that carries an explicit `color:` (w3-08) — so a surface-matching
 * border is never nudged.
 *
 * The repair is THEME-RESOLVED, not a hardcoded constant swap: the replacement
 * outline is chosen from the theme the renderer was given — light canvas ->
 * `#333333` (12.63:1 on #ffffff), dark canvas -> `#e6e6e6` (13.36:1 on #1e1e1e)
 * — so it always lands on the matching surface at strong contrast in BOTH
 * themes. It is applied ONLY where the shape has actually dissolved: a box only
 * when BOTH its fill and its stroke blend into the canvas below `floor`, an edge
 * only when its own stroke blends. A box/edge already visible in the current
 * theme is left byte-for-byte unchanged — which is why w3-08 box `a`
 * (light-matching) is repainted in light yet untouched in dark, and box `e`
 * (dark-matching) is repainted in dark yet untouched in light. Returns the count
 * of shapes repainted.
 */
export function ensureShapeBordersAgainstCanvas(
  svg: Element,
  isDarkMode: boolean,
  floor = 1.6,
): number {
  const canvasHex = chartSurface(isDarkMode);
  const canvasRgb = resolveStyleColorToRgb(canvasHex);
  if (!canvasRgb) return 0;
  const outline = isDarkMode ? '#e6e6e6' : '#333333';

  const readPaint = (el: Element, prop: string): string | null => {
    const styleAttr = el.getAttribute('style') || '';
    const m = styleAttr.match(new RegExp(prop + '\\s*:\\s*([^;!]+)', 'i'));
    if (m) return m[1].trim();
    const attr = el.getAttribute(prop);
    if (attr) return attr.trim();
    // Mermaid frequently applies theme fills/lines through the SVG's embedded
    // <style> rather than inline; the stylesheet is live by post-render, so
    // getComputedStyle resolves it in the real (headless) renderer.
    try {
      if (typeof window !== 'undefined' && window.getComputedStyle) {
        const c = (window.getComputedStyle(el as any) as any)[prop];
        if (c && c !== 'none') return String(c).trim();
      }
    } catch {
      /* jsdom / non-DOM: fall through */
    }
    return null;
  };

  // A paint "blends" when it is absent/none/a paint-server ref, or resolves to a
  // colour whose contrast against the canvas is below the floor. An unresolvable
  // named/theme token is treated as NOT blending (assume mermaid picked a
  // visible value) so we never repaint a shape we cannot actually measure.
  const blendsIntoCanvas = (paint: string | null, testFloor = floor): boolean => {
    if (!paint || paint === 'none' || paint.indexOf('url(') !== -1) return true;
    const rgb = resolveStyleColorToRgb(paint);
    if (!rgb) return false;
    return contrastRatioRgb(rgb, canvasRgb) < testFloor;
  };

  // A graphical stroke (edge line, arrowhead) is legible only at the WCAG
  // 1.4.11 non-text floor of 3:1 — well above the 1.6 "effectively invisible"
  // floor used to gate whether a node BORDER has fully dissolved. A pale author
  // `lineColor` such as #cccccc reads 1.6:1 on #ffffff (D-324, w3-08): visible
  // enough to survive the 1.6 gate yet far below the 3:1 a line needs to be
  // followed. Edges and markers are therefore tested against this higher floor.
  const GRAPHICAL_FLOOR = 3.0;

  // How strong a boundary the box FILL alone forms against the canvas. An
  // absent / `none` / paint-server (`url(...)`) fill, or an unresolvable token,
  // provides no boundary at all (0) and so is treated as fully dissolved.
  const fillBoundaryContrast = (paint: string | null): number => {
    if (!paint || paint === 'none' || paint.indexOf('url(') !== -1) return 0;
    const rgb = resolveStyleColorToRgb(paint);
    if (!rgb) return 0;
    return contrastRatioRgb(rgb, canvasRgb);
  };

  const forceStroke = (el: Element) => {
    // D-155 (dark thick-edge regression): only the COLOR is at fault when a
    // stroke blends into the canvas. A mermaid thick edge (`==>`) carries a
    // wider stroke-width (via its inline style, the `stroke-width` attribute,
    // or the SVG's embedded `.edge-thickness-thick` stylesheet). Unconditionally
    // rewriting stroke-width to 1.5px here flattened thick edges to thin-edge
    // weight in dark mode, destroying the deliberate graphical encoding. Read
    // the effective width (readPaint also resolves the class-based stylesheet
    // value) and PRESERVE it when it is thicker than our 1.5px visibility floor.
    const existingWidthRaw = readPaint(el, 'stroke-width');
    const parsedWidth = existingWidthRaw ? parseFloat(existingWidthRaw) : NaN;
    const widthPx = !isNaN(parsedWidth) && parsedWidth > 1.5 ? parsedWidth : 1.5;
    const styleAttr = (el.getAttribute('style') || '')
      .replace(/stroke\s*:[^;]*;?/gi, '')
      .replace(/stroke-width\s*:[^;]*;?/gi, '')
      .replace(/^;+|;+$/g, '');
    const prefix = styleAttr ? styleAttr.replace(/;?$/, ';') : '';
    el.setAttribute('style', `${prefix}stroke:${outline} !important;stroke-width:${widthPx}px !important;`);
    el.setAttribute('stroke', outline);
  };

  let fixed = 0;

  // Node / cluster / block boxes: repaint the border only when BOTH the fill and
  // the existing stroke have dissolved into the canvas (the box is invisible).
  svg
    .querySelectorAll(
      '.node rect, .node circle, .node polygon, .node path, .cluster rect, .clusters rect, .block rect, g.blocks rect, g[class*="block"] rect, rect.node-bkg',
    )
    .forEach((box) => {
      const fill = readPaint(box, 'fill');
      const stroke = readPaint(box, 'stroke');
      // Repaint the border when the author's stroke has DISSOLVED into the
      // canvas (below `floor`, effectively invisible) AND the fill does not by
      // itself form a legible boundary (< 3:1, the WCAG 1.4.11 non-text floor).
      // This is a strict superset of the old "fill AND stroke both blend" gate:
      // D-325 (chat-message w4-08/w4-09) is an author `style` box whose fill is
      // only MARGINALLY visible on the dark canvas (#0000ff = 1.9:1,
      // rebeccapurple = 1.96:1) but whose explicit border has vanished
      // (#000099 = 1.15:1) — the box then reads only from its white label. The
      // old gate skipped it because the fill technically cleared the 1.6 floor.
      // A shape mermaid drew with a normally-visible border (stroke >= floor) is
      // still left untouched, so default nodes and the previously-verified
      // w3-08 (D-295) boxes are unaffected.
      if (blendsIntoCanvas(stroke) && fillBoundaryContrast(fill) < 3.0) {
        forceStroke(box);
        fixed++;
      }
    });

  // Edge / link strokes: an edge carries no meaningful fill, so repaint when its
  // own stroke blends into the canvas.
  svg
    .querySelectorAll('.edgePath path, .flowchart-link, path.path, .edge path, .relation')
    .forEach((edge) => {
      const stroke = readPaint(edge, 'stroke');
      if (stroke !== null && blendsIntoCanvas(stroke, GRAPHICAL_FLOOR)) {
        forceStroke(edge);
        fixed++;
      }
    });

  // Arrowhead / edge markers (D-324, chat-message w3-08/w3-15, LIGHT). The
  // marker recolour baked into `applyMermaidTheme` only runs in DARK, so in
  // LIGHT an author `lineColor` that is pale — or a hollow pale arrowhead —
  // leaves the arrowheads dissolved into the canvas (#cccccc = 1.47:1,
  // #e3eef6 = 1.18:1) even after the edge bodies are repaired. Repaint any
  // marker glyph whose stroke (or, for a filled head, whose fill) blends into
  // the canvas, resolving to the theme outline. A HOLLOW marker (fill:none /
  // transparent — ER crow's-foot / cardinality outlines) keeps `fill:none` so
  // it is never flooded into a solid blob (mirrors resolveMermaidMarkerColors).
  svg
    .querySelectorAll('defs marker path, defs marker polygon, marker path, marker polygon')
    .forEach((glyph) => {
      const stroke = readPaint(glyph, 'stroke');
      const fill = readPaint(glyph, 'fill');
      const cf = (fill || '').trim().toLowerCase();
      const hollow = cf === 'none' || cf === 'transparent' || cf === '';
      const strokeBlends = stroke !== null && blendsIntoCanvas(stroke, GRAPHICAL_FLOOR);
      const fillBlends = !hollow && blendsIntoCanvas(fill, GRAPHICAL_FLOOR);
      if (!strokeBlends && !fillBlends) return;
      const styleAttr = (glyph.getAttribute('style') || '')
        .replace(/stroke\s*:[^;]*;?/gi, '')
        .replace(/fill\s*:[^;]*;?/gi, '')
        .replace(/^;+|;+$/g, '');
      const prefix = styleAttr ? styleAttr.replace(/;?$/, ';') : '';
      const fillDecl = hollow ? 'fill:none !important;' : `fill:${outline} !important;`;
      glyph.setAttribute('style', `${prefix}stroke:${outline} !important;${fillDecl}`);
      glyph.setAttribute('stroke', outline);
      if (!hollow) glyph.setAttribute('fill', outline);
      fixed++;
    });

  return fixed;
}

/**
 * D-423 (sequence w3-06): keep a `box <color> <title>` participant-group title
 * legible on its author-hardcoded box fill. Mermaid draws the box as
 * `<g><rect class="rect" fill="<box-color>"/><text class="text">Title</text></g>`
 * and gives the title NO fill that is derived from the box colour — it inherits
 * the default/theme ink. So a LIGHT box fill (`rgb(200,220,255)`) reads its
 * title fine under dark ink but drops to ~1.4:1 once the theme ink is light,
 * and a DARK box fill (`rgb(60,60,60)`) reads ~1.9:1 under dark ink — meaning
 * exactly ONE of a light+dark box pair is illegible in EACH page theme.
 *
 * Because the box fill is author-fixed (independent of the page), the correct
 * title colour is the black/white that reads best ON THAT FILL — theme-resolved
 * from the fill, not a page constant — so a single pass fixes BOTH themes:
 * light box -> #000000 (15.14:1), dark box -> #ffffff (11.03:1). Fires only when
 * the fill resolves to a solid RGB AND the title's current colour reads below
 * `floor` on it; a box whose title already clears 4.5:1 (or whose fill is
 * transparent/theme-token/unresolvable) is left byte-for-byte unchanged.
 * Returns the count of titles recoloured.
 */
export function ensureSequenceBoxTitleContrast(svg: Element, floor = 4.5): number {
  let fixed = 0;

  const readFill = (el: Element): string | null => {
    const styleAttr = el.getAttribute('style') || '';
    const m = styleAttr.match(/fill\s*:\s*([^;!]+)/i);
    if (m) return m[1].trim();
    const attr = el.getAttribute('fill');
    if (attr) return attr.trim();
    try {
      if (typeof window !== 'undefined' && window.getComputedStyle) {
        const c = (window.getComputedStyle(el as any) as any).fill;
        if (c && c !== 'none') return String(c).trim();
      }
    } catch {
      /* jsdom / non-DOM: fall through */
    }
    return null;
  };

  // A sequence box title is `<text class="text">` sitting inside the same <g>
  // as the box background `<rect class="rect">`. (Other sequence labels carry
  // distinct classes — messageText / labelText / loopText / noteText / actor —
  // so a bare class="text" only matches box titles.)
  svg.querySelectorAll('text.text').forEach((title) => {
    const parent = title.parentElement || (title as any).parentNode;
    if (!parent || typeof (parent as Element).querySelector !== 'function') return;
    const rect = (parent as Element).querySelector('rect.rect') || (parent as Element).querySelector('rect');
    if (!rect) return;
    const fillRgb = resolveStyleColorToRgb(readFill(rect) || '');
    if (!fillRgb) return; // transparent / theme-token / unresolvable: leave alone

    // Current title ink: inline/attr/computed, else the SVG default (black).
    const curRaw = readFill(title) ||
      readFill(title.querySelector('tspan') || title);
    const curRgb = resolveStyleColorToRgb(curRaw || '') || { r: 0, g: 0, b: 0 };
    if (contrastRatioRgb(curRgb, fillRgb) >= floor) return; // already legible

    const best = readableTextForFill(fillRgb);
    const prior = (title.getAttribute('style') || '')
      .replace(/fill\s*:[^;]*;?/gi, '')
      .replace(/^;+|;+$/g, '');
    const prefix = prior ? prior.replace(/;?$/, ';') : '';
    title.setAttribute('style', `${prefix}fill:${best} !important;`);
    title.setAttribute('fill', best);
    title.querySelectorAll('tspan').forEach((ts) => {
      const tprior = (ts.getAttribute('style') || '')
        .replace(/fill\s*:[^;]*;?/gi, '')
        .replace(/^;+|;+$/g, '');
      const tprefix = tprior ? tprior.replace(/;?$/, ';') : '';
      ts.setAttribute('style', `${tprefix}fill:${best} !important;`);
      ts.setAttribute('fill', best);
    });
    fixed++;
  });

  return fixed;
}

/**
 * G-24 / D-172: strip a leading/trailing markdown code fence around a mermaid
 * definition. A model constantly emits its diagram wrapped in
 * ```` ```mermaid … ``` ```` (or a bare ```` ``` ````); the fence lines are not
 * valid mermaid, so the diagram-type sniffer reads the fence as the type and
 * the fence bytes reach the parser, which aborts and burns the full 30s render
 * timeout with an empty DOM. Removing the outermost fence recovers the diagram.
 */
export function stripMermaidCodeFence(definition: string): string {
  if (!definition) return definition;
  const leading = definition.match(/^\s*/)?.[0] ?? '';
  let text = definition.slice(leading.length);
  const open = text.match(/^(?:`{3,}|~{3,})[ \t]*[A-Za-z0-9_+-]*[ \t]*\r?\n/);
  if (!open) return definition;
  text = text.slice(open[0].length);
  text = text.replace(/\r?\n[ \t]*(?:`{3,}|~{3,})[ \t]*\s*$/, '');
  return text;
}

/**
 * G-24 / D-173 (w4-04): quote a flowchart rectangle label `id[…]` whose text
 * contains an unescaped parenthesis (the classic mermaid parse-killer that
 * hangs the render because `(` opens a node-shape token). Deliberately narrow:
 * only `<id>[ … ]` rectangles are matched; the `(?!\[|\()` guard skips
 * subroutine `[[ ]]` and cylinder `[( )]` shapes; only labels that actually
 * contain a paren are rewritten; an already-quoted label is left unchanged.
 */
export function quoteBracketLabelsWithParens(definition: string): string {
  return definition
    .split('\n')
    .map((line) => {
      if (/^\s*(style|classDef|linkStyle|class|click|subgraph)\b/.test(line)) return line;
      return line.replace(
        /([A-Za-z0-9_]+)\[(?!\[|\()([^\]\n]*)\]/g,
        (match, id: string, content: string) => {
          if (!/[()]/.test(content)) return match;          // no parens: leave alone
          // Already quoted: idempotent. Only the OPENING quote is required.
          // The content group stops at the first ']', so a quoted label that
          // itself contains ']' -- e.g. ac["get() -> ['bedrock']"] -- is
          // captured TRUNCATED: it starts with a quote but does not end with
          // one. Requiring a closing quote therefore failed to recognise that
          // label as author-quoted; this pass then escaped the author's own
          // opening quote into #quot; and closed the label early, emitting
          // ac["#quot;get() -> ['bedrock'"]"], which mermaid rejects with
          // "got 'STR'" and returns an empty SVG. The quote-consolidator pass
          // below hit the same truncation and was already changed to test only
          // the opening quote; this pass was missed.
          if (/^\s*"/.test(content)) return match;
          const escaped = content.replace(/"/g, '#quot;');
          return `${id}["${escaped}"]`;
        },
      );
    })
    .join('\n');
}

/**
 * Quote a flowchart decision-diamond label `id{…}` whose unquoted text holds
 * characters the lexer treats as shape or token syntax. A `(` inside `{…}`
 * opens a new shape (`got 'PS'`); `[`, `]`, `|`, `<` and `>` break it
 * similarly. Models emit `B{fn() >= max?}` constantly.
 *
 * Narrow on purpose: only `id{…}` (not `{{hexagon}}`), only when a risky
 * character is present (a bare `<br/>` is legal and left alone), never inside
 * an already-quoted label, never on directive/style lines.
 */
export function quoteDiamondLabelsWithSpecials(definition: string): string {
  return definition
    .split('\n')
    .map((line) => {
      if (/^\s*(%%|style|classDef|linkStyle|class|click|subgraph)/.test(line)) return line;
      return line.replace(
        /([A-Za-z0-9_]+)\{(?!\{)([^{}\n]*)\}/g,
        (match: string, id: string, content: string, offset: number) => {
          // Inside an author-quoted label (odd number of quotes before it).
          if ((line.slice(0, offset).match(/"/g) || []).length % 2 === 1) return match;
          if (/^\s*"/.test(content)) return match;            // already quoted
          const probe = content.replace(/<br\s*\/?>/gi, ' ');
          if (!/[()\[\]|<>]/.test(probe)) return match;       // nothing risky
          return `${id}{"${content.replace(/"/g, '#quot;')}"}`;
        },
      );
    })
    .join('\n');
}

/**
 * G-24 / D-040 (chat-message w4-10): drop a `primaryColor: transparent`/`none`
 * from a `%%{init}%%` themeVariables block. Otherwise mermaid's base theme
 * derives a near-white node label over a see-through fill (ghost text ~1.1:1 on
 * the light surface). Dropping it restores mermaid's default contrast-matched
 * fill (#ECECFF) + derived dark text (~#333333 = 10.8:1 on the node), legible on
 * BOTH themes because the label then sits on a real fill, not the page surface.
 * Unknown tokens (e.g. `nodeBackground`) are left for mermaid to ignore.
 */
export function sanitizeInitTransparentPrimaryColor(definition: string): string {
  return definition.replace(
    /(%%\{\s*init\s*:\s*)([\s\S]*?)(\}%%)/gi,
    (whole: string, head: string, body: string, tail: string) => {
      const normalized = normalizeInitDirectiveJson(body);
      if (normalized == null) return whole;
      let obj: any;
      try {
        obj = JSON.parse(normalized);
      } catch {
        return whole;
      }
      const tv = obj?.themeVariables;
      if (!tv || typeof tv !== 'object') return whole;
      const pc = typeof tv.primaryColor === 'string' ? tv.primaryColor.trim().toLowerCase() : '';
      if (pc !== 'transparent' && pc !== 'none' && pc !== '') return whole;
      delete tv.primaryColor;
      return `${head}${JSON.stringify(obj)}${tail}`;
    },
  );
}

/**
 * G-76 / D-032 (chat-message w3-15): guard an author `%%{init}%%` themeVariables
 * palette whose `primaryTextColor` lands on its own `primaryColor` node fill
 * with too little contrast (the custom pale ramp `#9fc7e0` text on `#eef6fb`
 * fill = 1.64:1 — invisible on the node in BOTH themes because the node fill is
 * author-fixed regardless of the page surface). When BOTH `primaryColor` and
 * `primaryTextColor` resolve to RGB AND their contrast is below `floor`, the
 * text colour is overridden to the black/white that reads best on the fill.
 *
 * Theme-INDEPENDENT (the fill is author-supplied, not derived from the page) and
 * deliberately narrow: a per-page palette whose text already reads on its fill —
 * a light-tuned `#333333` on `#fafafa` (12.1:1) or a dark-tuned `#eeeeee` on
 * `#1a1a1a` (15.0:1) — is returned byte-for-byte unchanged, so a legible
 * author choice is never overridden; only a genuinely illegible node label is
 * repaired. Mirrors `remediateStyleFillTextContrast` for the init-directive path.
 * Runs after the init JSON normalizer so the directive body is already strict.
 */
export function remediateInitThemeVariableContrast(
  definition: string,
  floor = 2.0,
): string {
  return definition.replace(
    /(%%\{\s*init\s*:\s*)([\s\S]*?)(\}%%)/gi,
    (whole: string, head: string, body: string, tail: string) => {
      const normalized = normalizeInitDirectiveJson(body);
      if (normalized == null) return whole;
      let obj: any;
      try {
        obj = JSON.parse(normalized);
      } catch {
        return whole;
      }
      const tv = obj?.themeVariables;
      if (!tv || typeof tv !== 'object') return whole;
      const fillRgb = resolveStyleColorToRgb(
        typeof tv.primaryColor === 'string' ? tv.primaryColor : '',
      );
      const textRgb = resolveStyleColorToRgb(
        typeof tv.primaryTextColor === 'string' ? tv.primaryTextColor : '',
      );
      if (!fillRgb || !textRgb) return whole;
      if (contrastRatioRgb(fillRgb, textRgb) >= floor) return whole;
      tv.primaryTextColor = readableTextForFill(fillRgb);
      return `${head}${JSON.stringify(obj)}${tail}`;
    },
  );
}

/**
 * G-59 / D-174 (w4-11): balance unclosed `subgraph … end` pairs in a flowchart.
 * A model frequently drops one trailing `end` for a nested subgraph
 * (`subgraph Outer` / `subgraph Inner` / `end` — one `end` short), and mermaid
 * then hangs the render for the full 30s timeout with zero SVG rather than
 * reporting the imbalance. Closing the gap is pure counting: `end` is a keyword
 * that must sit on its own line, so we count `^subgraph` opens vs `^end$`
 * closes. Each missing `end` is inserted where its subgraph's body dedents
 * (D-426, below), falling back to the tail when the body never dedents. Only
 * ever ADDS `end`s when opens > closes; a balanced or over-closed definition is
 * returned unchanged so a correct diagram is never touched.
 */
export function balanceSubgraphEnds(definition: string): string {
  if (!definition) return definition;
  const rawLines = definition.split('\n');
  let opens = 0;
  let closes = 0;
  for (const raw of rawLines) {
    const t = raw.trim();
    if (/^subgraph\b/i.test(t)) opens++;
    else if (/^end$/i.test(t)) closes++;
  }
  if (opens <= closes) return definition;
  let missing = opens - closes;

  // D-426 (w4-11): place each missing `end` at the point where its subgraph's
  // body actually ENDS — the first later line whose indentation dedents to <=
  // the subgraph header's — instead of blindly appending at EOF. Appending at
  // the tail closes the OUTERMOST open subgraph last, so any sibling/external
  // node authored AFTER an inner `end` (w4-11's `A --> C[Task C]` and
  // `D[Outside] --> A`, both dedented to the Outer header's column) is swallowed
  // into the outer cluster instead of staying external — the render no longer
  // hangs, but the nesting is wrong. Indentation is the author's own nesting
  // signal; a subgraph whose body never dedents (truly open to EOF) still falls
  // back to the deterministic EOF append, preserving the original recovery.
  const indentOf = (line: string): number => line.length - line.replace(/^\s*/, '').length;
  const stack: number[] = []; // indent column of each still-open subgraph header
  const out: string[] = [];
  for (const line of rawLines) {
    const t = line.trim();
    if (/^end$/i.test(t)) {
      // An explicit close pops the innermost open subgraph.
      stack.pop();
      out.push(line);
      continue;
    }
    if (t !== '') {
      const indent = indentOf(line);
      // A non-blank line that has dedented to or past an open header's column
      // marks the end of that (unclosed) subgraph's body: insert the missing
      // `end` here, at the header's indentation, before emitting this line.
      while (stack.length > 0 && missing > 0 && indent <= stack[stack.length - 1]) {
        const closeIndent = stack.pop() as number;
        out.push(' '.repeat(closeIndent) + 'end');
        missing--;
      }
    }
    if (/^subgraph\b/i.test(t)) stack.push(indentOf(line));
    out.push(line);
  }
  let result = out.join('\n');
  if (missing > 0) {
    // Bodies that never dedented: append the remaining `end`s at EOF (legacy path).
    result = result.replace(/\s+$/, '') + '\n' + Array(missing).fill('end').join('\n');
  }
  return result;
}

/**
 * G-59 / D-174 (w4-12): coerce a pie-slice VALUE to a bare number. A model
 * emits pie data as `"Label" : "42"` / `'18'` (a quoted numeric string) or with
 * a comma decimal separator (`"Archive" : 8,5`); mermaid's pie grammar wants a
 * bare number after the colon, so a quoted/comma-decimal value aborts the parse
 * and hangs the render. This strips one layer of surrounding quotes and maps a
 * `<digits>,<digits>` comma-decimal to a dot, but ONLY when the result is a
 * pure number — any non-numeric value (a title, prose, a colon in a label) is
 * left byte-for-byte unchanged, so a valid pie or a non-data line is untouched.
 */
function coercePieValue(value: string): string | null {
  let s = value.trim();
  const quoted = s.match(/^(['"])([\s\S]*)\1$/);
  if (quoted) s = quoted[2].trim();
  const commaDecimal = s.match(/^(\d+),(\d+)$/);
  if (commaDecimal) s = `${commaDecimal[1]}.${commaDecimal[2]}`;
  return /^\d+(\.\d+)?$/.test(s) ? s : null;
}

export function coercePieDataValues(definition: string): string {
  if (!definition) return definition;
  return definition
    .split('\n')
    .map((line) => {
      const m = line.match(/^(\s*)(.+?)(\s*:\s*)(.+?)\s*$/);
      if (!m) return line;
      const [, indent, label, sep, value] = m;
      const coerced = coercePieValue(value);
      if (coerced == null || coerced === value.trim()) return line;
      return `${indent}${label}${sep}${coerced}`;
    })
    .join('\n');
}

/**
 * G-59 / D-175 (w4-14): degrade a cross-dialect (sequenceDiagram) arrow that
 * leaked into a flowchart to a plain flowchart edge. A single out-of-dialect
 * token such as `-->>` (sequence async arrow) aborts mermaid's flowchart parse
 * and takes every legal edge on other lines down with it — a 30s hang with no
 * partial render. The legal flowchart arrows (`-.->`, `==>`, `--x`, `--o`,
 * `-- label -->`, `-->|retry|`) are untouched; only the double-`>>` arrowhead
 * (and the single-dash `->>`) — which flowchart has no notion of — is rewritten
 * to the single-head flowchart equivalent so the whole diagram renders.
 */
export function normalizeCrossDialectArrows(definition: string): string {
  if (!definition) return definition;
  return definition
    .split('\n')
    .map((line) => {
      if (/^\s*(subgraph|style|classDef|linkStyle|class|click|%%)/.test(line)) return line;
      let out = line;
      // Single-dash solid sequence arrow `->>` (not a flowchart arrow) -> plain
      // edge `-->`. Guarded so it never matches inside a `-->>`/`==>>` body
      // (the char immediately before `->>` must not be part of an arrow).
      out = out.replace(/(^|[^-<.=|])->>/g, '$1-->');
      // Double `>>` arrowhead on a dotted / solid / thick body -> single head.
      out = out.replace(/(-\.-|--|==)>>/g, '$1>');
      return out;
    })
    .join('\n');
}

/*
 * Initialize the Mermaid enhancer with default preprocessors and error handlers
 */
export function initMermaidEnhancer(): void {
  // Register default preprocessors

  // G-24 / D-172: strip an outer markdown code fence (```` ```mermaid … ``` ````)
  // BEFORE any type-specific pass. Highest priority so the fence never reaches
  // the diagram-type sniffer or the parser (a leaked fence hangs the render for
  // the full 30s timeout). Universal ('*') — a fence can wrap any diagram type.
  registerPreprocessor(
    (definition: string): string => stripMermaidCodeFence(definition),
    { name: 'markdown-code-fence-strip', priority: 900, diagramTypes: ['*'] },
  );

  // G-09 / D-037: repair near-miss %%{init}%% directive JSON BEFORE anything
  // else runs, so mermaid's strict directive parser applies the requested
  // palette instead of silently dropping the whole directive. Universal ('*').
  registerPreprocessor(
    (definition: string): string => repairInitDirectives(definition),
    { name: 'init-directive-json-normalizer', priority: 820, diagramTypes: ['*'] },
  );

  // G-24 / D-040: drop a `primaryColor: transparent` (or `none`) from a
  // %%{init}%% themeVariables block so mermaid's default node fill + derived
  // text apply instead of a near-white label on a see-through fill (ghost text
  // ~1.1:1 on the light surface). Runs after the JSON normalizer (820) so a
  // near-miss init body is already strict. Universal ('*').
  registerPreprocessor(
    (definition: string): string => sanitizeInitTransparentPrimaryColor(definition),
    { name: 'init-transparent-primary-color-fix', priority: 815, diagramTypes: ['*'] },
  );

  // G-76 / D-032 (chat-message w3-15): clamp an author %%{init}%% themeVariables
  // `primaryTextColor` that lands illegibly on its own `primaryColor` node fill
  // (pale-on-pale ramp #9fc7e0 on #eef6fb = 1.64:1, invisible in BOTH themes
  // because the node fill is author-fixed regardless of page). Runs after the
  // init JSON normalizer (820) and the transparent-primaryColor drop (815) so the
  // directive body is already strict JSON. Only fires below 2.0:1, so a deliberate
  // per-page palette that already reads on its fill (light #333/#fafafa=12:1,
  // dark #eee/#1a1a1a=15:1) is untouched. Theme-independent. Universal ('*').
  registerPreprocessor(
    (definition: string): string => remediateInitThemeVariableContrast(definition),
    { name: 'init-theme-variable-contrast-guard', priority: 812, diagramTypes: ['*'] },
  );

  // G-09 / D-038: convert rgb()/rgba()/hsl() color functions in style/linkStyle/
  // classDef directives to #hex so their internal commas no longer break
  // mermaid's comma-split style grammar. Runs early, above the quote-consolidator.
  registerPreprocessor(
    (definition: string): string => convertStyleColorFunctionsToHex(definition),
    { name: 'style-directive-color-function-fix', priority: 780, diagramTypes: ['flowchart', 'graph'] },
  );

  // G-09 / D-158: override a style/classDef text `color:` that lands illegibly
  // on its own `fill:`. Runs after rgb()->hex (780). Only fires when both
  // colours resolve AND their measured contrast is below the WCAG 4.5:1 text
  // floor (D-298/D-159: raised from 2.0 so a 2.0-4.5 pair such as tomato/white
  // 2.95:1 or hsl-green/#fff 2.62:1 is repaired, not left illegible).
  // Theme-independent.
  registerPreprocessor(
    (definition: string): string => remediateStyleFillTextContrast(definition),
    { name: 'style-fill-text-contrast-guard', priority: 770, diagramTypes: ['flowchart', 'graph'] },
  );

  // G-59 / D-174 (w4-11): balance unclosed `subgraph … end` pairs before the
  // flowchart reaches mermaid (a missing `end` hangs the render 30s). Deterministic
  // counting fix; only adds the missing `end`s, never removes.
  registerPreprocessor(
    (definition: string): string => balanceSubgraphEnds(definition),
    { name: 'flowchart-subgraph-end-balance', priority: 757, diagramTypes: ['flowchart', 'graph'] },
  );

  // G-59 / D-175 (w4-14): degrade a leaked sequence-diagram arrow (`-->>`) in a
  // flowchart to a plain flowchart edge so one out-of-dialect token no longer
  // hangs the whole render. Legal flowchart arrows are untouched. Runs before
  // the label/pipe passes (720/730) so those see a normalized arrow token.
  registerPreprocessor(
    (definition: string): string => normalizeCrossDialectArrows(definition),
    { name: 'flowchart-cross-dialect-arrow-normalize', priority: 758, diagramTypes: ['flowchart', 'graph'] },
  );

  // G-59 / D-174 (w4-12): coerce quoted / comma-decimal pie-slice VALUES
  // (`"42"`, `'18'`, `8,5`) to bare numbers so mermaid's pie grammar accepts
  // them instead of hanging. Only rewrites when the value resolves to a pure
  // number; a non-data line (title/prose) is left unchanged.
  registerPreprocessor(
    (definition: string): string => coercePieDataValues(definition),
    { name: 'pie-numeric-value-coerce', priority: 756, diagramTypes: ['pie'] },
  );

  // G-24 / D-173 (w4-04): quote a flowchart rectangle label `id[…]` that
  // contains a bare parenthesis (the classic mermaid parse-killer that hangs
  // the render). Runs above the quote-consolidator (650) / special-char-guard
  // (135) so those passes see an already-quoted label and leave it alone.
  registerPreprocessor(
    (definition: string): string => quoteBracketLabelsWithParens(definition),
    { name: 'flowchart-bracket-label-paren-quote', priority: 660, diagramTypes: ['flowchart', 'graph'] },
  );

  // Same contract for decision diamonds `id{…}`; see quoteDiamondLabelsWithSpecials.
  registerPreprocessor(
    (definition: string): string => quoteDiamondLabelsWithSpecials(definition),
    { name: 'flowchart-diamond-label-quote', priority: 661, diagramTypes: ['flowchart', 'graph'] },
  );

  // Issue 42 defect 1: flatten NESTED / unbalanced generic tildes in
  // classDiagram class-name & type tokens (`Repo~Comparable~K~~`) that
  // otherwise hang mermaid's classDiagram parser to the 30s timeout with zero
  // output. Runs BEFORE the dot-fix / label passes so the malformed generic is
  // neutralized before any downstream pass touches the token.
  registerPreprocessor(
    (definition: string, _diagramType: string): string =>
      flattenNestedClassGenerics(definition),
    {
      name: 'class-diagram-nested-generic-flatten',
      priority: 745,
      diagramTypes: ['classdiagram'],
    }
  );

  // Issue 42 defect 2: escape bare semicolons inside classDiagram quoted
  // label/note strings (`A --> B : "self-ref ; semi"`) to mermaid's native
  // `#59;` entity so the tokenizer never mistakes an in-label `;` for the
  // statement separator (which also hangs the parser to the 30s timeout).
  // Genuine separators live outside quotes and are left untouched.
  registerPreprocessor(
    (definition: string, _diagramType: string): string =>
      escapeClassDiagramLabelSemicolons(definition),
    {
      name: 'class-diagram-label-semicolon-escape',
      priority: 740,
      diagramTypes: ['classdiagram'],
    }
  );

  // Collapse brace-escaped class bodies (`class Foo {{ ... }}`) that models
  // carry over from f-string / template habits. Mermaid accepts only a
  // single `{`/`}` and otherwise fails with "got 'OPEN_IN_STRUCT'". Runs
  // before the dot-fix (700) so every later class pass sees normal syntax.
  registerPreprocessor(
    (definition: string, _diagramType: string): string =>
      collapseClassDiagramDoubleBraces(definition),
    {
      name: 'class-diagram-double-brace-collapse',
      priority: 750,
      diagramTypes: ['classdiagram'],
    }
  );

  // Same brace-escaping habit in erDiagrams: `ENTITY {{` / `}}` / `||--o{{`.
  // Runs ahead of the ER relationship (520) and attribute-value (530) fixes.
  registerPreprocessor(
    (definition: string, _diagramType: string): string =>
      collapseErDiagramDoubleBraces(definition),
    {
      name: 'er-diagram-double-brace-collapse',
      priority: 750,
      diagramTypes: ['erdiagram'],
    }
  );

  // CRITICAL: Fix class names with dots - HIGHEST PRIORITY for class diagrams
  // Mermaid doesn't support dots in class names (e.g., System.Collections.List)
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }

      console.log('🔍 CLASS-DOT-FIX: Removing dots from class names');

      let result = definition;

      // Find all class definitions with dots and convert dots to underscores
      result = result.replace(
        /class\s+([\w.]+)(\s*\{)/g,
        (match, className, bracket) => {
          if (className.includes('.')) {
            const safeName = className.replace(/\./g, '_');
            console.log(`🔍 CLASS-DOT-FIX: "${className}" -> "${safeName}"`);
            return `class ${safeName}${bracket}`;
          }
          return match;
        }
      );

      // Also fix any references to dotted class names in relationships
      result = result.replace(
        /(^|\s)([\w.]+)(\s+(?:--|\.\.>|<\.\.|-->|<--|==|<==|\|>|<\||<\|--|-->\||\*--|o--|\.\.|--|<>|>|<))/gm,
        (match, prefix, className, relationship) => {
          if (className.includes('.') && /^[A-Z]/.test(className)) {
            // Only convert if it looks like a class name (starts with uppercase)
            const safeName = className.replace(/\./g, '_');
            return `${prefix}${safeName}${relationship}`;
          }
          return match;
        }
      );

      console.log('🔍 CLASS-DOT-FIX: Processing complete');
      return result;
    }, {
    name: 'class-diagram-dot-fix',
    priority: 700,
    diagramTypes: ['classdiagram']
  });

  // Add preprocessor for quadrant charts
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('quadrantChart') && !definition.trim().startsWith('quadrant-beta')) {
        return definition;
      }

      console.log('🔍 QUADRANT-FIX: Processing quadrant chart syntax');

      let result = definition;

      // Fix point syntax - ensure proper array format
      result = result.replace(/"([^"]+)":\s*\[([^\]]+)\]/g, (match, label, coords) => {
        const cleanCoords = coords.trim();
        return `"${label}": [${cleanCoords}]`;
      });

      // Mermaid's quadrant lexer only accepts a limited punctuation set in
      // unquoted labels; characters like '(' and ')' produce "Unrecognized
      // text". Wrapping labels in double quotes routes them through the STR
      // token, which accepts any non-quote character. Quote axis segments,
      // quadrant labels, and point labels when they are not already quoted.
      const quote = (raw: string): string => {
        const trimmed = raw.trim();
        if (trimmed.length === 0 || (trimmed.startsWith('"') && trimmed.endsWith('"'))) {
          return trimmed;
        }
        return `"${trimmed.replace(/"/g, '')}"`;
      };

      result = result.split('\n').map((line) => {
        const axisMatch = line.match(/^(\s*(?:x-axis|y-axis)\s+)(.*)$/i);
        if (axisMatch) {
          const [, prefix, body] = axisMatch;
          const delimiterMatch = body.match(/\s--+>\s?/);
          if (delimiterMatch) {
            const delimiter = delimiterMatch[0];
            const idx = body.indexOf(delimiter);
            const left = body.slice(0, idx);
            const right = body.slice(idx + delimiter.length);
            return `${prefix}${quote(left)} --> ${quote(right)}`;
          }
          return `${prefix}${quote(body)}`;
        }

        const quadrantMatch = line.match(/^(\s*quadrant-[1-4]\s+)(.*)$/i);
        if (quadrantMatch) {
          return `${quadrantMatch[1]}${quote(quadrantMatch[2])}`;
        }

        // Allow colons inside the label (e.g. "Ratio 3:1: [0.2, 0.3]"). The
        // trailing "$"-anchored coordinate suffix forces the non-greedy label
        // to expand to the final ": [coords]", so the split stays correct.
        const pointMatch = line.match(/^(\s*)(.+?)(\s*:\s*\[[^\]]+\]\s*)$/);
        if (pointMatch) {
          const [, indent, label, rest] = pointMatch;
          return `${indent}${quote(label)}${rest.replace(/^\s*:\s*/, ': ')}`;
        }

        return line;
      }).join('\n');

      console.log('🔍 QUADRANT-FIX: Processing complete');
      return result;
    }, {
    name: 'quadrant-chart-fix',
    priority: 600,
    diagramTypes: ['quadrantchart']
  });

  // Escape a run of two or more backticks that OPENS a node label. Mermaid
  // treats a single backtick right after the opening quote as its own
  // markdown-string delimiter, so that form is a legitimate feature -- but a
  // run of 2+ there is not valid markdown-string syntax and the lexer aborts
  // with "Lexical error ... Unrecognized text", which reaches the user as an
  // empty SVG and a dead diagram. This is the shape an LLM emits constantly,
  // because a triple-backtick fence is how it names a code block in prose.
  //
  // Verified by rendering against real mermaid 11, not inferred: a backtick
  // run appearing LATER in the same label parses fine, so only the leading
  // run is rewritten -- escaping unconditionally would churn content that
  // already works. The backtick entity renders back as a literal backtick.
  registerPreprocessor(
    (definition: string): string => {
      if (definition.indexOf('``') === -1) {
        return definition;
      }

      console.log('🔍 LABEL-BACKTICK-ESCAPE: Escaping backtick runs that open a label');

      // Every node shape opener ends with the quote ('["', '("', '{"', '[["',
      // '{{"', '[/"', ...), so anchoring on quote + 2-or-more backticks covers
      // all of them without enumerating shapes. A label that merely ENDS in
      // backticks is backtick-then-quote and is left untouched.
      //
      // Assembled from two fragments rather than written as one literal: the
      // original version of this pass had its entity collapsed back into a
      // bare backtick somewhere between authoring and commit, which turned
      // the whole preprocessor into a silent no-op that still logged success.
      // Splitting the '&#' from the '96;' makes that collapse impossible.
      const BACKTICK_ENTITY = '&#' + '96;';

      const result = definition.replace(
        /"(`{2,})/g,
        (_match, run: string) => '"' + BACKTICK_ENTITY.repeat(run.length),
      );

      if (result !== definition) {
        console.log('🔍 LABEL-BACKTICK-ESCAPE: Escaped a leading backtick run');
      }
      console.log('🔍 LABEL-BACKTICK-ESCAPE: Processing complete');
      return result;
    }, {
    name: 'label-backtick-escape',
    priority: 730, // Before edge-label-pipe-escape (720) and every label pass
    // A 2+ backtick run opening a label aborts the lexer. A single backtick is
    // mermaid's markdown-string mode and must survive, hence {2,}.
    detects: new RegExp('"(`{2,})'),
    escapes: ['`'],
  });

  // Escape literal pipe characters that appear INSIDE already-quoted edge
  // labels (e.g. |phase| absolute-value notation). Mermaid treats '|' as the
  // edge-label delimiter, so an unescaped '|' inside a quoted label closes the
  // label early and causes a parse error. This must run BEFORE every other
  // pipe-based label preprocessor, otherwise their `\|([^|]*?)\|` regexes stop
  // at the internal pipe and corrupt the label (double-quoting a truncated
  // fragment). The pipe entity renders back as a literal '|' in the final SVG.
  //
  // The entity is assembled from two fragments for the same reason the
  // backtick pass above does it: written as one literal, it is vulnerable to
  // being collapsed back into a bare '|' between authoring and commit, which
  // would turn this whole pass into a no-op that still logs success. Splitting
  // the '&#' from the '124;' makes that collapse impossible.
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 EDGE-LABEL-PIPE-ESCAPE: Escaping literal pipes inside quoted edge labels');

      // Match arrow + a fully-quoted edge label + closing delimiter, capturing
      // the quoted contents. Only quoted labels are touched, so plain labels
      // like -->|yes| are left completely alone.
      const PIPE_ENTITY = '&#' + '124;';

      const result = definition.replace(
        /(==>|-->|-\.->|--[xo]>|---|->>|-->>)\|"([^"]*)"\|/g,
        (match, arrow, label) => {
          if (label.indexOf('|') === -1) {
            return match;
          }
          const escaped = label.replace(/\|/g, PIPE_ENTITY);
          console.log('🔍 EDGE-LABEL-PIPE-ESCAPE: Escaped:', { original: match, escaped });
          return `${arrow}|"${escaped}"|`;
        }
      );

      console.log('🔍 EDGE-LABEL-PIPE-ESCAPE: Processing complete');
      return result;
    }, {
    name: 'edge-label-pipe-escape',
    priority: 720, // Must run before all other pipe/label preprocessors
    diagramTypes: ['flowchart', 'graph'],
    // Group 1 is the quoted label contents, and the shape only counts as
    // offending when a literal pipe is actually inside it.
    detects: /(?:==>|-->|-\.->|--[xo]>|---|->>|-->>)\|"([^"]*\|[^"]*)"\|/,
    escapes: ['|']
  });

  // Add a preprocessor to fix square bracket edge label syntax
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 SQUARE-BRACKET-LABEL-FIX: Converting square bracket labels to pipe syntax');

      // Convert A -.-> B [label="text"] to A -.->|text| B
      let result = definition.replace(
        /(\w+)\s*(-.->|-->|---)\s*(\w+)\s*\[label="([^"]+)"\]/g,
        '$1 $2|$4| $3'
      );

      console.log('🔍 SQUARE-BRACKET-LABEL-FIX: Processing complete');
      return result;
    }, {
    name: 'square-bracket-label-fix',
    priority: 650, // Very high priority to run before other label fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // CRITICAL: Fix sankey diagram format - HIGHEST PRIORITY  
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('sankey')) {
        return definition;
      }

      const lines = definition.split('\n').map(line => line.trim()).filter(line => line);
      if (lines.length === 0) return definition;
      const result: string[] = [];
      result.push(lines[0]); // Keep the sankey-beta header

      for (let i = 1; i < lines.length; i++) {
        const line = lines[i];

        // Skip empty lines and whitespace-only lines
        if (!line.trim()) continue;

        // Skip empty lines and comments
        if (!line || line.startsWith('%%')) continue;

        // Process data lines - must have exactly 3 comma-separated values
        if (line.includes(',')) {
          const parts = line.split(',').map(p => p.trim());
          if (parts.length >= 3) {
            result.push(`${parts[0]},${parts[1]},${parts[2]}`);
          }
        }
      }

      console.log('🔍 CRITICAL-SANKEY-FORMAT-FIX: Processing complete');
      return result.join('\n');
    }, {
    name: 'sankey-format-fix',
    priority: 700, // Very high priority
    diagramTypes: ['sankey']
  });

  // CRITICAL: Single comprehensive requirement diagram preprocessor
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'requirementdiagram' && !definition.trim().startsWith('requirementDiagram')) {
        return definition;
      }

      console.log('🔍 REQUIREMENT-MASTER-FIX: Processing requirement diagram');

      let result = definition;

      // Step 1: Ensure we have the proper header
      if (!result.trim().startsWith('requirementDiagram')) {
        result = 'requirementDiagram\n' + result;
      }

      // Step 2: Parse and rebuild the entire structure properly
      const lines = result.split('\n');
      const output: string[] = [];
      let inRequirementBlock = false;
      let inElementBlock = false;

      for (const line of lines) {
        const trimmed = line.trim();

        // Skip empty lines in blocks
        if (!trimmed && inRequirementBlock) continue;

        // Add the header
        if (trimmed.startsWith('requirementDiagram')) {
          output.push(trimmed);
          continue;
        }

        // Handle requirement block start
        if (trimmed.match(/^(requirement|functionalreq|performancereq|interfacereq|physicalreq|designconstraint)\s+\w+\s*\{/)) {
          if (inRequirementBlock) {
            output.push('    }'); // Close previous block
          }
          inRequirementBlock = true;
          output.push('    ' + trimmed);
          continue;
        }

        // Handle element block start
        if (trimmed.match(/^element\s+\w+\s*\{/)) {
          if (inRequirementBlock) {
            output.push('    }'); // Close previous requirement block
          }
          inElementBlock = true;
          inRequirementBlock = false;
          output.push('    ' + trimmed);
          continue;
        }

        // Handle requirement block end
        if (trimmed === '}' && inRequirementBlock) {
          output.push('    }');
          inRequirementBlock = false;
          continue;
        }

        // Handle element block end
        if (trimmed === '}' && inElementBlock) {
          output.push('    }');
          inElementBlock = false;
          continue;
        }

        // Handle properties inside blocks
        if (inRequirementBlock && trimmed.match(/^(id|text|risk|verifymethod):/)) {
          const match = trimmed.match(/^(\w+):\s*(.+)$/);
          if (match) {
            const [, prop, value] = match;
            // Clean the value and apply proper quoting rules
            const cleanValue = value.replace(/^["']|["']$/g, '');
            // Only quote 'text' — Mermaid's parser expects bare tokens for id/risk/verifymethod
            const shouldQuote = prop === 'text';
            output.push(`        ${prop}: ${shouldQuote ? `"${cleanValue}"` : cleanValue}`);
          }
          continue;
        }

        // Handle properties inside element blocks
        if (inElementBlock && trimmed.match(/^(type|category):/)) {
          const match = trimmed.match(/^(\w+):\s*(.+)$/);
          if (match) {
            const [, prop, value] = match;
            output.push(`        ${prop}: ${value}`);
          }
          continue;
        }

        // Handle element definitions and relationships
        if (!inRequirementBlock && (trimmed.startsWith('element ') || trimmed.includes(' - ') || trimmed.includes(' -> '))) {
          output.push('    ' + trimmed);
          continue;
        }

        // Handle other lines
        if (trimmed && !inRequirementBlock) {
          output.push('    ' + trimmed);
        }
      }

      // Close any remaining block
      if (inRequirementBlock || inElementBlock) {
        output.push('    }');
      }

      console.log('🔍 REQUIREMENT-MASTER-FIX: Processing complete');
      return output.join('\n');
    }, {
    name: 'requirement-master-fix',
    priority: 650, // Single high priority
    diagramTypes: ['requirementdiagram']
  });

  // Fix requirementDiagram ID and property syntax
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('requirementDiagram')) {
        return definition;
      }

      console.log('🔍 REQUIREMENT-ID-FIX: Fixing ID format and properties');

      let result = definition;

      // Fix ID format - remove hyphens and make alphanumeric
      result = result.replace(/(\s+id:\s*)([A-Z]+-\d+)/g, (match, prefix, id) => {
        const cleanId = id.replace(/-/g, '');
        return `${prefix}${cleanId}`;
      });

      // Fix verifymethod values — Mermaid only accepts specific verification types
      // Keep the keyword lowercase (Mermaid's lexer requires it)
      result = result.replace(/verifymethod:\s*([^}\n]+)/g, (match, method) => {
        const methodValue = method.trim().replace(/['"]/g, ''); // Remove quotes

        // Mermaid only accepts: Analysis, Demonstration, Inspection, Test
        const validMethods = ['Analysis', 'Demonstration', 'Inspection', 'Test'];
        const isValid = validMethods.some(valid => valid.toLowerCase() === methodValue.toLowerCase());

        const finalMethod = isValid ? methodValue : 'Test';
        return `verifymethod: ${finalMethod}`;
      });

      console.log('🔍 REQUIREMENT-ID-FIX: Processing complete');
      return result;
    }, {
    name: 'requirement-id-fix',
    priority: 500,
    diagramTypes: ['requirementDiagram']
  });

  // Add preprocessor for journey diagrams
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('journey')) {
        return definition;
      }

      console.log('🔍 JOURNEY-FIX: Processing journey diagram syntax');

      let result = definition;

      // Fix section syntax - replace colons in section headers with dashes.
      // Mermaid's journey parser uses colons as task data delimiters, so colons
      // inside section names (e.g. "section Day 1: The Edge") cause parse errors.
      result = result.replace(/^(\s*section\s+)(.+)$/gm, (match, prefix, name) => {
        if (!name.includes(':')) return match;
        return prefix + name.replace(/:/g, ' -');
      });

      // Fix task format - ensure proper spacing and participant handling
      // Tasks should be in format: "Task Name: score: participant1, participant2"
      result = result.replace(/^(\s*)(.+?):\s*(\d+):\s*(.+)$/gm, (match, indent, taskName, score, participants) => {
        // Clean up participants list
        const cleanParticipants = participants.split(',').map(p => p.trim()).join(', ');
        return `${indent}${taskName}: ${score}: ${cleanParticipants}`;
      });

      // Ensure proper section structure with consistent indentation
      const lines = result.split('\n');
      const processedLines = lines.map(line => {
        const trimmed = line.trim();
        if (trimmed.startsWith('section ')) {
          return `    ${trimmed}`;
        } else if (trimmed && !trimmed.startsWith('journey') && !trimmed.startsWith('title')) {
          return `      ${trimmed}`;
        }
        return line;
      });

      result = processedLines.join('\n');

      console.log('🔍 JOURNEY-FIX: Processing complete');
      return result;
    }, {
    name: 'journey-diagram-fix',
    priority: 500,
    diagramTypes: ['journey']
  });

  // Escape bare semicolons in sequenceDiagram MESSAGE/NOTE text. A `;` is a
  // legitimate statement separator in mermaid's sequence grammar, but a `;`
  // inside message text (e.g. `A->>B: a ; b`) is NOT followed by a valid
  // statement, so mermaid throws a parse error that the render harness never
  // surfaces -- it hangs to the 30s render timeout with no SVG. The pure helper
  // escapes ONLY prose semicolons (leaving genuine `X ; Y->>Z: msg` separators
  // intact), so it fixes the whole class without corrupting valid specs.
  // `&#59;` renders back to a literal `;` in the SVG.
  registerPreprocessor(
    (definition: string): string => {
      return escapeSequenceMessageSemicolons(definition);
    }, {
    name: 'sequence-message-semicolon-escape',
    priority: 560, // Run before sequence-break-fix (500) and sequence-fix (550)
    diagramTypes: ['sequencediagram']
  });

  // D-290 (w3-06, w3-06b): `break … end` is VALID modern mermaid sequence
  // syntax. This pass used to strip the opening `break <label>` line with
  // `.replace(/^(\s*)break\s+.*$/gm, '')`, which orphaned the block's matching
  // `end` and left the fragment unparseable — mermaid then returned an empty
  // SVG (HTTP 500 "empty SVG returned"), killing an otherwise-legal diagram.
  // Bisected: w3-06b is a `break` block alone and failed identically. The
  // keyword is handled natively downstream, so the correct fix is to pass the
  // definition through untouched; the pass is kept registered (no-op) so its
  // priority slot and ordering are preserved for the surrounding sequence
  // preprocessors.
  registerPreprocessor(
    (definition: string, _diagramType: string): string => {
      return definition;
    }, {
    name: 'sequence-break-fix',
    priority: 500,
    diagramTypes: ['sequenceDiagram']
  });

  // Fix packet diagram syntax - add missing quotes
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('packet') && !definition.trim().startsWith('packet-beta')) {
        return definition;
      }

      console.log('🔍 PACKET-SYNTAX-FIX: Adding quotes to packet fields');

      let result = definition;

      // Add quotes around field descriptions if missing
      result = result.replace(/^(\d+(-\d+)?): ([^"\n].*)$/gm, '$1: "$3"');

      // Add quotes around title if missing
      result = result.replace(/^title ([^"\n].*)$/gm, 'title "$1"');

      console.log('🔍 PACKET-SYNTAX-FIX: Processing complete');
      return result;
    }, {
    name: 'packet-syntax-fix',
    priority: 500,
    diagramTypes: ['packet', 'packet-beta']
  });

  // Fix gitgraph syntax issues
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('gitgraph')) {
        return definition;
      }

      console.log('🔍 GITGRAPH-FIX: Processing gitgraph syntax');

      let result = definition;

      // Ensure proper gitgraph syntax
      if (!result.includes('gitgraph:')) {
        result = result.replace('gitgraph', 'gitgraph:');
      }

      // Mermaid requires every commit and merge ID to be unique. Preserve the
      // first user-provided ID and suffix subsequent duplicates deterministically.
      const seenIds = new Set<string>();
      result = result.replace(
        /^(\s*(?:commit|merge\s+\S+)\s+id:\s*)(?:"([^"]*)"|(\S+))(.*)$/gm,
        (match, prefix, quotedId, unquotedId, suffix) => {
          const id = quotedId ?? unquotedId;
          let uniqueId = id;
          let duplicateNumber = 2;

          while (seenIds.has(uniqueId)) {
            uniqueId = `${id} (${duplicateNumber++})`;
          }

          seenIds.add(uniqueId);

          if (uniqueId !== id) {
            console.warn(`🔍 GITGRAPH-FIX: Renamed duplicate ID "${id}" to "${uniqueId}"`);
          }

          return `${prefix}${quotedId !== undefined ? `"${uniqueId}"` : uniqueId}${suffix}`;
        }
      );

      console.log('🔍 GITGRAPH-FIX: Processing complete');
      return result;
    }, {
    name: 'gitgraph-fix',
    priority: 500,
    diagramTypes: ['gitgraph']
  });

  // CRITICAL: Fix block diagram double quotes - HIGHEST PRIORITY 
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('block-beta') && !definition.trim().startsWith('block')) {
        return definition;
      }

      console.log('🔍 BLOCK-QUOTE-FIX: Fixing double quotes and complex labels');

      let result = definition;

      // Fix double quote patterns that cause lexical errors
      result = result.replace(/(\w+)\[""([^"]*)""\]/g, '$1["$2"]');

      // Fix complex parentheses patterns like M["("PostgreSQL<br/>Primary DB")"]
      result = result.replace(/\["?\("([^"]*?)(?:<br\/?>([^"]*?))?"?\)?"?\]/g, '["$1$2"]');

      console.log('🔍 BLOCK-QUOTE-FIX: Processing complete');
      return result;
    }, {
    name: 'block-quote-fix',
    priority: 600,
    diagramTypes: ['block-beta', 'block']
  });

  // CRITICAL: Fix sequence diagram structural issues
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('sequenceDiagram')) {
        return definition;
      }

      console.log('🔍 SEQUENCE-FIX: Processing sequence diagram');

      let result = definition;

      // Fix bullet characters
      result = result.replace(/•/g, '-');

      // Remove invalid option statements from alt blocks
      // Remove quotes from risk and verifymethod values
      result = result.replace(/(critical[\s\S]*?)option\s+[^\n]*\n([\s\S]*?)end/g, (match, criticalPart, rest) => {
        // Keep option statements only in critical blocks
        return match;
      });

      // Remove option statements from alt blocks
      result = result.replace(/(alt[\s\S]*?)option\s+[^\n]*\n/g, '$1');

      console.log('🔍 SEQUENCE-FIX: Processing complete');
      return result;
    }, {
    name: 'sequence-fix',
    priority: 550,
    diagramTypes: ['sequencediagram']
  });

  // Fix state diagram divider syntax
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'statediagram' && diagramType !== 'statediagram-v2' &&
        !definition.trim().startsWith('stateDiagram')) {
        return definition;
      }

      console.log('🔍 CRITICAL-STATE-FIX: Fixing divider syntax errors');

      let result = definition;
      // Remove problematic -- dividers that cause "No such shape: divider" errors
      result = result.replace(/^\s*--\s*$/gm, '');

      console.log('🔍 CRITICAL-STATE-FIX: Processing complete');
      return result;
    }, {
    name: 'critical-state-divider-fix',
    priority: 555, // High priority
    diagramTypes: ['statediagram', 'statediagram-v2']
  });

  // Add a preprocessor to fix quoted style references - HIGHEST PRIORITY  
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 QUOTED-STYLE-FIX: Removing invalid quoted style statements');

      // Simply remove all style statements that reference quoted names
      // These are invalid in Mermaid and cause parse errors
      let result = definition;

      // Remove style statements with quoted subgraph references
      // Pattern: style "Subgraph Name" fill:#color
      const removedStyles: string[] = [];
      result = result.replace(/style\s+"([^"]+)"\s+fill:[^;\n]*/g, (match, quotedName) => {
        removedStyles.push(quotedName);
        console.log(`🔍 QUOTED-STYLE-FIX: Removing invalid style statement: ${match}`);
        return ''; // Remove the entire invalid style statement
      });

      if (removedStyles.length > 0) {
        console.log(`🔍 QUOTED-STYLE-FIX: Removed ${removedStyles.length} invalid style statements`);
      }
      console.log('🔍 QUOTED-STYLE-FIX: Processing complete');
      return result;
    }, {
    name: 'quoted-style-fix',
    priority: 500, // Highest priority to run before all other fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix naming conflicts between subgraphs and nodes
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 NAMING-CONFLICT-FIX: Checking for subgraph/node naming conflicts');

      // Extract subgraph names
      const subgraphNames = new Set<string>();
      // Handle subgraph with spaces in names - need to quote them
      const quotedSubgraphMatches = definition.matchAll(/subgraph\s+"([^"]+)"/g);
      const identifierSubgraphMatches = definition.matchAll(/subgraph\s+(\w+)\s*(?:\["[^"]+"\])?/g);

      for (const match of quotedSubgraphMatches) {
        subgraphNames.add(match[1]);
      }
      for (const match of identifierSubgraphMatches) {
        subgraphNames.add(match[1]); // Add the identifier (e.g., "Integration")
      }

      // Extract node IDs
      const nodeIds = new Set<string>();
      const nodeMatches = definition.matchAll(/(\w+)\[/g);
      for (const match of nodeMatches) {
        nodeIds.add(match[1]);
      }

      console.log('🔍 NAMING-CONFLICT-FIX: Found subgraphs:', Array.from(subgraphNames));
      console.log('🔍 NAMING-CONFLICT-FIX: Found node IDs:', Array.from(nodeIds));

      // Check for conflicts and fix them
      let result = definition;
      for (const subgraphName of subgraphNames) {
        // Check if there's a node with the same ID as the subgraph name
        if (nodeIds.has(subgraphName)) {
          console.log(`🔍 NAMING-CONFLICT-FIX: Found conflict - subgraph "${subgraphName}" has node with same ID`);

          // Create a unique new node ID
          const newNodeId = `${subgraphName}Node`;

          // Replace node definition: TRI[...] -> TRINode[...]
          const nodeDefRegex = new RegExp(`\\b${subgraphName}\\[`, 'g');
          result = result.replace(nodeDefRegex, `${newNodeId}[`);

          // Replace all references to this node in connections, but NOT in subgraph declarations
          // This regex matches the node ID when it's used in connections but not in subgraph declarations
          const nodeRefRegex = new RegExp(`\\b${subgraphName}\\b(?!\\s*\\[|"\\s*$)`, 'g');
          const resultSnapshot = result;
          result = resultSnapshot.replace(nodeRefRegex, (match, offset) => {
            // Don't replace if this is part of a subgraph declaration
            const beforeMatch = resultSnapshot.substring(Math.max(0, offset - 20), offset);
            return beforeMatch.includes('subgraph') ? match : newNodeId;
          });

          console.log(`🔍 NAMING-CONFLICT-FIX: Renamed conflicting node from "${subgraphName}" to "${newNodeId}"`);
        }
      }

      console.log('🔍 NAMING-CONFLICT-FIX: Processing complete');
      return result;
    }, {
    name: 'naming-conflict-fix',
    priority: 700, // Very high priority to run before other fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix numbered list syntax in node labels
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 NODE-LABEL-FIX: Processing node labels with numbered lists');

      // Fix node labels that contain numbered list syntax
      // This regex matches node definitions like: NodeId[1. Some text...]
      const result = definition.replace(/(\w+)\[([^\]]*?)\]/gs, (match, nodeId, content) => {
        // Check if content starts with numbered list syntax
        if (content.match(/^\s*\d+\.\s/)) {
          console.log('🔍 NODE-LABEL-FIX: Fixing numbered list in node:', nodeId);

          // Process the content to escape numbered list syntax
          const fixedContent = content
            .split('\n')
            .map(line => {
              // Escape numbered list syntax at the beginning of lines
              return line.replace(/^(\s*)(\d+)\.\s*(.*)$/, '$1$2\\. $3');
            })
            .join('<br/>'); // Also convert newlines to <br/>

          return `${nodeId}[${fixedContent}]`;
        }
        return match;
      });

      console.log('🔍 NODE-LABEL-FIX: Processing complete');
      return result;
    }, {
    name: 'node-label-numbered-list-fix',
    priority: 470, // Higher priority to run before other fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix multi-line node labels
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 MULTILINE-NODE-FIX: Processing multi-line node labels');

      // Fix multi-line node labels by replacing newlines with <br/>
      // This regex matches node definitions like: NodeId[text with
      // newlines
      // more text]
      const result = definition.replace(/(\w+)\[([^\]]*?)\]/gs, (match, nodeId, content) => {
        // Check if content contains actual newlines (not <br/> tags)
        if (content.includes('\n') && !content.includes('<br/>')) {
          console.log('🔍 MULTILINE-NODE-FIX: Fixing node:', nodeId);
          // Replace newlines with <br/> tags, preserving leading whitespace as single spaces
          const fixedContent = content
            .split('\n')
            .map(line => line.trim())
            .filter(line => line.length > 0)
            .join('<br/>');
          return `${nodeId}[${fixedContent}]`;
        }
        return match;
      });

      console.log('🔍 MULTILINE-NODE-FIX: Processing complete');
      return result;
    }, {
    name: 'multiline-node-fix',
    priority: 460, // High priority to run before linkstyle-fix
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix invalid linkStyle references
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 LINKSTYLE-FIX: Checking for invalid linkStyle references');

      // D-155: count ALL flowchart link operators, including the directional
      // variants the old alternation missed. `linkStyle N` indexes mermaid's
      // FULL edge list (0-based), so undercounting silently strips a valid,
      // higher-index override — exactly the "linkStyle stroke override dropped"
      // signature (mermaid-w1-15 uses ==>, --x, --o without a trailing '>').
      const totalLinks = countFlowchartLinks(definition);

      console.log('🔍 LINKSTYLE-FIX: Found', totalLinks, 'links in definition');

      // Process linkStyle commands and remove invalid ones
      const lines = definition.split('\n');
      const processedLines = lines.map(line => {
        const linkStyleMatch = line.match(/^\s*linkStyle\s+(\d+(?:,\d+)*)/);
        if (linkStyleMatch) {
          const linkNumbers = linkStyleMatch[1].split(',').map(n => parseInt(n.trim()));
          const validLinks = linkNumbers.filter(n => n < totalLinks);

          if (validLinks.length !== linkNumbers.length) {
            console.log('🔍 LINKSTYLE-FIX: Removing invalid link references:',
              linkNumbers.filter(n => n >= totalLinks));
          }

          if (validLinks.length === 0) {
            console.log('🔍 LINKSTYLE-FIX: Removing entire linkStyle line (no valid links)');
            return ''; // Remove the entire line
          }

          const newLinkStyle = `linkStyle ${validLinks.join(',')}`;
          return line.replace(/linkStyle\s+\d+(?:,\d+)*/, newLinkStyle);
        }
        return line;
      });

      const result = processedLines.filter(line => line !== '').join('\n');
      console.log('🔍 LINKSTYLE-FIX: Processing complete');
      return result;
    }, {
    name: 'linkstyle-fix',
    priority: 450, // High priority to run early
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix pipe syntax in flowcharts - higher priority
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 PIPE-SYNTAX-FIX: Processing flowchart pipe and arrow syntax');

      let result = definition;

      // Every inline-label rewrite below emits a QUOTED pipe label.  This
      // pass runs at priority 300, after both passes that quote bare pipe
      // labels (arrow-label-cleaner 360, link-label-sanitizer 350), so a
      // bare "|text|" produced here is never quoted by anything later.
      // Verified against mermaid 11.17.2: `A -->|say "hi"| B` is a parse
      // error, `A -->|"say #quot;hi#quot;"| B` is not.  A label the author
      // already quoted inline is unwrapped first so it is not double-wrapped.
      const pipeLabel = (label: string): string => {
        let text = label.trim();
        if (text.length >= 2 && text.startsWith('"') && text.endsWith('"')) {
          text = text.slice(1, -1);
        }
        return `|"${text.replace(/"/g, '#quot;')}"|`;
      };

      // Fix inconsistent arrow syntax with labels: "B -- Yes --> C" should be "B -->|Yes| C"
      // The label class admits "-": it used to be [^-\n], which left a
      // hyphenated label ("-- PG-table miss -->") in the inline form, where
      // a "." in the same text trips the lexer exactly as on dotted edges
      // (below).  The literal "-->" terminator still bounds the lazy match,
      // so a label containing " -- " stays whole.
      result = result.replace(/(\w+)\s+--\s+([^\n]+?)\s+-->\s+(\w+)/g,
        (_m, from, label, to) => `${from} -->${pipeLabel(label)} ${to}`);

      // Fix pipe syntax - convert A |label| B to A -->|label| B (ONLY when pipes are adjacent to node IDs)
      // CRITICAL: Must have no spaces between node ID and pipe to avoid false matches
      result = result.replace(/(\w+)\|([^|\n]+)\|(\w+)/g,
        (_m, from, label, to) => `${from} -->${pipeLabel(label)} ${to}`);

      // Remove semicolons from flowchart lines (they're not needed in Mermaid)
      result = result.replace(/;(\s*$)/gm, '$1');

      // Fix standalone connections with labels: "-- Label -->" should be "-->|Label|"
      result = result.replace(/--\s+([^\n]+?)\s+-->/g,
        (_m, label) => `-->${pipeLabel(label)}`);

      // Short dotted heads: "-.x", "-.o", "-.>".  Mermaid's dotted-link
      // token is /[xo<]?-?\.+-[xo>]?/, so the head must follow a dash;
      // "-.x" lexes as the START of an inline dotted label and the pipe
      // label after it fails ("Expecting 'LINK' ... got 'STR'").  Seen:
      // `P10[[Y port 10]] -.x|"txpa1 ethpl1"| T1`.  Insert the dash.  Not
      // applied when the head letter begins a word ("-.xfer.->" is an
      // inline label) or the link is already well formed ("-.-x").
      result = result.replace(/(?<![-.<xo=])-(\.+)([xo>])(?![\w.\-])/g,
        (_m, dots, head) => `-${dots}-${head}`);

      // Inline labels on dotted and thick edges: "-. text .->" and
      // "== text ==>".  Mermaid ends the inline label at the first ".->"
      // (or "==>"), and its lexer reads a literal "." inside the text as
      // the start of that terminator -- "-. PG-table miss<br/>+38.5k drops
      // .->" failed with a lexical error at the "." in "38.5k" while the
      // dot-free sibling edge rendered.  Pipe syntax has no such
      // ambiguity, so rewrite to "-.->|"text"|" / "==>|"text"|", quoted
      // because the label may hold any character.  The terminator is kept
      // as written so "-. x .-" (no arrowhead) stays "-.-".
      result = result.replace(/-\.\s+([^\n]+?)\s+\.(-+(?:>|x|o)?)/g,
        (_m, label, tail) => `-.${tail}${pipeLabel(label)}`);
      result = result.replace(/==\s+([^\n]+?)\s+(==+(?:>|x|o)?)/g,
        (_m, label, tail) => `${tail}${pipeLabel(label)}`);

      console.log('🔍 PIPE-SYNTAX-FIX: Processing complete');

      return result;
    }, {
    name: 'pipe-syntax-fix',
    priority: 300,
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix node IDs containing colons, which are invalid
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.trim().startsWith('flowchart') && !def.trim().startsWith('graph')) {
      return def;
    }

    const idsToQuote = new Set<string>();
    // True when `pos` lies inside an open double-quoted string on its line:
    // an odd number of quotes precede it.  The scan regex below restarts
    // after every `[` it consumes, so inside `B["… {backlog:[…], done:[…]} …"]`
    // it resumes at `done:` -- a clean token that no substring guard rejects.
    // Same technique as special-char-guard.
    const insideQuotes = (text: string, pos: number): boolean => {
      const sol = text.lastIndexOf('\n', pos) + 1;
      return ((text.substring(sol, pos).match(/"/g) || []).length % 2) === 1;
    };
    // Find node definitions with unquoted IDs that contain a colon.
    // e.g., `My Node: with details[Label text]`
    const nodeDefRegex = /([a-zA-Z0-9][^\[\(\n]*:[^\[\(\n]*?)(\[|\()/g;
    let match;
    while ((match = nodeDefRegex.exec(def)) !== null) {
      if (insideQuotes(def, match.index)) {
        continue;
      }
      const id = match[1].trim();
      // Only add if it's not already quoted and doesn't span across node boundaries.
      // If the candidate ID contains '"', ']', or '-->', the regex has matched
      // content inside an already-processed quoted label and must be skipped.
      // Also skip if it contains '<br' — that means the match spans into a
      // multiline node label that was already joined with <br/> tags.
      if (!id.startsWith('"') && !id.endsWith('"') && !id.includes('<br') &&
          !id.includes('"') && !id.includes(']') && !id.includes('-->')) {
        idsToQuote.add(id);
      }
    }

    if (idsToQuote.size === 0) {
      return def;
    }

    let newDef = def;
    idsToQuote.forEach(id => {
      // Escape special characters in ID for use in regex
      const escapedId = id.replace(/[-\/\\^$*+?.()|[\]{}]/g, '\\$&');
      // Regex to find the unquoted ID as a whole "word".
      const findIdRegex = new RegExp(`(?<=^|\\s)(${escapedId})(?=[\\s;\\[\\(]|$)`, 'g');
      // A genuinely unquoted `done:[x]` elsewhere must not drag the same
      // token inside a quoted label along with it.
      newDef = newDef.replace(findIdRegex, (m: string, _g: string, offset: number, whole: string) =>
        insideQuotes(whole, offset) ? m : `"${id}"`);
    });

    return newDef;
  }, {
    name: 'colon-in-node-id-fix',
    priority: 155, // High priority to fix structural errors first
    diagramTypes: ['flowchart', 'graph']
  });

  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        console.log('🔍 LINK-LABEL-SANITIZER: Skipping non-flowchart diagram type:', diagramType);
        return definition;
      }

      console.log('🔍 LINK-LABEL-SANITIZER: Processing flowchart/graph');
      console.log('🔍 LINK-LABEL-SANITIZER: Input definition (first 500 chars):', definition.substring(0, 500));

      // This regex finds link labels and is non-greedy to handle multiple links on one line.
      const result = definition.replace(/(-->|-\.->|--[xo]>|---|->>|-->>)\s*\|([^|]*?)\|/g, (match, arrow, label) => {
        console.log('🔍 LINK-LABEL-SANITIZER: Found match:', { match, arrow, label });
        let processedLabel = label.trim();

        // If the label is already properly quoted, do nothing.
        if (processedLabel.startsWith('"') && processedLabel.endsWith('"')) {
          console.log('🔍 LINK-LABEL-SANITIZER: Label already quoted, skipping:', processedLabel);
          return match;
        }

        // If the label (cleaned or original) is empty after processing, just return the arrow without a label.
        if (!processedLabel) {
          console.log('🔍 LINK-LABEL-SANITIZER: Empty label, returning arrow only');
          return arrow;
        }

        // Always quote the label to prevent parsing errors with special characters (like "1. ...").
        let newLabel = processedLabel
          .replace(/"/g, '#quot;')
          // CRITICAL: Escape numbered list syntax to prevent Mermaid markdown interpretation
          .replace(/^(\d+)\.\s*(.*)$/, '$1\\. $2')  // Escape the period with backslash
          // Alternative: Replace period with HTML entity
          // .replace(/^(\d+)\.\s*(.*)$/, '$1&#46; $2')
          // Handle bullet points by escaping them too
          .replace(/^[-*]\s*(.*)$/, '\\$1 $2');  // Escape the bullet character

        // Also, replace brackets with parentheses to avoid parsing errors with node-like syntax in labels.
        newLabel = newLabel.replace(/\[/g, '(').replace(/\]/g, ')');
        const finalResult = `${arrow}|"${newLabel}"|`;
        console.log('🔍 LINK-LABEL-SANITIZER: Transformed:', { original: match, result: finalResult });
        return finalResult;
      });

      console.log('🔍 LINK-LABEL-SANITIZER: Processing complete');
      console.log('🔍 LINK-LABEL-SANITIZER: Final result (first 500 chars):', result.substring(0, 500));
      return result;
    }, {
    name: 'link-label-sanitizer',
    priority: 350, // Very high priority to run before other fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add preprocessor to fix bullet characters and other problematic Unicode
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      console.log('🔍 UNICODE-FIX: Processing problematic Unicode characters');

      let result = definition;

      // Replace bullet characters with hyphens
      result = result.replace(/•/g, '-');

      // Replace other problematic Unicode characters
      result = result.replace(/[\u2022\u2023\u2043]/g, '-'); // Various bullet chars
      result = result.replace(/[\u2013\u2014]/g, '-'); // En dash, Em dash
      result = straightenSmartQuotes(result);

      // Fix incomplete connections that end abruptly
      const lines = result.split('\n');
      const fixedLines = lines.map(line => {
        // Check for lines that end with arrows pointing nowhere
        if (line.trim().match(/-->\s*$|--->\s*$|\|\s*$/) && !line.includes('subgraph')) {
          console.log('🔍 UNICODE-FIX: Removing incomplete connection:', line.trim());
          return ''; // Remove incomplete connections
        }
        return line;
      }).filter(line => line !== '');

      result = fixedLines.join('\n');

      console.log('🔍 UNICODE-FIX: Processing complete');
      return result;
    }, {
    name: 'unicode-and-incomplete-connection-fix',
    priority: 490, // Very high priority
    diagramTypes: ['*']
  });

  // Add a preprocessor to clean arrow characters from edge labels
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 ARROW-LABEL-CLEANER: Processing edge labels with arrow characters');

      // This regex finds edge labels and removes arrow characters from them
      const result = definition.replace(/(==>|-->|-\.->|--[xo]>|---|->>|-->>)\s*\|([^|]*?)\|/g, (match, arrow, label) => {
        console.log('🔍 ARROW-LABEL-CLEANER: Found match:', { match, arrow, label });

        let processedLabel = label.trim();

        // If the label is already properly quoted, don't add more quotes
        if (processedLabel.startsWith('"') && processedLabel.endsWith('"')) {
          console.log('🔍 ARROW-LABEL-CLEANER: Label already quoted, skipping:', processedLabel);
          return match;
        }

        // Clean arrow characters from the label
        let cleanedLabel = processedLabel
          .replace(/-->/g, '')     // Remove -->
          .replace(/<--/g, '')     // Remove <--
          .replace(/==>/g, '')     // Remove ==>
          .replace(/<=/g, '')      // Remove <==
          .replace(/-\.->/g, '')   // Remove -.->
          .replace(/<-\.-/g, '')   // Remove <-.-
          .trim();

        const finalResult = `${arrow}|"${cleanedLabel}"|`;
        console.log('🔍 ARROW-LABEL-CLEANER: Cleaned:', { original: match, result: finalResult });
        return finalResult;
      });

      console.log('🔍 ARROW-LABEL-CLEANER: Processing complete');
      return result;
    }, {
    name: 'arrow-label-cleaner',
    priority: 360, // Higher priority to run before other label fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix links where the target is a node definition
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.trim().startsWith('flowchart') && !def.trim().startsWith('graph')) {
      return def;
    }

    // Preserve the original diagram type declaration
    const lines = def.split('\n');
    let diagramTypeLine = '';
    if (lines[0].trim().startsWith('graph') || lines[0].trim().startsWith('flowchart')) {
      diagramTypeLine = lines[0] + '\n';
      lines.shift(); // Remove the diagram type line from processing
    }

    // Enhanced regex to handle links with labels containing brackets.
    // The label may not contain "|": with ".*?" a chained line
    // ("A -->|x| B[[b]] -.-x|y| C[c]") matched with the whole middle as the
    // "label", hoisting C[c] above the chain.  Literal pipes inside labels
    // are already escaped by edge-label-pipe-escape.
    const linkWithTargetDefRegex = /^(\s*)(\w+)\s*(--+>?)\s*(\|[^|\n]*\|)?\s*(\w+)(\[[^\]]*\])(\s*)$/gm;

    // Process remaining lines
    const processedLines = lines.join('\n').replace(linkWithTargetDefRegex, (match, indent, source, link, label, targetId, targetLabel) => {
      // Extract optional label
      const linkLabel = label ? ` ${label}` : '';

      return [
        `${indent}${targetId}${targetLabel}`, // Node definition
        `${indent}${source} ${link}${linkLabel} ${targetId}` // Link statement with label
      ].join('\n');
    });

    // Combine diagram type with processed content
    return diagramTypeLine + processedLines;
  }, {
    name: 'link-target-definition-fix',
    priority: 255, // High priority to run before other link/node fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // // Add a preprocessor to fix multi-line node labels that cause parsing errors
  // registerPreprocessor(
  //   (definition: string, diagramType: string): string => {
  //     if (diagramType !== 'flowchart' && diagramType !== 'graph' && !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
  //       return definition;
  //     }
  //     // This regex finds nodeId[...] and captures the content.
  //     return definition.replace(/(\w+)\[([\s\S]+?)\]/g, (match, nodeId, content) => {
  //       // If content is already properly quoted, do nothing.
  //       if (content.startsWith('"') && content.endsWith('"')) {
  //         return match;
  //       }
  //       // If content contains newlines or quotes that need escaping, quote the whole thing.
  //       if (content.includes('\n') || content.includes('"')) {
  //         const escapedContent = content.replace(/"/g, '#quot;'); // Mermaid's way of escaping quotes inside labels
  //         return `${nodeId}["${escapedContent}"]`;
  //       }
  //       return match;
  //     });
  //   }, {
  //   name: 'multiline-node-label-fix',
  //   priority: 250,
  //   diagramTypes: ['flowchart', 'graph']
  // });

  // Add a preprocessor to fix class diagram syntax issues
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }

      let processedDef = definition;

      // Fix invalid inheritance syntax like "User > OrderStatus"
      processedDef = processedDef.replace(/^(\s*)(\w+)\s*>\s*(\w+)\s*$/gm, '$1$2 --|> $3');

      // Fix class body with standalone ">" - remove it
      processedDef = processedDef.replace(/(class\s+\w+\s*{\s*)>\s*/g, '$1');

      // Fix the specific "} > OrderStatus {" error pattern
      processedDef = processedDef.replace(/}\s*>\s*(\w+)\s*{/g, '}\n    $1 --|> ');

      // Fix invalid ">" syntax in class definitions
      processedDef = processedDef.replace(/}\s*(\w+)\s*{/g, '}\n\n    class $1 {');

      return processedDef;
    }, {
    name: 'class-diagram-inheritance-fix',
    priority: 190,
    diagramTypes: ['classdiagram']
  });

  // Add a preprocessor to fix single-quoted link labels that cause SQS errors
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.trim().startsWith('flowchart') && !def.trim().startsWith('graph')) {
      return def;
    }
    // Replaces single-quoted labels with double-quoted ones, e.g., -->|'text'| becomes -->|"text"|
    return def.replace(/\|'([^']*)'\|/g, '|"$1"|');
  }, {
    name: 'link-label-single-quote-fix',
    priority: 145,
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix class diagram syntax issues
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'classDiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }

      let processedDef = definition;

      // Fix class inheritance syntax - replace ">" with "--|>"
      processedDef = processedDef.replace(/(\s+)>\s*(\w+)/g, '$1--|> $2');

      // Fix invalid standalone ">" syntax in class definitions
      processedDef = processedDef.replace(/^\s*>\s*$/gm, '');

      // Fix the specific "} > OrderStatus {" error pattern
      processedDef = processedDef.replace(/}\s*>\s*(\w+)\s*{/g, '}\n    $1 --|> ');

      // Fix class body with standalone ">" - remove it
      processedDef = processedDef.replace(/(class\s+\w+\s*{\s*)>\s*/g, '$1');

      // Fix enum syntax issues
      processedDef = processedDef.replace(/(\w+)\s*{\s*<<enumeration>>/g, '$1 {\n        <<enumeration>>');

      // Fix method syntax with asterisk
      processedDef = processedDef.replace(/\+(\w+)\([^)]*\)\s*(\w+)\*/g, '+$1() $2');

      // Fix invalid ">" syntax in class definitions
      processedDef = processedDef.replace(/}\s*(\w+)\s*{/g, '}\n\n    class $1 {');

      return processedDef;
    }, {
    name: 'class-diagram-syntax-fix',
    priority: 180,
    diagramTypes: ['classdiagram']
  });

  // CONSOLIDATED: Fix all quote-related issues in one pass - HIGHEST PRIORITY FOR FLOWCHARTS
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' && !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 QUOTE-CONSOLIDATOR: Processing all quote and bracket issues');

      // Issue 1 fix: Mermaid has no C-style escape — normalize backslash-escaped
      // quotes (JSON/LLM-authored `\"`) to the supported `#quot;` entity BEFORE
      // any quote handling. Applies to all node AND edge labels; bare `\"` is
      // never valid Mermaid, so this cannot corrupt correctly-authored specs.
      definition = definition.replace(/\\+"/g, '#quot;');

      // CRITICAL: Pre-scan for special shape syntax that must be preserved.
      // D-289 (w1-01 `[/Parse request/]`, w3-05 `[/Trapezoid/]`): the
      // parallelogram/trapezoid openers `[/` and `[\` were NOT listed, so a
      // node like `Parse[/Parse request/]` fell through to the node-label pass
      // below, whose `needsQuotes` test matches the `/` and rewrote it to
      // `Parse["/Parse request/"]` — a plain quoted RECTANGLE whose label
      // literally contains the shape delimiters. Registering `[/` and `[\`
      // marks those nodes special so the shape token reaches mermaid intact
      // (covers all four lean/trapezoid forms `[/…/]`,`[\…\]`,`[/…\]`,`[\…/]`).
      const specialShapePattern = /(\w+)(\[\[|\(\(|\(\(\(|\(\[|\[\(|\{\{|\[\/|\[\\)/g;
      const specialNodes = new Set<string>();
      let match;
      while ((match = specialShapePattern.exec(definition)) !== null) {
        specialNodes.add(match[1]);
      }

      const lines = definition.split('\n');
      const fixedLines: string[] = [];

      for (let i = 0; i < lines.length; i++) {
        let currentLine = lines[i];
        const trimmed = currentLine.trim();

        // CRITICAL: Skip subgraph lines entirely - they have different syntax rules
        if (trimmed.startsWith('subgraph ') || trimmed === 'end') {
          fixedLines.push(currentLine);
          continue;
        }

        // Process all node definitions in this line
        let processedLine = currentLine;

        // Mask pipe-delimited edge labels (`-->|"..."|`) before the node scan.
        // The node-definition regex below is not edge-label aware: given
        // `A -->|"items[:60]"| B` it matches `items[:60]` as though `items`
        // were a node id, decides the content `:60` needs quoting (colon), and
        // emits `items[":60"]` — quotes injected INSIDE an already-quoted edge
        // label, which Mermaid rejects with `got 'STR'`. Slice notation,
        // index expressions and dict/array literals in edge labels all hit this.
        const maskedEdgeLabels: string[] = [];
        processedLine = processedLine.replace(
          /([-.=>xo])(\|[^|\n]*\|)/g,
          (_m, prefix: string, label: string) => {
            maskedEdgeLabels.push(label);
            // Sentinel contains no bracket, so the node regex cannot match it.
            return `${prefix}\u0000EL${maskedEdgeLabels.length - 1}\u0000`;
          },
        );

        // Mask complete author-quoted node labels (`["..."]`, `("...")`,
        // `{"..."}`) as a unit before the node scan. The node regex below is
        // lazy and line-wide: on `A["full_sync()<br/>clear(&transaction)"]` it
        // matches `A["full_sync(` … `)` first (skipped, starts with a quote)
        // and then RESUMES inside the same label, matching `clear(&transaction)`
        // as though `clear` were a node id. The `&` trips `needsQuotes` and it
        // emits `clear("&transaction")` — quotes injected inside an already
        // quoted label, which Mermaid rejects with `got 'STR'`. Only a single
        // balanced quote pair immediately inside the brackets is masked, so
        // malformed labels such as `[""text""]` still reach the repair path.
        const maskedQuotedLabels: string[] = [];
        processedLine = processedLine.replace(
          /([\{\[\(])("[^"\n]*")([\}\]\)])/g,
          (_m, open: string, label: string, close: string) => {
            maskedQuotedLabels.push(label);
            return `${open}\u0000QL${maskedQuotedLabels.length - 1}\u0000${close}`;
          },
        );

        processedLine = processedLine.replace(/(\w+)([\{\[\(])([^\}\]\)]*?)([\}\]\)])/g, (match, nodeId, openBracket, content, closeBracket) => {
          // Skip special shape nodes
          if (specialNodes.has(nodeId)) {
            return match;
          }

          // Skip already-quoted content — it is valid and the inner content may
          // contain brackets that would be mismatched by the outer regex.
          // IMPORTANT: only require the label to START with a quote. The outer
          // capture group `([^\}\]\)]*?)` stops at the FIRST inner `]`/`)`/`}`,
          // so a quoted label that itself contains brackets (e.g.
          // `A["text with [brackets] and (parens)"]`) is captured TRUNCATED —
          // it begins with `"` but does not end with `"`. Requiring endsWith('"')
          // here let those truncated fragments fall through to the quote-stripping
          // steps below, which deleted the opening quote and left the inner `(` /
          // `[` bare → Mermaid parse error (`got 'PS'`) and a total-render timeout.
          // Treating any label that opens with `"` as author-quoted (leave it
          // untouched) fixes the whole class of quoted-labels-containing-brackets.
          if (content.startsWith('"')) {
            return match;
          }

          // Validate bracket matching
          const validPairs = { '[': ']', '(': ')', '{': '}' };
          if (validPairs[openBracket] !== closeBracket) {
            return match;
          }

          let processedContent = content;

          // STEP 1: Clean up quote multiplication (""text"" → text)
          if (processedContent.match(/^"{2,}.*"{2,}$/)) {
            processedContent = processedContent.replace(/^"+|"+$/g, '');
            console.log(`🔍 QUOTE-CONSOLIDATOR: Cleaned doubled quotes from ${nodeId}`);
          }

          // STEP 2: Remove problematic internal quotes only (parentheses are valid in Mermaid)
          processedContent = processedContent.replace(/"/g, '');
          processedContent = processedContent.replace(/\s{2,}/g, ' ').trim();

          // STEP 3: Handle empty content
          if (!processedContent || processedContent.trim() === '') {
            processedContent = ' ';
          }

          // STEP 4: Determine if we need quotes
          const needsQuotes = /[:<>\/\n&]|<br/.test(processedContent);

          // STEP 5: Build final syntax with exactly ONE layer of quotes if needed
          if (needsQuotes) {
            return `${nodeId}${openBracket}"${processedContent}"${closeBracket}`;
          } else {
            return `${nodeId}${openBracket}${processedContent}${closeBracket}`;
          }
        });

        processedLine = processedLine.replace(
          /\u0000QL(\d+)\u0000/g,
          (_m, index: string) => maskedQuotedLabels[Number(index)],
        );
        processedLine = processedLine.replace(
          /\u0000EL(\d+)\u0000/g,
          (_m, index: string) => maskedEdgeLabels[Number(index)],
        );

        fixedLines.push(processedLine);
      }

      let result = fixedLines.join('\n');

      // Remove semicolons at end of lines
      result = result.replace(/;(\s*$)/gm, '$1');

      // DEBUG: Log what quote-consolidator is actually outputting
      console.log('🔍 QUOTE-CONSOLIDATOR OUTPUT:', result.substring(0, 150));

      console.log('🔍 QUOTE-CONSOLIDATOR: Processing complete');
      return result;
    }, {
    name: 'flowchart-quote-consolidator',
    priority: 650, // Very high priority - run BEFORE special-char-in-node-label-fix (135)
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix gitgraph diagrams
  registerPreprocessor((def: string, type: string) => {
    // This preprocessor is specific to gitgraph/gitGraph types.
    // We need to replace `gitgraph` with `gitGraph` if it's present after frontmatter.
    const lines = def.split('\n');

    let inFrontmatter = false;
    let diagramTypeLineProcessed = false; // Flag to ensure we only process the first 'gitgraph' after frontmatter

    if (lines.length > 0 && lines[0].trim() === '---') {
      inFrontmatter = true;
    }

    let finalDef = lines.map((line) => {
      if (inFrontmatter) {
        if (line.trim() === '---') {
          inFrontmatter = false; // End of frontmatter
        }
        return line; // Keep frontmatter lines as is
      }

      // After frontmatter (or if no frontmatter)
      if (!diagramTypeLineProcessed && line.trim().startsWith('gitgraph')) {
        diagramTypeLineProcessed = true; // Mark that we've processed the diagram type line
        return line.replace('gitgraph', 'gitGraph');
      }
      return line;
    }).join('\n');
    return finalDef;
  }, {
    name: 'gitgraph-syntax-fix',
    priority: 140,
    diagramTypes: ['gitgraph']  // This is correct - gitgraph becomes 'gitgraph' in lowercase
  });

  // Add a preprocessor to fix XYChart excessive quotes
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'xychart' && !def.trim().startsWith('xychart')) {
      return def;
    }

    // Fix excessive quotes in xychart syntax
    return def.replace(/"{2,}/g, '"');
  }, {
    name: 'xychart-quotes-fix',
    priority: 140,
    diagramTypes: ['xychart']
  });

  // A bare x-axis band label is lexed as alphaNum tokens, so a time label
  // ("05:54:15") fails at the colon. Quote labels the lexer cannot read.
  // Registered for both header spellings: the type match is exact, and
  // `xychart-beta` normalises to itself.
  registerPreprocessor(
    (definition: string): string => quoteXychartAxisLabels(definition), {
    name: 'xychart-axis-label-quote',
    priority: 135,
    diagramTypes: ['xychart', 'xychart-beta']
  });

  // Add a preprocessor to fix flowchart line break issues
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      // Fix incomplete node definitions that end with newlines
      let processedDef = definition;

      // Fix nodes that have incomplete label definitions - ensure proper closing
      // processedDef = processedDef.replace(/(\w+)\[(?!")([^\]]*)\n/g, '$1["$2"]');

      // Ensure proper spacing around arrows
      processedDef = processedDef.replace(/(\w+)-->/g, '$1 -->');
      processedDef = processedDef.replace(/-->(\w+)/g, '--> $1');

      return processedDef;
    }, {
    name: 'flowchart-arrow-spacing-fix',
    priority: 195, // Slightly different priority to avoid conflicts
    diagramTypes: ['flowchart', 'graph']
  });
  // Fix malformed edge labels with embedded arrows  
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.startsWith('flowchart ') && !def.startsWith('graph ')) {
      return def;
    }

    let finalDef = def;

    // Fix malformed edge labels that cause parsing errors
    // Pattern: "D --> E{Attempts -->|Yes| F[" should be "D --> E{Attempts < 3?}\n    E -->|Yes| F["
    finalDef = finalDef.replace(/(\w+)\s*-->\s*(\w+)\{([^}]*?)-->\|([^|]+)\|\s*(\w+)\[/g,
      '$1 --> $2{$3}\n    $2 -->|$4| $5[');

    finalDef = finalDef.replace(/class\s+(\w+)\s+subgraph-(\w+)/g, 'class $1 subgraph_$2');

    // Also fix classDef with subgraph prefix
    finalDef = finalDef.replace(/classDef\s+subgraph-(\w+)/g, 'classDef style_$1');

    // Quote subgraph names that contain spaces or parentheses
    finalDef = finalDef.replace(/^(\s*subgraph\s+)([^{\n]+?)(\s*)$/gm, (match, subgraphKeyword, name, ending) => {
      const trimmedName = name.trim();

      // CRITICAL: Don't quote if the name already contains a display name in brackets
      // Pattern: SubgraphId["Display Name"] - this is already valid syntax
      if (trimmedName.includes('[') && trimmedName.includes(']')) {
        return match;
      }

      // CRITICAL: Don't quote if the name is already quoted
      if (trimmedName.startsWith('"') && trimmedName.endsWith('"')) {
        return match;
      }

      // Only quote if name contains spaces or parentheses AND is not already quoted
      if (trimmedName.includes(' ') || trimmedName.includes('(') || trimmedName.includes(')')) {
        return `${subgraphKeyword}"${trimmedName}"${ending}`;
      }
      return match;
    });

    // Ensure subgraph declarations are properly formatted:
    // insert the missing space in a genuinely glued keyword
    // ("subgraphCore" -> "subgraph Core"). This MUST be scoped tightly: the old
    // unanchored /subgraph(\w+)/g matched the letters "subgraph" anywhere,
    // including inside a legitimate node identifier such as `subgraph_entry`,
    // rewriting it to `subgraph _entry`. That stray `subgraph` token opened a
    // phantom nested cluster and hung dagre with zero SVG (D-167). Constrain to:
    //  - the start of a declaration line (mid-line edge endpoints untouched),
    //  - a name beginning with a LETTER (a leading `_`/digit is a snake_case id
    //    signal, never the keyword),
    //  - a line carrying no edge connector (an edge line is a node usage, not a
    //    subgraph declaration).
    finalDef = finalDef.replace(
      /^([ \t]*)subgraph([A-Za-z][\w-]*)(.*)$/gm,
      (match: string, indent: string, gluedName: string, rest: string) => {
        if (/(--|==|-\.|~~~|<--|-->|===)/.test(rest)) return match;
        return `${indent}subgraph ${gluedName}${rest}`;
      }
    );

    return finalDef;
  }, {
    name: 'flowchart-edge-label-fix',
    priority: 130,
    diagramTypes: ['flowchart', 'graph']
  });

  // REDUCED: Only add quotes when truly necessary, don't re-quote already quoted content
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.startsWith('flowchart ') && !def.startsWith('graph')) {
      return def;
    }

    console.log('🔍 SPECIAL-CHAR-GUARD: Checking for unquoted special characters');

    let finalDef = def;

    // CRITICAL: Skip double circles ((...)) and triple circles (((...))) with negative lookaheads
    // The content class excludes `"` so that the regex cannot reach past a
    // quoted label boundary.  Without this, `["text (7K LOC) more"]` gets
    // split at the `)` inside the quotes, corrupting the definition.
    finalDef = finalDef.replace(/(\w+)([\[\(])(?!\[|\()([^\]\)"]+)([\]\)])(?!\]|\))/g, (match, nodeId, open, content, close) => {
      // Skip subgraph display names
      const beforeMatch = finalDef.substring(Math.max(0, finalDef.indexOf(match) - 50), finalDef.indexOf(match));

      // Skip matches that fall inside an already-quoted node label.
      // e.g. D1["text server.py (7K LOC) more"] — the regex matches
      // `py(7K LOC)` where `py` is the tail of `server.py`.  Detect by
      // counting unmatched quotes before the match on the same line.
      const matchPos = finalDef.indexOf(match);
      const sol = finalDef.lastIndexOf('\n', matchPos) + 1;
      const preceding = finalDef.substring(sol, matchPos);
      if ((preceding.match(/"/g) || []).length % 2 === 1) {
        return match; // Inside a quoted string, leave it alone
      }

      if (beforeMatch.includes('subgraph')) {
        return match;
      }

      // CRITICAL: Skip content that's already properly quoted
      if (content.match(/^"[^"]*"$/)) {
        console.log(`🔍 SPECIAL-CHAR-GUARD: Already quoted, skipping: ${nodeId}${open}${content}${close}`);
        return match;
      }

      // Check for double-quoted content (from earlier bug)
      if (content.match(/^"{2,}.*"{2,}$/)) {
        // CRITICAL: Check if this is on a subgraph line
        const lineStart = finalDef.lastIndexOf('\n', finalDef.indexOf(match)) + 1;
        const currentLine = finalDef.substring(lineStart, finalDef.indexOf(match) + match.length);

        if (beforeMatch.includes('subgraph')) {
          console.log(`Skipping subgraph display name in special-char fix: ${nodeId}${open}${content}${close}`);
          return match;
        }
        console.log(`🔍 SPECIAL-CHAR-GUARD: ERROR - doubled quotes found after consolidator! ${match}`);
        return match; // This should never happen if consolidator ran first
      }

      // Fix bracket mismatches
      if ((open === '(' && close === ']') || (open === '[' && close === ')')) {
        return `${nodeId}[${content}]`;
      }

      // D-289: leave parallelogram / trapezoid shape tokens intact. For a
      // `[/…/]`, `[\…\]`, `[/…\]` or `[\…/]` node the content class above still
      // captures the leading/trailing slash-or-backslash delimiter; because the
      // `needsQuotes` test below matches `/`, quoting here would demote the node
      // to a plain rectangle whose label leaks the delimiters (w1-01
      // `Parse[/Parse request/]` -> `Parse["/Parse request/"]`). mermaid parses
      // these shapes natively, so return the shape token unchanged.
      if (open === '[' && /^[\/\\]/.test(content) && /[\/\\]$/.test(content)) {
        return match;
      }

      // Only add quotes if content has special chars AND isn't already quoted
      const needsQuotes = /[:<>\/\n&]|<br/.test(content);
      if (needsQuotes && !content.startsWith('"')) {
        const escapedContent = content.replace(/"/g, '#quot;').replace(/\n/g, '<br/>');
        console.log(`🔍 SPECIAL-CHAR-GUARD: Adding quotes: ${nodeId}${open}${content}${close}`);
        return `${nodeId}${open}"${escapedContent}"${close}`;
      }

      return match;
    });

    console.log('🔍 SPECIAL-CHAR-GUARD: Processing complete');
    return finalDef;
  }, {
    name: 'special-char-guard',
    priority: 135, // MUST run AFTER quote-consolidator (650)
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to fix spacing issues between subgraph end and style statements
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 SUBGRAPH-STYLE-SPACING: Fixing spacing between subgraph end and style statements');

      // Fix subgraph syntax - replace } with end and ensure proper spacing
      let result = definition;

      // Replace closing braces with 'end' for subgraphs
      result = result.replace(/(\s+)}\s*\n/g, '$1end\n');
      result = result.replace(/(\s+)}\s*$/g, '$1end');

      // Ensure proper line breaks between subgraph end and style statements
      result = result.replace(/(end\s*)(style\s+)/g, '$1\n    $2');

      console.log('🔍 SUBGRAPH-STYLE-SPACING: Processing complete');
      return result;
    }, {
    name: 'subgraph-style-spacing-fix',
    priority: 160, // Run after other structural fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor to clean arrow characters from edge labels
  registerPreprocessor(
    (def: string, type: string) => {
      let finalDef = def;

      // Fix nodes with "DONE" text by replacing quotes with escaped quotes
      finalDef = finalDef.replace(/\[([^"\]]*)"([^"\]]*)"([^"\]]*)\]/g, (match, before, quoted, after) => {
        // Replace with HTML entity quotes to avoid parsing issues
        return `[${before}"${quoted}"${after}]`;
      });

      return finalDef;
    }, {
    name: 'quoted-text-fix',
    priority: 125,
    diagramTypes: ['*']
  });

  // Add a specific preprocessor for complex flowcharts
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'flowchart' && !def.startsWith('flowchart') && !def.startsWith('graph')) {
      return def;
    }

    let finalDef = def;

    // Convert flowchart to graph LR if needed for better compatibility
    finalDef = finalDef.replace(/^flowchart\s+/m, 'graph ');

    // IMPORTANT: Remove any "note on link:" text that causes parsing errors
    finalDef = finalDef.replace(/note\s+on\s+link.*?:/gi, '%%note removed:');

    // Fix "Send DONE Marker" nodes that cause parsing errors
    finalDef = finalDef.replace(/\[Send\s+"DONE"\s+Marker\]/g, '[Send DONE Marker]');

    // Fix issues like `class X,Y,Z style --> class`
    // 1. Ensure `class` as a node ID is quoted.
    finalDef = finalDef.replace(/(\s+-->\s+)class(\s*;|\s*\[|\s*$|\s+-->)/gm, '$1"class"$2');
    // 2. Address `class X,Y,Z somenode` potentially being misparsed before `-->`
    // This is complex; a simpler fix is to ensure `class` keyword is not misinterpreted.
    // The main issue seems to be `--> class`.

    // Fix node references that cause parsing errors
    // Issue 2 fix: (?!\[)/(?!\]) lookarounds prevent this single-bracket rule
    // from matching the inner bracket of a `[[...]]` subroutine target (which
    // caused a doubled quote → `node""]]`).
    // Also skip labels that already start with a quote: the `[^\]]+` capture
    // stops at the FIRST unescaped `]`, so an already-quoted label containing
    // a literal `[`/`]` (e.g. `X["text iterations[] more"]`) gets truncated
    // mid-label (label = `"text iterations[`). Since that truncated fragment
    // still matches `/[\/\[\]]/`, it was being re-wrapped in a second pair of
    // quotes, corrupting the definition into `X[""text iterations["] more"]`
    // and leaving the rest of the label as a dangling, unparseable tail.
    finalDef = finalDef.replace(/(\w+)\s*-->\s*(\w+)\[(?!\[)([^\]]+)\](?!\])/g, (match, source, target, label) => {
      // Already-quoted labels are valid as-is; leave them untouched.
      if (label.startsWith('"')) {
        return match;
      }
      // If label contains special characters, quote it
      if (/[\/\[\]]/.test(label)) {
        return `${source} --> ${target}["${label}"]`;
      }
      return `${source} --> ${target}[${label}]`;
    });

    // Fix end nodes that cause parsing errors
    finalDef = finalDef.replace(/end\[([^\]]+)\]/g, 'endNode["$1"]');

    // Fix SendDone nodes that cause parsing errors
    finalDef = finalDef.replace(/SendDone\[([^\]]+)\]/g, 'sendDoneNode["$1"]');

    return finalDef;
  }, {
    name: 'flowchart-fix',
    priority: 120,
    diagramTypes: ['flowchart', 'graph']
  });

  // Add a preprocessor for requirement diagrams
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'requirement') {
      return def;
    }

    // Fix common syntax issues in requirement diagrams
    let lines = def.split('\n');
    let result: string[] = [];

    for (let i = 0; i < lines.length; i++) {
      let line = lines[i].trim();

      // Fix ID format
      if (line.match(/^\s*id:/i)) {
        line = line.replace(/id:\s*([^,]+)/, 'id: "$1"');
      }

      // Fix text format
      if (line.match(/^\s*text:/i)) {
        line = line.replace(/text:\s*([^,]+)/, 'text: "$1"');
      }

      result.push(line);
    }

    return result.join('\n');
  }, {
    name: 'requirement-diagram-fix',
    priority: 110,
    diagramTypes: ['requirement']
  });

  // Add a preprocessor for xychart diagrams
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'xychart') {
      return def;
    }

    // Fix common syntax issues in xychart diagrams
    let lines = def.split('\n');
    let result: string[] = [];

    for (let i = 0; i < lines.length; i++) {
      let line = lines[i].trim();

      // Fix array format
      if (line.includes('[') && line.includes(']')) {
        line = line.replace(/\[(.*?)\]/, '"[$1]"');
      }

      result.push(line);
    }

    return result.join('\n');
  }, {
    name: 'xychart-array-format-fix', // Rename to avoid duplicate
    priority: 110,
    diagramTypes: ['xychart']
  });

  // A dateFormat containing dayjs time-of-day tokens (H/h hours, m minutes,
  // s seconds) marks a time-based gantt (e.g. `dateFormat HH:mm:ss`). Task
  // fields in such charts legitimately contain colons ("04:20:00") and
  // second-durations ("0s"), both of which the numeric gantt fixups below
  // would corrupt — so those fixups gate themselves off for these charts.
  const isTimeBasedGanttFormat = (ganttDef: string): boolean => {
    const dfMatch = ganttDef.match(/^\s*dateFormat\s+(\S.*)$/m);
    return !!dfMatch && /[Hhms]/.test(dfMatch[1]);
  };

  // Gantt task-label colon fix. Mermaid's gantt parser splits a task line at
  // the FIRST colon: text before it is the label, text after it is the
  // comma-separated task data. A colon inside the label ("Gap: launch to
  // next cycle :done, gap, 2026-10-20, 163d") pushes the label remainder
  // into the data list, parseData() sees four fields, falls through without
  // setting startTime, and compileTask() throws
  //   TypeError: Cannot read properties of undefined (reading 'type')
  // which surfaces as an empty SVG. Substitute a fullwidth colon (U+FF1A)
  // for every colon that precedes the real label/data separator.
  //
  // The separator is the first colon whose remainder is a plausible data
  // section: it contains a comma, and after stripping leading tags the way
  // getTaskTags does there are 1-3 fields left. A time value inside the data
  // section ("10:30") can never win because the earlier, real separator is
  // found first; a line with no comma-separated data ("Note: see the doc")
  // has no separator and is left alone for later passes.
  //
  // Must run before every other gantt pass (they all use indexOf(':')).
  const GANTT_TASK_TAGS = new Set(['active', 'done', 'crit', 'milestone', 'vert']);
  const GANTT_DIRECTIVE_RE =
    /^(?:%%|(?:gantt|title|dateFormat|axisFormat|tickInterval|todayMarker|excludes|includes|section|weekday|weekend|inclusiveEndDates|topAxis|displayMode|accTitle|accDescr)\b)/;
  const ganttDataSectionIsPlausible = (remainder: string): boolean => {
    if (!remainder.includes(',')) return false;
    const fields = remainder.split(',').map(f => f.trim());
    while (fields.length > 0 && GANTT_TASK_TAGS.has(fields[0].toLowerCase())) {
      fields.shift();
    }
    return fields.length >= 1 && fields.length <= 3;
  };
  registerPreprocessor((def: string, type: string) => {
    if (type.toLowerCase() !== 'gantt') {
      return def;
    }
    const lines = def.split('\n');
    let changed = false;
    const out = lines.map(line => {
      const trimmed = line.trim();
      if (!trimmed || GANTT_DIRECTIVE_RE.test(trimmed)) {
        return line;
      }
      const firstColon = trimmed.indexOf(':');
      if (firstColon === -1) {
        return line;
      }
      // Fast path: the first colon already yields a plausible data section,
      // so the label is colon-free and nothing needs rewriting.
      if (ganttDataSectionIsPlausible(trimmed.substring(firstColon + 1))) {
        return line;
      }
      let sep = -1;
      for (let i = trimmed.indexOf(':', firstColon + 1); i !== -1; i = trimmed.indexOf(':', i + 1)) {
        if (ganttDataSectionIsPlausible(trimmed.substring(i + 1))) {
          sep = i;
          break;
        }
      }
      if (sep === -1) {
        return line;
      }
      const indent = line.substring(0, line.indexOf(trimmed));
      const label = trimmed.substring(0, sep).replace(/:/g, '\uFF1A');
      changed = true;
      return indent + label + trimmed.substring(sep);
    });
    return changed ? out.join('\n') : def;
  }, {
    name: 'gantt-label-colon-fix',
    priority: 135,
    diagramTypes: ['gantt']
  });

  // Gantt year-offset preprocessor: detect charts using bare year values
  // (e.g., `dateFormat YYYY` with tasks like `:done, 0100, 0250`) and offset
  // small years into a range that JavaScript's Date can handle correctly.
  // Embeds a `%% gantt-year-offset: N` comment so the post-render step can
  // fix axis labels back to the original values.
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'gantt' && !def.trim().startsWith('gantt')) {
      return def;
    }

    // Only applies when dateFormat is YYYY (bare years)
    if (!/dateFormat\s+YYYY\s*$/m.test(def)) {
      return def;
    }

    // Collect all year-like numbers from task lines
    const lines = def.split('\n');
    const yearValues: number[] = [];
    const taskLineIndices: number[] = [];

    for (let i = 0; i < lines.length; i++) {
      const trimmed = lines[i].trim();
      if (!trimmed || trimmed.startsWith('gantt') || trimmed.startsWith('title') ||
          trimmed.startsWith('dateFormat') || trimmed.startsWith('axisFormat') ||
          trimmed.startsWith('section') || trimmed.startsWith('%%') ||
          trimmed.startsWith('tickInterval')) {
        continue;
      }
      if (!trimmed.includes(':')) continue;

      const colonIdx = trimmed.indexOf(':');
      const parts = trimmed.substring(colonIdx + 1).split(',').map(p => p.trim());
      for (const p of parts) {
        const n = parseInt(p, 10);
        if (!isNaN(n) && /^\d{3,4}$/.test(p)) {
          yearValues.push(n);
        }
      }
      taskLineIndices.push(i);
    }

    if (yearValues.length === 0) return def;

    // Determine if offset is needed (years < 1000 break JS Date)
    const minYear = Math.min(...yearValues);
    if (minYear >= 1000) return def;

    const OFFSET = 2000;
    console.log(`🔍 GANTT-YEAR-OFFSET: Detected years < 1000 (min=${minYear}), offsetting by +${OFFSET}`);

    const result: string[] = [];
    for (let i = 0; i < lines.length; i++) {
      const trimmed = lines[i].trim();

      // Replace dateFormat YYYY with YYYY-MM-DD for reliable parsing
      if (/^\s*dateFormat\s+YYYY\s*$/.test(lines[i])) {
        result.push(lines[i].replace(/dateFormat\s+YYYY/, 'dateFormat YYYY-MM-DD'));
        continue;
      }

      if (!taskLineIndices.includes(i)) {
        result.push(lines[i]);
        continue;
      }

      // Offset year values in task lines, converting bare YYYY to YYYY-01-01
      const colonIdx = trimmed.indexOf(':');
      const taskName = trimmed.substring(0, colonIdx);
      const afterColon = trimmed.substring(colonIdx + 1);
      const offsetParts = afterColon.split(',').map(p => {
        const t = p.trim();
        const n = parseInt(t, 10);
        if (!isNaN(n) && /^\d{3,4}$/.test(t)) {
          return ` ${String(n + OFFSET).padStart(4, '0')}-01-01`;
        }
        return p;
      });
      result.push(`    ${taskName}    :${offsetParts.join(',')}`);
    }

    // Prepend offset marker so post-render can fix axis labels
    const markerLine = `%% gantt-year-offset: ${OFFSET}`;
    const ganttIdx = result.findIndex(l => l.trim().startsWith('gantt'));
    if (ganttIdx >= 0) {
      result.splice(ganttIdx + 1, 0, `    ${markerLine}`);
    }

    console.log('🔍 GANTT-YEAR-OFFSET: Preprocessing complete');
    return result.join('\n');
  }, {
    name: 'gantt-year-offset-fix',
    priority: 130,
    diagramTypes: ['gantt']
  });

  // A colon inside a gantt task name ends the name early ("In service (from
  // 04:29) :10-10 02:16, ..." -> "Invalid date:29) :..."). Escape name colons
  // to #58; before any other gantt pass tries to read the task data.
  registerPreprocessor(
    (definition: string): string => {
      return escapeGanttTaskNameColons(definition);
    }, {
    name: 'gantt-task-name-colon-escape',
    priority: 140, // Before gantt-year-offset-fix (130) and the task-definition fix
    diagramTypes: ['gantt']
  });

  // Add a preprocessor to fix Gantt diagram task definition issues
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'gantt' && !def.trim().startsWith('gantt')) {
      return def;
    }

    // Skip if already handled by the year-offset preprocessor
    if (def.includes('gantt-year-offset:')) {
      console.log('🔍 GANTT-FIX: Skipping — already processed by gantt-year-offset-fix');
      return def;
    }

    // Time-of-day charts (dateFormat HH:mm:ss / HH:mm) are already valid
    // mermaid: dayjs parses "04:20:06" against the format, defaulting the
    // date to today. The heuristics below misread them — parseInt("04:20:00")
    // yields 4, so a 2-field time task was classified "simple numeric" and
    // rewritten to a 2024-01-01 date that HH:mm:ss cannot parse, collapsing
    // every bar onto the today-marker on a years-wide axis. Leave them alone.
    if (isTimeBasedGanttFormat(def)) {
      console.log('🔍 GANTT-FIX: time-based dateFormat — chart is valid as-is, skipping');
      return def;
    }

    // Check if the Gantt chart already has properly formatted tasks
    const hasProperTaskFormat = /:\s*\w+,\s*\w+,\s*\d{4}-\d{2}-\d{2},\s*\d+d/.test(def);
    if (hasProperTaskFormat) {
      console.log('🔍 GANTT-FIX: Tasks already properly formatted, skipping preprocessing');
      return def; // Skip preprocessing for properly formatted Gantt charts
    }

    console.log('🔍 GANTT-FIX: Processing gantt diagram task definitions');

    let processedDef = def;

    // Mermaid's gantt parser expects very specific task format
    // The error "Cannot read properties of undefined (reading 'type')" happens when
    // Handle dateFormat X (Unix timestamps / numeric offsets).
    // Mermaid's Gantt parser has poor support for dateFormat X with
    // bare numeric values.  Convert numeric start/end pairs into
    // relative YYYY-MM-DD tasks where each unit maps to one day.
    const isDateFormatX = /dateFormat\s+X\s*$/m.test(processedDef);
    if (isDateFormatX) {
      console.log('🔍 GANTT-FIX: Detected dateFormat X — converting numeric tasks to dates');

      const lines = processedDef.split('\n');
      const resultLines: string[] = [];
      let taskId = 0;
      // Collect all numeric values to find the baseline offset
      const allNums: number[] = [];
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed.includes(':') || trimmed.startsWith('gantt') ||
            trimmed.startsWith('title') || trimmed.startsWith('dateFormat') ||
            trimmed.startsWith('axisFormat') || trimmed.startsWith('section') ||
            trimmed.startsWith('%%') || trimmed.startsWith('tickInterval')) {
          continue;
        }
        const colonIdx = trimmed.indexOf(':');
        const parts = trimmed.substring(colonIdx + 1).split(',').map(p => p.trim());
        for (const p of parts) {
          const n = parseInt(p, 10);
          if (!isNaN(n) && /^\d+$/.test(p)) allNums.push(n);
        }
      }
      const baseOffset = allNums.length > 0 ? Math.min(...allNums) : 0;
      // Scale factor: if max range > 3650, compress so chart stays reasonable
      const maxRange = allNums.length > 0 ? Math.max(...allNums) - baseOffset : 1;
      const scale = maxRange > 3650 ? 3650 / maxRange : 1;

      for (const line of lines) {
        const trimmed = line.trim();

        // Replace dateFormat X with YYYY-MM-DD
        if (/^\s*dateFormat\s+X\s*$/.test(line)) {
          resultLines.push(line.replace(/dateFormat\s+X/, 'dateFormat YYYY-MM-DD'));
          continue;
        }
        // Replace axisFormat %s with date format
        if (/^\s*axisFormat\s+%s\s*$/.test(line)) {
          resultLines.push(line.replace(/axisFormat\s+%s/, 'axisFormat %Y-%m-%d'));
          continue;
        }

        // Skip non-task lines
        if (!trimmed.includes(':') || trimmed.startsWith('gantt') ||
            trimmed.startsWith('title') || trimmed.startsWith('dateFormat') ||
            trimmed.startsWith('axisFormat') || trimmed.startsWith('section') ||
            trimmed.startsWith('%%') || trimmed.startsWith('tickInterval')) {
          resultLines.push(line);
          continue;
        }

        // Parse task: "TaskName : start, end" or "TaskName : status, id, start, end"
        const colonIdx = trimmed.indexOf(':');
        const taskName = trimmed.substring(0, colonIdx).trim();
        const afterColon = trimmed.substring(colonIdx + 1);
        const parts = afterColon.split(',').map(p => p.trim());

        // Extract numeric start/end (last two numeric values)
        const nums = parts.map(p => parseInt(p, 10)).filter(n => !isNaN(n));
        if (nums.length >= 2) {
          const rawStart = nums[nums.length - 2];
          const rawEnd = nums[nums.length - 1];
          const dayStart = Math.round((rawStart - baseOffset) * scale);
          const dayDuration = Math.max(1, Math.round((rawEnd - rawStart) * scale));
          // Convert to date relative to 2024-01-01
          const startDate = new Date(2024, 0, 1 + dayStart);
          const yyyy = startDate.getFullYear();
          const mm = String(startDate.getMonth() + 1).padStart(2, '0');
          const dd = String(startDate.getDate()).padStart(2, '0');
          taskId++;
          resultLines.push(`    ${taskName}    :t${taskId}, ${yyyy}-${mm}-${dd}, ${dayDuration}d`);
        } else {
          resultLines.push(line);
        }
      }

      console.log('🔍 GANTT-FIX: Converted ' + taskId + ' numeric tasks to date format');
      return resultLines.join('\n');
    }

    // the task object structure is malformed. Let's ensure proper task format.

    // First, ensure we have proper section structure
    if (!processedDef.includes('section ')) {
      console.log('🔍 GANTT-FIX: Adding missing section structure');
      const lines = processedDef.split('\n');
      const hasTitle = lines.some(line => line.trim().startsWith('title'));
      const titleIndex = hasTitle ? lines.findIndex(line => line.trim().startsWith('title')) : 0;

      // Insert a default section after title/dateFormat lines
      const insertIndex = Math.max(titleIndex + 1, 3);
      lines.splice(insertIndex, 0, '    section Tasks');
      processedDef = lines.join('\n');
    }

    // Replace dateFormat X with a standard date format
    // But handle different types of data appropriately
    if (processedDef.includes('dateFormat X') || processedDef.includes('dateFormat  X')) {

      // Check if this uses hour/minute formats (like "1h", "30m") 
      const usesTimeFormat = processedDef.match(/:\s*\w+,\s*\w+,\s*\d*[hm]/);

      if (usesTimeFormat) {
        console.log('🔍 GANTT-FIX: Detected time-based gantt chart, using appropriate format');
        // For hour/minute based charts, convert to a format Mermaid can actually parse
        // dateFormat X with time strings like "1h" doesn't work - convert to numeric minutes
        processedDef = processedDef.replace(/dateFormat\s+X/g, 'dateFormat X');

        // Keep the time axis format but we'll convert the times to minutes
        // This allows Mermaid to parse the timeline as minute offsets
        console.log('🔍 GANTT-FIX: Converting time strings to minute numbers for Mermaid compatibility');
      } else {
        // For large timestamp charts, convert to date format
        console.log('🔍 GANTT-FIX: Replacing Unix timestamp dateFormat with YYYY-MM-DD');
        processedDef = processedDef.replace(/dateFormat\s+X/g, 'dateFormat YYYY-MM-DD');

        // Also update axisFormat to match
        if (processedDef.includes('axisFormat %s')) {
          processedDef = processedDef.replace(/axisFormat %s/g, 'axisFormat %Y-%m-%d');
        }
      }
    }

    // CRITICAL: Convert all tasks to use simple relative format
    // This avoids the complex date parsing that's causing the "type" error
    const lines = processedDef.split('\n');
    const fixedLines: string[] = [];
    let taskCounter = 1;

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const trimmed = line.trim();

      // Skip non-task lines
      if (!trimmed || trimmed.startsWith('gantt') || trimmed.startsWith('title') ||
        trimmed.startsWith('dateFormat') || trimmed.startsWith('axisFormat') ||
        trimmed.startsWith('section') || trimmed.startsWith('%%')) {
        fixedLines.push(line);
        continue;
      }

      // Process task lines
      if (trimmed.includes(':')) {
        // Check if this is already a properly formatted task
        const properTaskMatch = trimmed.match(/^(.+):\s*(\w+),\s*(\w+),\s*(\d{4}-\d{2}-\d{2}),\s*(\d+d)$/);
        if (properTaskMatch) {
          console.log(`🔍 GANTT-FIX: Task already properly formatted: ${trimmed}`);
          fixedLines.push(line);
          continue;
        }

        const colonIndex = trimmed.indexOf(':');
        const taskName = trimmed.substring(0, colonIndex).trim();
        const taskDef = trimmed.substring(colonIndex + 1).trim();

        // Parse task definition
        const taskDefParts = taskDef.split(',').map(p => p.trim());

        // Handle simplified format: TaskName: start, end (only 2 parameters)
        if (taskDefParts.length === 2 && !isNaN(parseInt(taskDefParts[0])) && !isNaN(parseInt(taskDefParts[1]))) {
          console.log(`🔍 GANTT-FIX: Converting simple numeric format for task: ${taskName}`);

          const startNum = parseInt(taskDefParts[0]);
          const endNum = parseInt(taskDefParts[1]);
          const duration = Math.max(1, endNum - startNum);

          if (taskCounter === 1) {
            fixedLines.push(`    ${taskName}    :done, t${taskCounter}, 2024-01-01, ${duration}d`);
          } else {
            fixedLines.push(`    ${taskName}    :done, t${taskCounter}, after t${taskCounter - 1}, ${duration}d`);
          }
          taskCounter++;
          continue;
        }

        if (taskDefParts.length >= 3) {
          // G-24 / D-176: a task with 3+ comma-fields that was not caught by
          // the 4-field `properTaskMatch` above (e.g. the valid 3-field forms
          // `id, 2024-03-01, 5d` or `id, after x, 3d`, or a `milestone, after
          // x, 0d`) is ALREADY valid mermaid. Preserve it verbatim. The prior
          // stub left this branch empty, which silently DROPPED every such task
          // — a gantt with no dateFormat (default injected above) then rendered
          // title + sections with ZERO bars. Keeping the line is the fix.
          fixedLines.push(line);
          continue;
        } else {
          // Handle incomplete tasks
          console.log(`🔍 GANTT-FIX: Adding default format for incomplete task: ${taskName}`);
          const id = `t${taskCounter}`;
          fixedLines.push(`    ${taskName}    :done, ${id}, 2024-01-01, 1d`);
          taskCounter++;
        }
      } else {
        fixedLines.push(line);
      }
    }

    const result = fixedLines.join('\n');
    console.log('🔍 GANTT-FIX: Processing complete');
    return result;
  }, {
    name: 'gantt-task-definition-fix',
    diagramTypes: ['gantt']
  });

  // Add a preprocessor to enhance packet diagram colors for dark mode
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (!definition.trim().startsWith('packet')) {
        return definition;
      }

      console.log('🎨 PACKET-DARK-MODE-PREP: Adding dark mode color enhancements to packet diagram');

      // Note: Mermaid packet diagrams don't support inline color customization in the definition
      // The actual color fixes need to happen post-render via SVG manipulation
      // This preprocessor just validates the definition is well-formed

      return definition;
    }, {
    name: 'packet-dark-mode-prep',
    priority: 120,
    diagramTypes: ['packet', 'packet-beta']
  });

  // Register a default error handler specifically for packet diagrams
  registerErrorHandler((error: Error, context: ErrorContext) => {
    if (!context.definition.trim().startsWith('packet')) {
      return false; // Not a packet diagram, let other handlers deal with it
    }

    console.log('🎨 PACKET-ERROR: Packet diagram rendering failed:', error.message);

    // Let the default handler show the error
    return false;
  }, {
    name: 'packet-error-handler',
    priority: 100,
    errorTypes: ['*']
  });

  // Add comprehensive block diagram node label fixer
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('block')) {
      return def;
    }

    console.log('🔍 BLOCK-COMPREHENSIVE-FIX: Processing block diagram node labels');

    let result = def;

    // Fix the exact pattern causing lexical error: M["("PostgreSQL<br/>Primary DB")"]
    result = result.replace(/(\w+)\["?\("([^"]+?)<br\/>([^"]+?)"\)/g, '$1["$2 $3"]');

    // Fix other malformed patterns
    result = result.replace(/\["?\("([^"]+)"\)/g, '["$1"]');
    result = result.replace(/\[""([^"]+)""\]/g, '["$1"]');

    console.log('🔍 BLOCK-COMPREHENSIVE-FIX: Processing complete');
    return result;
  }, {
    name: 'block-advanced-node-fix', // Rename duplicate
    priority: 325, // Higher than existing block fix
    diagramTypes: ['block']
  });

  // Add a preprocessor to fix block diagram node label issues
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('block')) {
      return def;
    }

    console.log('🔍 BLOCK-DIAGRAM-FIX: Processing block diagram node labels');

    let result = def;

    // Fix problematic parentheses in node labels like ["("PostgreSQL...]
    // Replace with proper format: ["PostgreSQL"]
    result = result.replace(/\["?\(["`]([^"`)]+)["`]([^"]*)["`]\]/g, '["$1$2"]');

    // Fix malformed parentheses in labels
    result = result.replace(/\["?\("([^"]+)"([^"]*?)"\]/g, '["$1$2"]');

    // Fix double quotes and parentheses combinations
    result = result.replace(/\["\("([^"]+)<br\/>([^"]+)"\)/g, '["$1 $2"]');

    console.log('🔍 BLOCK-DIAGRAM-FIX: Processing complete');
    return result;
  }, {
    name: 'block-basic-node-label-fix', // Rename to be more specific
    priority: 320,
    diagramTypes: ['block']
  });

  // Add a more comprehensive class diagram relationship fixer
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('classDiagram')) {
      return def;
    }

    console.log('🔍 CLASS-CARDINALITY-FIX: Processing class diagram cardinality relationships');

    let result = def;

    // CRITICAL: Fix cardinality relationships like ||--o{ that cause lexical errors
    const cardinalityPatterns = [
      { pattern: /\|\|--o\{/g, replacement: '||--o{' }, // This pattern is actually valid, need to check context
      { pattern: /(\w+)\s+\|\|--o\{\s+(\w+)\s*:\s*(.+)/g, replacement: '$1 ||--o{ $2 : $3' },
      { pattern: /(\w+)\s+\|\|--\|\|\s*\{\s+(\w+)/g, replacement: '$1 ||--o{ $2' },
      { pattern: /\|\|--\|\|\{/g, replacement: '||--o{' },
      { pattern: /\|\|--\|\|/g, replacement: '-->' }, // Fallback for invalid double pipes
    ];

    cardinalityPatterns.forEach(({ pattern, replacement }) => {
      const beforeCount = (result.match(pattern) || []).length;
      if (beforeCount > 0) {
        result = result.replace(pattern, replacement);
        console.log(`🔍 CLASS-CARDINALITY-FIX: Fixed ${beforeCount} instances of ${pattern.source}`);
      }
    });

    // Fix the specific "User ||--o{ Role : has" error by ensuring proper spacing
    result = result.replace(/(\w+)\s+\|\|--o\{\s+(\w+)\s*:\s*(.+?)(\s*)$/gm, '$1 ||--o{ $2 : $3$4');

    console.log('🔍 CLASS-CARDINALITY-FIX: Processing complete');
    return result;
  }, {
    name: 'class-cardinality-relationship-fix',
    priority: 510, // Highest priority to fix before other class processors
    diagramTypes: ['classdiagram']
  });

  // Add a more comprehensive class diagram relationship fixer  
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('classDiagram')) {
      return def;
    }

    console.log('🔍 CLASS-COMPREHENSIVE-FIX: Processing class diagram relationships');

    let result = def;

    // CRITICAL: Fix all invalid relationship patterns
    const invalidPatterns = [
      { pattern: /\|\|--\|\|/g, replacement: '-->' },
      { pattern: /\|\|\s*--\s*\|\|/g, replacement: '-->' },
      { pattern: /\|\|-->/g, replacement: '-->' },
      { pattern: /--\|\|/g, replacement: '-->' },
      { pattern: /<\|\|--\|\|>/g, replacement: '<-->' },
      { pattern: /\|\|==\|\|/g, replacement: '-->' },
      { pattern: /\|\|\.\.>\|\|/g, replacement: '..>' },
      { pattern: /\|\|<\.\.\|\|/g, replacement: '<..' },
    ];

    invalidPatterns.forEach(({ pattern, replacement }) => {
      const beforeCount = (result.match(pattern) || []).length;
      if (beforeCount > 0) {
        result = result.replace(pattern, replacement);
        console.log(`🔍 CLASS-COMPREHENSIVE-FIX: Fixed ${beforeCount} instances of ${pattern.source}`);
      }
    });

    // Fix relationship lines that have extra syntax
    result = result.replace(/(\w+)\s+(\|\|--\|\||\|\|-\|\||--\|\|--)\s+(\w+)/g, '$1 --> $3');

    console.log('🔍 CLASS-COMPREHENSIVE-FIX: Processing complete');
    return result;
  }, {
    name: 'class-invalid-relationship-fix',
    priority: 500, // Highest priority to fix before other processors
    diagramTypes: ['classdiagram']
  });

  // Split Note lines that contain block keywords after <br/> tags.
  // LLMs sometimes generate "Note over X: text<br/>rect rgb(...)" on a single line.
  // Mermaid treats the entire thing as Note content, so the subsequent "end"
  // has no matching block opener and causes a parse error.
  registerPreprocessor(
    (def: string, type: string) => {
      if (!def.trim().startsWith('sequenceDiagram')) {
        return def;
      }

      const blockKeywords = /^(rect|loop|alt|opt|par|critical|break)\b/;
      const lines = def.split('\n');
      const result: string[] = [];
      // Matches standalone block keywords anywhere in text (for inline neutralization)
      const inlineBlockKeywords = /\b(break|loop|alt|opt|par|critical|rect)\b/g;

      for (const line of lines) {
        const trimmed = line.trim();
        // Only process Note lines that contain <br/> followed by a block keyword
        if (/^Note\s/.test(trimmed) && /<br\/?>/i.test(trimmed)) {
          const brParts = trimmed.split(/<br\/?>/i);
          const lastPart = brParts[brParts.length - 1].trim();
          if (blockKeywords.test(lastPart)) {
            // Reconstruct the Note without the trailing block keyword
            const notePart = brParts.slice(0, -1).join('<br/>');
            const indent = line.match(/^\s*/)?.[0] || '';
            result.push(`${indent}${notePart}`);
            result.push(`${indent}${lastPart}`);
            continue;
          }
        }

        // Neutralize block keywords that appear inline within Note text content.
        // Mermaid's sequence diagram lexer does not accept semicolons or certain
        // keywords in Note text — they produce INVALID tokens and parse errors
        // (e.g. "default: break;" triggers INVALID on the semicolon).
        // Sanitize by stripping semicolons and neutralizing block keywords.
        if (/^Note\s/.test(trimmed)) {
          const colonIdx = line.indexOf(':');
          if (colonIdx !== -1) {
            const prefix = line.substring(0, colonIdx + 1);
            let safeText = line.substring(colonIdx + 1);
            // Strip semicolons — INVALID tokens in sequence diagram lexer
            safeText = safeText.replace(/;/g, ',');
            // Neutralize block keywords with zero-width space
            safeText = safeText.replace(inlineBlockKeywords, (m) => m[0] + '\u200B' + m.slice(1));
            if (safeText !== line.substring(colonIdx + 1)) {
              result.push(prefix + safeText);
              continue;
            }
          }
        }
        result.push(line);
      }

      return result.join('\n');
    }, {
    name: 'sequence-note-block-keyword-split',
    priority: 610, // Run before CRITICAL-SEQUENCE-FIX (590) and note-formatter (300)
    diagramTypes: ['sequencediagram']
  });

  // Add a comprehensive sequence diagram alt/else block fixer
  registerPreprocessor(
    (def: string, type: string) => {
      if (!def.trim().startsWith('sequenceDiagram')) {
        return def;
      }

      console.log('🔍 CRITICAL-SEQUENCE-FIX: Processing comprehensive sequence diagram alt/else/critical structure');

      const lines = def.split('\n');
      const result: string[] = [];
      let inAltBlock = false;
      let inCriticalBlock = false;
      let inParBlock = false;
      let inRectBlock = false;
      let blockDepth = 0;
      let hasElseInCurrentBlock = false;
      let hasBreakInCurrentBlock = false;

      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const trimmed = line.trim();

        // CRITICAL: Handle option statements - they can only be in critical blocks, not alt blocks
        if (trimmed.startsWith('option ')) {
          if (inCriticalBlock) {
            result.push(line); // Valid option in critical block
            continue;
          } else {
            // Convert invalid option to else in alt blocks
            console.log(`🔍 CRITICAL-SEQUENCE-FIX: Converting invalid option to else: "${trimmed}"`);
            const indentation = line.match(/^\s*/)?.[0] || '';
            if (inAltBlock && !hasElseInCurrentBlock) {
              result.push(`${indentation}else`);
              hasElseInCurrentBlock = true;
            }
            continue;
          }
        }

        // Track block starts
        if (trimmed.startsWith('alt ')) {
          inAltBlock = true;
          blockDepth++;
          hasElseInCurrentBlock = false;
          hasBreakInCurrentBlock = false;
          result.push(line);
          continue;
        }

        if (trimmed.startsWith('critical ')) {
          inCriticalBlock = true;
          blockDepth++;
          hasElseInCurrentBlock = false;
          hasBreakInCurrentBlock = false;
          result.push(line);
          continue;
        }

        if (trimmed.startsWith('par ')) {
          inParBlock = true;
          blockDepth++;
          result.push(line);
          continue;
        }

        // Track rect/loop/opt/break blocks (they use end but don't have else/option)
        if (trimmed.startsWith('rect ') || trimmed === 'rect' ||
            trimmed.startsWith('loop ') ||
            trimmed.startsWith('opt ') ||
            trimmed.startsWith('break ')) {
          if (trimmed.startsWith('rect')) {
            inRectBlock = true;
          }
          blockDepth++;
          result.push(line);
          continue;
        }

        // Track block ends
        if (trimmed === 'end' && blockDepth > 0) {
          blockDepth--;
          if (blockDepth === 0) {
            inAltBlock = false;
            inCriticalBlock = false;
            inParBlock = false;
            inRectBlock = false;
            hasElseInCurrentBlock = false;
          }
          hasBreakInCurrentBlock = false;
          result.push(line);
          continue;
        }

        // Handle 'and' in par blocks
        if (inParBlock && trimmed === 'and') {
          result.push(line);
          continue;
        }

        // Handle 'option' in critical blocks
        if (inCriticalBlock && trimmed.startsWith('option ')) {
          result.push(line);
          continue;
        }

        // Handle break statements - they terminate the current alt path
        if (inAltBlock && trimmed.startsWith('break ')) {
          hasBreakInCurrentBlock = true;
          result.push(line);
          continue;
        }

        // CRITICAL: Fix problematic 'else' statements
        if (inAltBlock && trimmed.startsWith('else ')) {
          const indentation = line.match(/^\s*/)?.[0] || '';

          if (hasBreakInCurrentBlock) {
            // Cannot have else after break - skip it entirely
            console.log(`🔍 CRITICAL-SEQUENCE-FIX: Skipping else after break: "${trimmed}"`);
            continue;
          } else if (!hasElseInCurrentBlock) {
            // D-149: `else <condition>` is VALID mermaid sequence syntax -- the
            // trailing text is the branch's guard label and mermaid renders it
            // in the else divider. An earlier version of this pass rewrote it to
            // a bare `else`, silently DROPPING the second branch's condition
            // (e.g. `else short` -> `else`), so the reader could no longer tell
            // what the alternate path was conditioned on. Preserve the line as
            // authored (label and indentation intact).
            result.push(line);
            hasElseInCurrentBlock = true;
          } else {
            // Convert additional else to a note to preserve logic
            result.push(`${indentation}Note over DB: Alternative path`);
          }
          continue;
        }

        // Handle standalone 'else' in alt blocks - ensure proper indentation
        if (inAltBlock && trimmed === 'else') {
          if (hasBreakInCurrentBlock) {
            // Cannot have else after break - convert to a note
            const indentation = line.match(/^\s*/)?.[0] || '';
            result.push(`${indentation}Note over DB: Break terminated this path`);
          } else if (!hasElseInCurrentBlock) {
            const indentation = line.match(/^\s*/)?.[0] || '';
            // Ensure proper indentation (at least 4 spaces for sequence diagrams)
            if (indentation.length < 4) {
              result.push('    else');
            } else {
              result.push(line);
            }
            hasElseInCurrentBlock = true;
          } else {
            // Skip duplicate else, convert to note
            const indentation = line.match(/^\s*/)?.[0] || '';
            result.push(`${indentation}Note over DB: Alternative path`);
          }
          continue;
        }

        // Default: add the line as-is
        result.push(line);
      }

      console.log('🔍 CRITICAL-SEQUENCE-FIX: Processing complete');
      return result.join('\n');
    }, {
    name: 'sequence-comprehensive-else-fix',
    priority: 590, // Very high priority
    diagramTypes: ['sequencediagram']
  });

  // Close sequence-diagram blocks the model left open.
  //
  // alt/opt/loop/par/critical/break/rect/box all require a terminating `end`.
  // When one is missing, the mermaid sequence parser does not report "expected
  // end" -- it reports an arrow-expected error against the LAST message line
  // in the block ("Expecting 'SOLID_OPEN_ARROW', ... got 'TXT'"), which sends
  // debugging at that message instead of at the unclosed block. Verified
  // against mermaid 11.15: the identical definition parses cleanly once the
  // trailing `end` is present.
  //
  // Runs near-last (low priority) so it sees the `end` lines every earlier
  // pass has added or removed, and so a diagram still streaming in renders
  // progressively rather than erroring until its closer arrives.
  registerPreprocessor(
    (def: string, _type: string) => {
      if (!def.trim().startsWith('sequenceDiagram')) {
        return def;
      }

      // Openers must be the FIRST token on the line: message text such as
      // `A->>B: loop until done` is prose, not a block.
      const OPENER = /^(?:alt|opt|loop|par|critical|break|rect|box)\b/;
      const CLOSER = /^end\b;?$/;

      const openIndents: string[] = [];
      for (const line of def.split('\n')) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith('%%')) {
          continue;
        }
        if (CLOSER.test(trimmed)) {
          openIndents.pop(); // Stray `end` with nothing open: left alone.
          continue;
        }
        if (OPENER.test(trimmed)) {
          openIndents.push(line.match(/^\s*/)?.[0] ?? '    ');
        }
      }

      if (openIndents.length === 0) {
        return def;
      }

      console.warn(
        `🔧 SEQUENCE-AUTO-CLOSE: ${openIndents.length} unclosed block(s) ` +
        `(alt/opt/loop/par/critical/break/rect/box). Appending the missing ` +
        `'end' so the diagram parses; mermaid would otherwise report an ` +
        `arrow-expected error against the last message in the block.`,
      );

      // Innermost block closes first, each at its own opener's indentation.
      const closers = openIndents
        .slice()
        .reverse()
        .map(indent => `${indent}end`);

      return def.replace(/\s+$/, '') + '\n' + closers.join('\n');
    }, {
    name: 'sequence-auto-close-blocks',
    priority: 5, // Near-last: must observe every other pass's `end` edits.
    diagramTypes: ['sequencediagram']
  });

  // Add a preprocessor to fix Timeline diagram syntax issues
  registerPreprocessor((def: string, type: string) => {
    // preprocessDefinition resolves the type (skipping %% directives) before
    // dispatch, so the argument is authoritative; no prefix re-detection.
    if (type.toLowerCase() !== 'timeline') {
      return def;
    }

    // Fix timeline diagram syntax issues
    let lines = def.split('\n');
    let result: string[] = [];

    for (let line of lines) {
      let trimmedLine = line.trim();

      // Skip empty lines
      if (!trimmedLine) {
        continue;
      }

      // Handle timeline header
      if (trimmedLine.startsWith('timeline')) {
        result.push(trimmedLine);
        continue;
      }

      // Handle title
      if (trimmedLine.startsWith('title ')) {
        result.push('    ' + trimmedLine);
        continue;
      }

      // Handle sections
      if (trimmedLine.startsWith('section ')) {
        result.push('    ' + trimmedLine);
        continue;
      }

      // Handle "period : event [: event ...]" lines. These may appear at the
      // top level as well as inside a section, so no section gate.
      //
      // Mermaid's timeline lexer defines both tokens as [^#:\n;]+ and an
      // event as ":"\s followed by that. So the period/event boundary is the
      // FIRST colon followed by whitespace (a leading space is optional:
      // "2024: Event" is valid), and a colon NOT followed by whitespace
      // (timestamps like "03:00") is INVALID anywhere on the line. Such
      // colons are replaced with the ratio symbol (∶), which is visually
      // identical. In the period every colon is replaced; in the event
      // portion only colons not followed by whitespace, so the ": " separators
      // between multiple events are preserved.
      const delim = trimmedLine.match(/:\s/);
      if (delim && delim.index !== undefined) {
        const period = trimmedLine.substring(0, delim.index);
        const event = trimmedLine.substring(delim.index);
        const safePeriod = period.replace(/:/g, '\u2236');
        const safeEvent = event.replace(/:(?!\s)/g, '\u2236');
        result.push('        ' + safePeriod + safeEvent);
        continue;
      }

      // A bare period with no event (e.g. a lone "03:00") still lexes its
      // colon as INVALID, so sanitize every colon on the line.
      if (trimmedLine.includes(':')) {
        result.push('        ' + trimmedLine.replace(/:/g, '\u2236'));
        continue;
      }

      // Default case - preserve line with proper indentation
      if (trimmedLine) {
        result.push('    ' + trimmedLine);
      }
    }

    return result.join('\n');
  }, {
    name: 'timeline-syntax-fix',
    priority: 120,
    diagramTypes: ['timeline']
  });

  // Add a preprocessor to fix Gantt diagram date format issues
  registerPreprocessor((def: string, type: string) => {
    if (type !== 'gantt' && !def.trim().startsWith('gantt')) {
      return def;
    }

    // Fix gantt diagram date format issues
    let processedDef = def;

    // Fix date format - convert "50s" style dates to proper format.
    // Negative lookbehind prevents stripping the trailing 's' from task IDs
    // like `p2s` or `v1s` — without it, identifiers ending in <digit>s get
    // corrupted and any `after <id>` reference to them fails to resolve.
    // Time-of-day charts are exempt: under `dateFormat HH:mm:ss` a trailing
    // "0s"/"30s" is a legitimate seconds duration, and stripping the unit
    // left a bare "0" that date-parses to the year 2000, stretching the axis
    // domain out by decades.
    if (!isTimeBasedGanttFormat(processedDef)) {
      processedDef = processedDef.replace(/(?<![a-zA-Z])(\d+)s\b/g, '$1');
    }

    // Ensure proper date format is set
    if (!processedDef.includes('dateFormat')) {
      processedDef = processedDef.replace(/^gantt/, 'gantt\n    dateFormat YYYY-MM-DD');
    }

    // Fix axis format
    if (!processedDef.includes('axisFormat')) {
      processedDef = processedDef.replace(/dateFormat[^\n]*/, '$&\n    axisFormat %Y-%m-%d');
    }

    return processedDef;
  }, {
    name: 'gantt-date-format-fix',
    priority: 120,
    diagramTypes: ['gantt']
  });

  // Add a preprocessor specifically for sequence diagram note formatting
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'sequencediagram' && !definition.trim().startsWith('sequenceDiagram')) return definition;

      console.log('Running sequence diagram note formatter');

      const lines = definition.split('\n');
      const fixedLines: string[] = [];
      let i = 0;

      while (i < lines.length) {
        const line = lines[i];
        const trimmedLine = line.trim();

        // Check if this is a note line
        if (trimmedLine.startsWith('Note over ') || trimmedLine.startsWith('Note left of ') || trimmedLine.startsWith('Note right of ')) {
          // Extract the note declaration and content
          const noteMatch = trimmedLine.match(/^(Note (?:over|left of|right of) [^:]+):\s*(.*)$/);

          if (noteMatch) {
            const [, noteDeclaration, firstLineContent] = noteMatch;
            let noteContent = firstLineContent;
            let j = i + 1;

            // Collect all subsequent lines that are part of this note (indented or continuation)
            while (j < lines.length) {
              const nextLine = lines[j];
              const nextTrimmed = nextLine.trim();

              // Stop if we hit another Mermaid command or empty line followed by command
              if (nextTrimmed.match(/^(participant|Note|activate|deactivate|\w+->>|\w+-->>|loop|rect|alt|opt|par|critical|break|and|else|end)/) ||
                (nextTrimmed === '' && j + 1 < lines.length && lines[j + 1].trim().match(/^(participant|Note|activate|deactivate|\w+->>|\w+-->>|loop|rect|alt|opt|par|critical|break|and|else|end)/))) {
                break;
              }

              // If it's not empty, add it to note content
              if (nextTrimmed !== '') {
                noteContent += '<br/>' + nextTrimmed;
              }
              j++;
            }

            // Clean up the note content
            if (noteContent) {
              noteContent = noteContent
                // First, normalize line breaks and clean up whitespace
                .replace(/\r\n/g, '\n')
                .replace(/\r/g, '\n')
                // Split into lines, preserve all lines (including empty ones for spacing)
                .split('\n')
                .map(line => {
                  const trimmed = line.trim();
                  // Keep empty lines for spacing, but convert to a single space
                  return trimmed.length === 0 ? ' ' : trimmed;
                })
                .join('<br/>')
                // Remove problematic HTML tags but keep <br/> for line breaks
                .replace(/<(?!br\/?>)[^>]*>/g, '')
                // Escape only the most problematic characters, keep others readable
                .replace(/"/g, "'")
                .replace(/\{/g, '(')
                .replace(/\}/g, ')')
                // Handle numbered lists
                .replace(/(\d+)\.\s*/g, '$1. ')
                // Handle bullet points (only list-style dashes at start or after line breaks)
                .replace(/(^|<br\/?>)\s*-\s+/g, '$1• ')
                .trim();
            }

            // Reconstruct the note with proper formatting
            fixedLines.push(`    ${noteDeclaration}: ${noteContent}`);
            i = j;
          } else {
            // Malformed note, just add as-is
            fixedLines.push(line);
            i++;
          }
        } else {
          // Not a note line, add as-is
          fixedLines.push(line);
          i++;
        }
      }

      return fixedLines.join('\n');
    },
    {
      name: 'sequence-diagram-note-formatter',
      priority: 300, // Higher priority to run before other fixes
      diagramTypes: ['sequencediagram']
    }
  );

  // Add a preprocessor for state diagram notes to fix markdown list errors
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (!diagramType.toLowerCase().startsWith('statediagram') && !definition.trim().startsWith('stateDiagram')) {
        return definition;
      }

      const lines = definition.split('\n');
      const fixedLines: string[] = [];
      let inNote = false;

      for (const line of lines) {
        const trimmedLine = line.trim();

        if (trimmedLine.match(/^note\s+(right of|left of|over)\s+\w+/)) {
          inNote = true;
          fixedLines.push(line);
          continue;
        }

        if (trimmedLine === 'end note') {
          inNote = false;
          fixedLines.push(line);
          continue;
        }

        if (inNote) {
          // Replace leading hyphens with a bullet to avoid markdown list parsing issues
          const processedLine = line.replace(/^(\s*)-\s+/, '$1• ');
          fixedLines.push(processedLine);
        } else {
          fixedLines.push(line);
        }
      }
      return fixedLines.join('\n');
    }

  );

  // Add a preprocessor to handle participant names with special characters
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'sequencediagram' && !definition.trim().startsWith('sequenceDiagram')) return definition;

      console.log('Running sequence diagram participant name fixer');

      const lines = definition.split('\n');
      const fixedLines: string[] = [];
      let previousLineWasBlank = false;
      let inParticipantSection = false;

      for (const line of lines) {
        let fixedLine = line;
        const trimmedLine = line.trim();

        // Track if we're in the participant declaration section
        if (trimmedLine.startsWith('sequenceDiagram')) {
          inParticipantSection = true;
        } else if (inParticipantSection && trimmedLine && !trimmedLine.startsWith('participant')) {
          inParticipantSection = false;
        }

        // Skip excessive blank lines after participant declarations
        if (inParticipantSection && trimmedLine === '' && previousLineWasBlank) {
          continue; // Skip consecutive blank lines in participant section
        }

        previousLineWasBlank = (trimmedLine === '');

        // Skip excessive blank lines after participant declarations
        if (!inParticipantSection && trimmedLine === '' && previousLineWasBlank) {
          continue; // Skip consecutive blank lines anywhere in sequence diagrams
        }

        previousLineWasBlank = (trimmedLine === '');

        // Fix participant declarations with special characters
        if (trimmedLine.startsWith('participant ')) {
          const participantMatch = trimmedLine.match(/^participant\\s+(.+)$/);
          if (participantMatch) {
            const participantName = participantMatch[1];
            // If participant name contains spaces or special chars, don't quote it
            // Mermaid handles this automatically in most cases
            fixedLine = `    participant ${participantName}`;
          }
        }

        fixedLines.push(fixedLine);
      }

      return fixedLines.join('\n');
    },
    {
      name: 'sequence-diagram-participant-fixer',
      priority: 290,
      diagramTypes: ['sequencediagram']
    });

  // Add a graceful fallback for unsupported diagram types
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      // Check if this is a packet-beta diagram
      if (!definition.trim().startsWith('packet-beta')) {
        return definition;
      }

      console.log('🔍 PACKET-BETA-CHECK: Detected packet-beta diagram');
      console.log('🔍 PACKET-BETA-CHECK: Converting to flowchart alternative');

      // Convert packet-beta to a flowchart showing the data structure
      const lines = definition.split('\n').filter(line => line.trim());
      const title = lines.find(line => line.trim().startsWith('title'))?.replace(/^title\s+"?(.+?)"?\s*$/, '$1') || 'Data Structure';

      const fields = lines
        .filter(line => line.trim().match(/^\d+-\d+:/))
        .map(line => {
          const match = line.trim().match(/^(\d+-\d+):\s*"?(.+?)"?\s*$/);
          if (match) {
            return { range: match[1], label: match[2] };
          }
          return null;
        })
        .filter(f => f !== null);

      // Build flowchart alternative
      let flowchart = `graph TD\n`;
      flowchart += `    Title["${title}"]\n`;

      fields.forEach((field, idx) => {
        const nodeId = `F${idx}`;
        flowchart += `    ${nodeId}["Bits ${field.range}: ${field.label}"]\n`;
        if (idx === 0) {
          flowchart += `    Title --> ${nodeId}\n`;
        } else {
          flowchart += `    F${idx - 1} --> ${nodeId}\n`;
        }
      });

      flowchart += `\n    style Title fill:#ffd700,stroke:#ff8c00,stroke-width:3px\n`;
      fields.forEach((_, idx) => {
        const colors = ['#e1bee7', '#bbdefb', '#c8e6c9', '#ffccbc', '#f8bbd0', '#ffe0b2', '#b2dfdb', '#d1c4e9'];
        const color = colors[idx % colors.length];
        flowchart += `    style F${idx} fill:${color},stroke:#333,stroke-width:2px\n`;
      });

      console.log('🔍 PACKET-BETA-CHECK: Converted to flowchart');
      return flowchart;
    },
    {
      name: 'packet-beta-compatibility-check',
      priority: 800, // Very high priority to check before other processing
      diagramTypes: ['packet', 'packet-beta']
    }
  );

  // Add preprocessor for beta diagram types
  registerPreprocessor((def: string, type: string) => {
    // Remove old beta diagram fallbacks - now handled by dynamic type normalization
    return def;
  }, {
    name: 'beta-diagram-fallback',
    priority: 290, // Lower priority than the comprehensive one
    diagramTypes: ['*']
  });

  // Add a specific preprocessor to handle the exact parsing errors we're seeing
  registerPreprocessor((def: string, type: string) => {
    // Fix incomplete flowchart connections that cause "NODE_STRING" errors
    // SAFE IMPLEMENTATION: Process line-by-line to avoid regex matching across newlines
    const lines = def.split('\n');
    const processedLines = lines.map((line, index) => {
      // Never modify the first line (diagram type declaration)
      if (index === 0) return line;

      // Split by whitespace and check if we have exactly 4 words
      const trimmed = line.trim();
      const words = trimmed.split(/\s+/).filter(w => w.length > 0);

      if (words.length !== 4) return line;

      const [w1, w2, w3, w4] = words;
      const indent = line.match(/^(\s*)/)?.[1] || '';

      // Don't transform subgraph declarations or Mermaid keywords
      const keywords = ['subgraph', 'end', 'direction', 'style', 'class', 'click', 'linkStyle'];
      if (keywords.includes(w1)) {
        return line;
      }

      // Transform incomplete node connections (4 bare words with no arrows/brackets)
      // Only if none of the words contain special Mermaid syntax
      if (words.some(w => /[[\]{}()<>|:;,."'`~!@#$%^&*=+\\/-]/.test(w))) {
        return line;
      }

      return `${indent}${w1} --> ${w2}\n    ${w2} --> ${w3}\n    ${w3} --> ${w4}`;
    });

    return processedLines.join('\n');
  }, {
    name: 'incomplete-connection-fix',
    priority: 90,
    diagramTypes: ['flowchart', 'graph']
  });

  registerPreprocessor((def: string, type: string) => {
    // Handle all diagram types that might have parsing issues
    let processedDef = def;

    // Fix the specific "Load User Profil" truncation error
    processedDef = processedDef.replace(/C\["Load User Profil$/m, 'C["Load User Profile"]');
    processedDef = processedDef.replace(/(\w+)\["([^"]*?)$/gm, '$1["$2"]');

    // Fix class diagram ">" dependency syntax
    processedDef = processedDef.replace(/}\s*>\s*(\w+)\s*{/g, '}\n    $1 --|> ');
    processedDef = processedDef.replace(/(class\s+\w+\s*{\s*)>\s*/g, '$1');

    // Fix for `OrderStatus --|> PENDING` where PENDING is not a class
    // If Y in X --|> Y is all caps and not defined as a class, comment it out.
    processedDef = processedDef.replace(/^(\s*)(\w+)\s*--\|>\s*([A-Z_]+)\s*$/gm, (match, indent, classX, classY) => {
      if (!processedDef.match(new RegExp(`class\\s+${classY}\\s*\\{`, 'm'))) {
        return `${indent}%% ${match.trim()}`;
      }
      return match;
    });

    return processedDef;
  }, {
    name: 'parsing-error-fix',
    priority: 85,
    diagramTypes: ['*']
  });

  // Register a preprocessor to handle color values in classDef statements
  registerPreprocessor((def: string, type: string) => {
    // Ensure color values in classDef statements are properly formatted
    return def.replace(/classDef\s+(\w+)\s+([^:]+):([^,]+),([^:]+):([^,\n]+)/g,
      (match, className, attr1, val1, attr2, val2) => `classDef ${className} ${attr1}:${val1},${attr2}:${val2}`);
  }, {
    name: 'classdef-color-fix',
    priority: 100,
    diagramTypes: ['*']
  });

  // Register a preprocessor to fix classDef statements with quotes
  registerPreprocessor((def: string, type: string) => {
    // Fix classDef statements with quoted attributes
    // Change from: classDef primary fill:"#f94144",color:"white"
    // To: classDef primary fill:#f94144,color:white
    return def.replace(/classDef\s+(\w+)\s+((?:[a-zA-Z]+:"[^"]+",?)+)/g, (match, className, attributes) => {
      // Remove quotes from attribute values
      const fixedAttributes = attributes.replace(/:"/g, ':').replace(/"/g, '');
      return `classDef ${className} ${fixedAttributes}`;
    });
  }, {
    name: 'classdef-quotes-fix',
    priority: 110,
    diagramTypes: ['*']
  });

  // No stateDiagram "shape" pass: inserting `X: X` gives every state a
  // description, which mermaid draws as a titled box with the name repeated
  // below a divider (and attaches a description to composites).  See
  // __tests__/mermaidStateNoInjectedDescriptions.test.ts.

  // Escape colons / prose semicolons in stateDiagram label text (transition
  // labels, state descriptions, single-line notes).  Mermaid's state lexer
  // ends label text at the first `:` or `;`, so "05:54:19" in a note fails
  // with "got 'DESCR'".  Runs after the wildcard passes so none of them can
  // touch the `#58;` / `#59;` entities.
  registerPreprocessor(
    (definition: string): string => escapeStateLabelText(definition), {
    name: 'state-label-text-escape',
    priority: 40,
    diagramTypes: ['statediagram', 'statediagram-v2']
  });

  // Generic syntax validator and fixer
  registerPreprocessor((def: string) => {
    // Fix common syntax issues
    let processed = def;

    // Ensure proper line breaks between sections.
    // Skip journey and gantt diagrams — their parsers require strict
    // whitespace with no blank lines between section headers and tasks.
    const trimmedStart = def.trimStart();
    if (!trimmedStart.startsWith('journey') && !trimmedStart.startsWith('gantt')) {
      processed = processed.replace(/(\w+)(\s*\n\s*[A-Z])/g, '$1\n$2');
    }

    // Fix missing spaces in arrows
    processed = processed.replace(/(\w+)-->/g, '$1 -->');
    processed = processed.replace(/-->(\w+)/g, '--> $1');

    // Fix missing spaces in notes
    processed = processed.replace(/Note(\w+):/g, 'Note $1:');

    // Specifically handle [DONE] text which causes parsing issues
    processed = processed.replace(/\[DONE\]/g, '"DONE"');

    return processed;
  }, {
    name: 'syntax-fixer',
    priority: 50,
    diagramTypes: ['*']
  });

  // Register a preprocessor to improve dark mode text visibility by using stroke colors for text
  registerPreprocessor((def: string, type: string) => {
    // Only apply to diagrams that might have classDef or style statements
    if (!def.includes('classDef') && !def.includes('style ')) {
      return def;
    }

    let processedDef = def;

    // Extract classDef statements and modify them for better dark mode visibility
    // Pattern: classDef className fill:#lightcolor,stroke:#darkcolor,stroke-width:2px
    processedDef = processedDef.replace(
      /classDef\s+(\w+)\s+fill:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke-width:(\d+px)(?!,color:)/g,
      (match, className, fillColor, strokeColor, strokeWidth) => {
        // Add color property for text visibility — contrast against the FILL, not stroke
        const textColor = getOptimalTextColor(fillColor);
        return `classDef ${className} fill:${fillColor},stroke:${strokeColor},stroke-width:${strokeWidth},color:${textColor}`;
      }
    );


    // Handle style statements for individual nodes
    // Handle classDef WITHOUT stroke-width (common shorthand: fill:#hex,stroke:#hex)
    processedDef = processedDef.replace(
      /classDef\s+(\w+)\s+fill:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9])(?!\s*,\s*(?:stroke-width|color):)/gm,
      (match, className, fillColor, strokeColor) => {
        const textColor = getOptimalTextColor(fillColor);
        return `classDef ${className} fill:${fillColor},stroke:${strokeColor},color:${textColor}`;
      }
    );

    // Handle style WITHOUT stroke-width (common shorthand: fill:#hex,stroke:#hex)
    processedDef = processedDef.replace(
      /style\s+(\w+)\s+fill:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9])(?!\s*,\s*(?:stroke-width|color):)/gm,
      (match, nodeName, fillColor, strokeColor) => {
        const textColor = getOptimalTextColor(fillColor);
        return `style ${nodeName} fill:${fillColor},stroke:${strokeColor},color:${textColor}`;
      }
    );
    // Pattern: style NodeName fill:#color,stroke:#color,stroke-width:3px
    processedDef = processedDef.replace(
      /style\s+(\w+)\s+fill:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke:(#[a-fA-F0-9]{3,6})(?![a-fA-F0-9]),stroke-width:(\d+px)(?!,color:)/g,
      (match, nodeName, fillColor, strokeColor, strokeWidth) => {
        // Add color property for text visibility — contrast against the FILL background
        const textColor = getOptimalTextColor(fillColor);
        return `style ${nodeName} fill:${fillColor},stroke:${strokeColor},stroke-width:${strokeWidth},color:${textColor}`;
      }
    );

    // Handle cases where stroke color might be too light (like #333 which is common)
    // Replace #333 strokes with darker colors for better text contrast
    processedDef = processedDef.replace(
      /(stroke:#333)/g,
      'stroke:#000000'
    );

    return processedDef;
  }, {
    name: 'dark-mode-text-visibility-fix',
    priority: 105,
    diagramTypes: ['*']
  });

  // Add a preprocessor to fix classDef statements for better text contrast
  registerPreprocessor(
    (definition: string, diagramType: string): string => {
      if (diagramType !== 'flowchart' && diagramType !== 'graph' &&
        !definition.trim().startsWith('flowchart') && !definition.trim().startsWith('graph')) {
        return definition;
      }

      console.log('🔍 CLASSDEF-TEXT-FIX: Processing classDef statements for text contrast');

      let result = definition;

      // Add color property to classDef statements with light backgrounds
      const lightBackgrounds = ['#e1f5fe', '#e3f2fd', '#f3e5f5', '#e8f5e8', '#fff3e0', '#fce4ec'];

      lightBackgrounds.forEach(bgColor => {
        const regex = new RegExp(`classDef\\s+(\\w+)\\s+fill:${bgColor.replace('#', '#?')}(?!.*color:)`, 'gi');
        result = result.replace(regex, `classDef $1 fill:${bgColor},color:#000000`);
      });

      console.log('🔍 CLASSDEF-TEXT-FIX: Processing complete');
      return result;
    }, {
    name: 'classdef-text-contrast-fix',
    priority: 750, // Very high priority to run before other fixes
    diagramTypes: ['flowchart', 'graph']
  });

  // Default error handler (lowest priority)
  registerErrorHandler((error: Error, context: ErrorContext) => {
    const { container, definition, diagramType } = context;

    // This handler should only run if no other handler has dealt with the error
    // and if a container is provided to display the error.
    if (!container) return false;

    // Create a fallback visualization
    container.innerHTML = `
      <div class="mermaid-error-recovery" style="
        border: 1px solid #f0ad4e;
        border-radius: 4px;
        padding: 15px;
        margin: 10px 0;
        background-color: #fcf8e3;
      ">
        <div style="margin-bottom: 10px; color: #8a6d3b;">
          <strong>Diagram Rendering Error:</strong> ${error.message || 'Unknown error'}
        </div>
        <div style="margin-bottom: 15px;">
          <button id="toggle-source-${Date.now()}" style="
            background-color: #f0ad4e;
            color: white;
            border: none;
            padding: 5px 10px;
            border-radius: 3px;
            cursor: pointer;
          ">Show Source</button>
        </div>
        <div id="source-container-${Date.now()}" style="display: none;">
          <pre style="
            background-color: #f5f5f5;
            padding: 10px;
            border-radius: 4px;
            overflow: auto;
            max-height: 300px;
          "><code>${definition.replace(/</g, '<').replace(/>/g, '>')}</code></pre>
        </div>
      </div>
    `;

    // Add toggle functionality
    const toggleBtn = container.querySelector(`#toggle-source-${Date.now()}`) as HTMLButtonElement;
    const sourceContainer = container.querySelector(`#source-container-${Date.now()}`) as HTMLDivElement;

    if (toggleBtn && sourceContainer) {
      toggleBtn.addEventListener('click', () => {
        const isHidden = sourceContainer.style.display === 'none';
        sourceContainer.style.display = isHidden ? 'block' : 'none';
        toggleBtn.textContent = isHidden ? 'Hide Source' : 'Show Source';
      });
    }

    return true;
  }, {
    name: 'fallback-renderer',
    priority: 0, // Lowest priority, runs if nothing else handled it
    errorTypes: ['*']
  });

  console.log('Mermaid enhancer initialized with default preprocessors and error handlers');
}

/**
 * Enhance packet diagram visibility in dark mode (called post-render)
 * @param svgElement - The SVG element containing the packet diagram
 * @param isDarkMode - Whether dark mode is active (applies appropriate colors for each mode)
 */
export function enhancePacketDarkMode(svgElement: SVGElement, isDarkMode: boolean): void {

  console.log('🎨 PACKET-DARK-MODE: SVG element check:', {
    tagName: svgElement.tagName,
    id: svgElement.id,
    hasParent: !!svgElement.parentElement
  });
  console.log(`🎨 PACKET-MODE: Enhancing packet diagram visibility for ${isDarkMode ? 'DARK' : 'LIGHT'} mode`);

  // Enhance all rectangles (packet fields) - make them lighter and more visible
  const rects = svgElement.querySelectorAll('rect');
  console.log(`🎨 PACKET-DARK-MODE: Found ${rects.length} rectangles`);
  console.log(`🎨 PACKET-DARK-MODE: First rect fill before: ${rects[0]?.getAttribute('fill')}`);

  rects.forEach((rect) => {
    // Use inline styles with !important to override CSS rules - different colors per mode
    if (isDarkMode) {
      (rect as SVGElement).style.setProperty('fill', '#3b4252', 'important');
      (rect as SVGElement).style.setProperty('stroke', '#88c0d0', 'important');
    } else {
      (rect as SVGElement).style.setProperty('fill', '#ffffff', 'important');
      (rect as SVGElement).style.setProperty('stroke', '#333333', 'important');
    }
    (rect as SVGElement).style.setProperty('stroke-width', '2', 'important');
  });

  console.log(`🎨 PACKET-DARK-MODE: First rect fill after: ${rects[0]?.getAttribute('fill')}`);

  // CRITICAL: Packet diagrams use regular SVG text elements (not foreignObject)
  // CSS rules like .packetLabel override attributes, so we need inline styles with !important
  const textElements = svgElement.querySelectorAll('text');
  console.log(`🎨 PACKET-DARK-MODE: Found ${textElements.length} SVG text elements`);

  textElements.forEach(textEl => {
    // Use inline style with !important to override .packetLabel CSS - different colors per mode
    if (isDarkMode) {
      (textEl as SVGElement).style.setProperty('fill', '#eceff4', 'important');
    } else {
      (textEl as SVGElement).style.setProperty('fill', '#000000', 'important');
    }
    (textEl as SVGElement).style.setProperty('stroke', 'none', 'important');
  });

  console.log('🎨 PACKET-DARK-MODE: Enhancement complete');
}

/**
 * Get a high-contrast color for text based on fill and stroke colors
 * @param strokeColor - The stroke color (hex)
 * @param fillColor - The fill color (hex)
 * @returns - A color that provides good contrast
 */
function getContrastColor(strokeColor: string, fillColor: string): string {
  const strokeRgb = hexToRgb(strokeColor);
  if (!strokeRgb) return strokeColor;

  // Calculate relative luminance using proper sRGB formula
  const luminance = (0.299 * strokeRgb.r + 0.587 * strokeRgb.g + 0.114 * strokeRgb.b) / 255;

  // If stroke color is too light (luminance > 0.5), use a darker version or black
  return luminance > 0.5 ? '#000000' : strokeColor;
}

/**
 * Get optimal text color based on background color with special handling for problematic colors
 * @param backgroundColor - The background color (hex)
 * @returns - The best contrasting text color
 */
function getOptimalTextColor(backgroundColor: string): string {
  const rgb = hexToRgb(backgroundColor);
  if (!rgb) return '#000000';

  // Special handling for yellow and yellow-ish colors
  // Yellow has high luminance but white text on yellow is terrible
  if (rgb.r > 180 && rgb.g > 180 && rgb.b < 120) {
    return '#000000'; // Always use black on yellow/yellow-ish
  }

  // Special handling for beige/cream colors (high R, G, moderate B)
  if (rgb.r > 200 && rgb.g > 180 && rgb.b > 140) {
    return '#000000'; // Always use black on beige/cream
  }

  // Special handling for light gray colors
  if (Math.abs(rgb.r - rgb.g) < 30 && Math.abs(rgb.g - rgb.b) < 30 && rgb.r > 180) {
    return '#000000'; // Use black on light grays
  }

  // Calculate relative luminance using proper sRGB formula
  const luminance = (0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b) / 255;

  // Use a more conservative threshold - prefer black text unless background is quite dark
  return luminance > 0.35 ? '#000000' : '#ffffff';
}

/**
 * Enhance the mermaid object with preprocessing and error handling
 * @param mermaid - The mermaid library instance
 */
export function enhanceMermaid(mermaid: any): void {
  if (!mermaid) {
    console.error('Mermaid library not provided');
    return;
  }

  // Store the original render function
  const originalRender = mermaid.render;

  // Replace with enhanced version
  mermaid.render = async function(id: string, definition: string, ...args: any[]): Promise<any> {
    try {
      // CRITICAL DEBUG: Log exactly what the enhancer receives
      console.info('🔧 ENHANCER-INPUT: Received definition:', {
        type: typeof definition,
        length: definition?.length || 0,
        first50: definition?.substring(0, 50) || 'N/A',
        startsWithBrace: definition?.trim().startsWith('{') || false
      });

      // Determine diagram type  
      // The definition parameter should already be the raw mermaid definition at this point
      // G-24 / D-172: strip an outer markdown code fence up front so the
      // diagram-type sniffer below reads `flowchart`/`gantt`/… and not the
      // ```` ```mermaid ```` fence line (which otherwise leaks to the parser and
      // hangs the render). preprocessDefinition also strips it defensively.
      let actualDefinition = stripMermaidCodeFence(definition);

      let diagramType: string;
      const lines = actualDefinition.trim().split('\n');
      let typeLine = '';

      // Skip %%{init:...}%% directives and comments to find the real diagram type
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith('%%')) {
          continue;
        }
        typeLine = trimmed;
        break;
      }

      if (typeLine === '---') {
        let inFrontmatterDetect = true;  
        let diagramDeclarationLine = '';
        for (let i = 1; i < lines.length; i++) {
          const currentLineTrimmed = lines[i].trim();
          if (inFrontmatterDetect) {
            if (currentLineTrimmed === '---') {
              inFrontmatterDetect = false;
            }
          } else {
            if (currentLineTrimmed) { // First non-empty line after frontmatter
              diagramDeclarationLine = currentLineTrimmed;
              break;
            }
          }
        }
        typeLine = diagramDeclarationLine || typeLine;
      }
      diagramType = typeLine.split(' ')[0]; // Preserve original casing for type lookup

      // Debug logging for type normalization
      console.log('Mermaid preprocessing debug:', {
        originalType: diagramType,
        definition: definition.substring(0, 100) + '...'
      });

      // Preprocess the definition with type normalization
      const processedDef = preprocessDefinition(actualDefinition, diagramType, mermaid);

      console.log('After preprocessing:', {
        originalType: diagramType,
        processedLength: processedDef.length,
        processedStart: processedDef.substring(0, 100) + '...'
      });

      // Final validation before sending to Mermaid
      if (!processedDef || processedDef.trim().length === 0) {
        throw new Error('Empty definition after preprocessing');
      }

      // Check for obvious syntax issues that would cause parsing errors
      if (processedDef.includes('• ') || processedDef.includes('•')) {
        console.warn('Definition still contains bullet characters after preprocessing');
      }

      // Strip trailing markdown content that leaked into the diagram definition.
      // LLMs sometimes append markdown headings, horizontal rules, or prose after
      // the last valid diagram line inside the code fence. For example:
      //   style Archive fill:#f39c12,color:black
      //   ---
      //   ## Chapter 33 — "The Archive: A History Not Their Own"
      // The `---` is valid flowchart edge syntax, causing cryptic parse errors.
      let cleanedDef = processedDef;

      // Pattern 1: `---` followed by markdown heading
      cleanedDef = cleanedDef.replace(/\n---\s*\n+##\s+.*/s, '');

      // Pattern 2: Standalone markdown heading after blank line
      cleanedDef = cleanedDef.replace(/\n\s*\n##\s+.*$/s, '');

      // Pattern 3: Trailing `---` (markdown horizontal rule)
      cleanedDef = cleanedDef.replace(/\n---\s*$/, '');

      if (cleanedDef.length !== processedDef.length) {
        console.log('🔍 MARKDOWN-STRIP: Removed trailing markdown content,',
          processedDef.length - cleanedDef.length, 'chars stripped');
      }

      // Add a unique marker to verify this exact definition is being used
      // Only add marker if definition doesn't end with incomplete syntax
      const markedDef = cleanedDef.trim() + `\n%% PROCESSED-${Date.now()}`;

      // DEBUG: Log the final processed definition to see what's actually being sent to Mermaid
      console.log('🔍 FINAL-DEF: About to render with processed definition:');
      console.log('🔍 FINAL-DEF: Length:', markedDef.length);
      console.log('🔍 FINAL-DEF: Content:', markedDef);

      // Mermaid lays out htmlLabels from getBoundingClientRect() of a scratch
      // div it appends to <body>. Under the narrow-viewport body zoom
      // (utils/uiScale.ts) those are viewport px, not CSS px, so every
      // foreignObject comes out short by the zoom factor and multi-line
      // labels are clipped. Rendering into a zoom-neutral host makes the
      // measurement honest; mermaid removes its temp div from the host and
      // the host is removed afterwards. A container the caller supplied
      // explicitly is honoured as-is.
      const explicitContainer = args[0] instanceof Element ? (args[0] as Element) : undefined;
      const renderIn = <T>(fn: (container: Element) => Promise<T>): Promise<T> =>
        explicitContainer ? fn(explicitContainer) : withUnzoomedMeasureHost(fn);

      // CRITICAL: Try to bypass Mermaid's internal preprocessing that might be corrupting definitions
      // Instead of using the high-level render() function, try the lower-level API
      if (mermaid.mermaidAPI && typeof mermaid.mermaidAPI.render === 'function') {
        console.log('🔍 BYPASS: Using mermaidAPI.render directly to avoid internal preprocessing');
        try {
          const directResult: unknown = await renderIn((container) => mermaid.mermaidAPI.render(id, markedDef, container));
          // Older mermaidAPI.render returned the SVG string directly; newer
          // versions return { svg, bindFunctions }. Accept either shape.
          const svg =
            typeof directResult === 'string'
              ? directResult
              : (directResult && typeof directResult === 'object' && typeof (directResult as { svg?: unknown }).svg === 'string')
                ? (directResult as { svg: string }).svg
                : '';
          console.log('🔍 BYPASS: Direct API render successful, SVG length:', svg.length);
          return {
            svg: svg,
            bindFunctions: () => { }
          };
        } catch (directError) {
          console.log('🔍 BYPASS: Direct API render failed, falling back to original method:', directError instanceof Error ? directError.message : String(directError));
        }
      }

      console.log('🔍 FALLBACK: Using original render method');
      // Call the original render with processed definition, inside the same
      // zoom-neutral measure host as the bypass path (an explicit container is
      // honoured). Without it, labels measured here are short by the body zoom.
      // Explicit <any>: originalRender is untyped, so T would otherwise infer
      // as unknown and the `.svg` check below fails to type-check.
      const result = await renderIn<any>((container) =>
        originalRender.call(this, id, processedDef, container, ...args.slice(1)));

      console.log('🔍 RENDER-RESULT: Mermaid render completed, result type:', typeof result);

      // Handle case where result doesn't have svg property
      if (!result || typeof result !== 'object' || !result.svg) {
        console.warn('Mermaid render returned unexpected result:', result);
        return { svg: '', bindFunctions: () => { } };
      }

      return result;
    } catch (error: any) {
      console.error('Mermaid rendering error:', error);

      // Try to handle the error
      const container = document.getElementById(id);
      const context: ErrorContext = {
        container: container || undefined,
        definition,
        diagramType: definition.trim().split('\n')[0].trim(),
        error
      };

      const handled = handleRenderError(error, context);

      if (!handled) {
        // If not handled by any handler, rethrow
        throw error;
      }

      // Return a minimal valid result to prevent destructuring errors
      return { svg: '', bindFunctions: () => { } };
    }
  };
}

export default function initMermaidSupport(mermaidInstance?: any): void {
  initMermaidEnhancer();

  if (mermaidInstance) {
    enhanceMermaid(mermaidInstance);
  } else if (typeof window !== 'undefined') {
    // Wait for mermaid to be available on window
    const checkInterval = setInterval(() => {
      if (window.mermaid) {
        enhanceMermaid(window.mermaid);
        clearInterval(checkInterval);
      }
    }, 100);

    // Stop checking after 10 seconds
    setTimeout(() => {
      clearInterval(checkInterval);
    }, 10000);
  }

  // Add a preprocessor for class diagram relationship syntax issues
  // CONSOLIDATED: Remove duplicate class diagram relationship fixes and create one comprehensive one
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('classDiagram')) {
      return def;
    }

    console.log('🔍 CLASS-CONSOLIDATED-FIX: Processing all class diagram relationship issues');

    let result = def;

    // Handle ER diagrams which use similar relationship syntax
    if (def.trim().startsWith('erDiagram')) {
      console.log('🔍 ER-DIAGRAM-FIX: Fixing ER diagram relationship syntax');
      // Fix ||--| syntax - this is invalid in ER diagrams, convert to ||--|| (one-to-one)
      result = result.replace(/\|\|--\|(?!\|)/g, '||--||');

      // Fix other invalid ER relationship patterns
      result = result.replace(/\|\|-->/g, '||--||');  // Convert ||--> to one-to-one
      result = result.replace(/--\|\|/g, '||--||');   // Convert --|| to one-to-one

      console.log('🔍 ER-DIAGRAM-FIX: Fixed invalid ER relationship patterns to ||--|| (one-to-one)');
      return result;
    }

    // Fix 1: Invalid cardinality syntax that causes lexical errors
    result = result.replace(/(\w+)\s+\|\|--o\{\s+(\w+)\s*:\s*(.+)/g, '$1 --> $2 : $3');
    result = result.replace(/(\w+)\s+\}\|--\|\{\s+(\w+)\s*:\s*(.+)/g, '$1 --> $2 : $3');

    // Fix 2: All invalid double-pipe patterns  
    const invalidPatterns = [
      { pattern: /\|\|--\|\|/g, replacement: '-->' },
      { pattern: /\|\|\s*--\s*\|\|/g, replacement: '-->' },
      { pattern: /\|\|-->/g, replacement: '-->' },
      { pattern: /--\|\|/g, replacement: '-->' },
      { pattern: /<\|\|--\|\|>/g, replacement: '<-->' },
      { pattern: /\|\|==\|\|/g, replacement: '-->' },
      { pattern: /\|\|\.\.>\|\|/g, replacement: '..>' },
      { pattern: /\|\|<\.\.\|\|/g, replacement: '<..' },
    ];

    invalidPatterns.forEach(({ pattern, replacement }) => {
      const beforeCount = (result.match(pattern) || []).length;
      if (beforeCount > 0) {
        result = result.replace(pattern, replacement);
        console.log(`🔍 CLASS-CONSOLIDATED-FIX: Fixed ${beforeCount} instances of ${pattern.source}`);
      }
    });

    // Fix 3: Remove incomplete relationship lines
    result = result.replace(/(\w+)\s+(-->|<--|<\|--|-->\||<\|--\|>)\s*$/gm, '');
    result = result.replace(/^\s*(-->|<--|<\|--|-->\||<\|--\|>)\s*$/gm, '');

    console.log('🔍 CLASS-CONSOLIDATED-FIX: Processing complete');
    return result;
  }, {
    name: 'class-consolidated-relationship-fix',
    priority: 520, // Highest priority
    diagramTypes: ['classdiagram', 'erdiagram']
  });

  // Fix unquoted attribute values in erDiagram entity blocks.
  // Mermaid's erDiagram parser requires that the optional "value" token after
  // the attribute name is a quoted string. Bare words and numbers are invalid
  // and produce a parse error ("Expecting BLOCK_STOP, got ER_DIAGRAM").
  registerPreprocessor((def: string, type: string) => {
    if (!def.trim().startsWith('erDiagram')) {
      return def;
    }

    console.log('🔍 ER-ATTR-FIX: Quoting unquoted attribute values in erDiagram');

    // Match lines inside entity blocks: <type> <name> <unquoted-value>
    // where unquoted-value is a word/number not already wrapped in quotes.
    // Pattern: leading whitespace, datatype, identifier, then a token without quotes,
    // all on the SAME line.  Use [^\S\n] instead of \s to prevent matching across
    // newlines (which would consume the closing } of the entity block).
    const result = def.replace(
      /^(\s+)(\w+)[^\S\n]+(\w+)[^\S\n]+([^"\n][^\s\n]*)(\s*)$/gm,
      (match, indent, datatype, attrName, value, trail) => {
        // Skip relationship lines (they contain : or --)
        if (value.includes(':') || value.includes('-') || value.includes('|')) {
          return match;
        }
        console.log(`🔍 ER-ATTR-FIX: Quoting value "${value}" for attribute ${attrName}`);
        return `${indent}${datatype} ${attrName} "${value}"${trail}`;
      }
    );

    return result;
  }, {
    name: 'er-diagram-attribute-value-fix',
    priority: 530,
    diagramTypes: ['erdiagram']
  });

  // Remove the old duplicate preprocessors by commenting them out
  /*
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }
 
      console.log('🔍 CLASS-DIAGRAM-CLEANUP: Fixing malformed relationships');
 
      let result = definition;
 
      // Fix incomplete relationship lines that end abruptly
      // Pattern: "SomeClass --> " followed by newline or end of string
      result = result.replace(/(\w+)\s+(-->|<--|<\|--|-->\||<\|--\|>)\s*$/gm, '');
 
      // Remove lines that have only arrows without proper class references
      result = result.replace(/^\s*(-->|<--|<\|--|-->\||<\|--\|>)\s*$/gm, '');
 
      console.log('🔍 CLASS-DIAGRAM-CLEANUP: Processing complete');
      return result;
    }, {
    name: 'class-diagram-cleanup',
    priority: 400, // High priority to clean up before other class diagram fixes
    diagramTypes: ['classDiagram']
  });  
  */

  // Remove duplicate - this is the same as above
  /*
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }
 
      console.log('🔍 CLASS-RELATIONSHIP-FIX: Starting class diagram relationship syntax fixes');
 
      let result = definition;
 
      // Log before changes for debugging
      const beforeCount = (result.match(/\|\|--\|\|/g) || []).length;
      console.log(`🔍 CLASS-RELATIONSHIP-FIX: Found ${beforeCount} instances of ||--||`);
 
      // Replace all invalid double-pipe relationships
      // Use global replacement with explicit escaping
      result = result.replace(/\|\|--\|\|/g, '-->');
 
      // Also handle variations with spaces
      result = result.replace(/\|\|\s*--\s*\|\|/g, '-->');
 
      // Fix other invalid relationship patterns
      result = result.replace(/\|\|-->/g, '-->');       // Invalid to association  
      result = result.replace(/--\|\|/g, '-->');        // Invalid to association
      result = result.replace(/<\|\|--\|\|>/g, '<-->'); // Invalid bidirectional
      result = result.replace(/\|\|==\|\|/g, '-->');    // Convert to simple association
      result = result.replace(/\|\|\.\.>\|\|/g, '..>'); // Invalid to dependency
      result = result.replace(/\|\|<\.\.\|\|/g, '<..'); // Invalid to dependency
 
      // Log after changes for debugging
      const afterCount = (result.match(/\|\|--\|\|/g) || []).length;
      console.log(`🔍 CLASS-RELATIONSHIP-FIX: After replacement: ${afterCount} instances remaining`);
 
      // Additional safety check - if replacements didn't work, try a different approach
      if (afterCount > 0) {
        console.log('🔍 CLASS-RELATIONSHIP-FIX: Standard replacement failed, trying line-by-line approach');
        const lines = result.split('\n');
        result = lines.map(line => {
          if (line.includes('||--||')) {
            console.log('🔍 CLASS-RELATIONSHIP-FIX: Fixing line:', line);
            return line.replace(/\|\|--\|\|/g, '-->');
          }
          return line;
        }).join('\n');
      }
 
      // Fix other invalid relationship patterns that cause parsing errors
      console.log('🔍 CLASS-RELATIONSHIP-FIX: Processing complete');
 
      // Ensure relationships are on separate lines
      const lines = result.split('\n');
      const processedLines = lines.map(line => {
        const trimmed = line.trim();
        // If line contains relationship syntax, ensure proper spacing
        if (trimmed.match(/\w+\s*(--|\.\.>|<\.\.|-->|<--|==|<==|\|>|<\|)\s*\w+/)) {
          return `    ${trimmed}`;
        }
        return line;
      });
 
      result = processedLines.join('\n');
      console.log('🔍 CLASS-RELATIONSHIP-FIX: Processing complete');
      return result;
    }, {
    name: 'class-relationship-syntax-fix-1',
    priority: 450, // Higher priority to run before other class diagram fixes
    diagramTypes: ['classdiagram']
  });
  */
  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }

      console.log('🔍 CLASS-RELATIONSHIP-FIX: Running class diagram relationship fixer (priority 85)');

      let result = definition;

      // Replace invalid ||--|| syntax FIRST
      result = result.replace(/\|\|--\|\|/g, '-->');
      result = result.replace(/\|\|\s*--\s*\|\|/g, '-->');

      // Fix other invalid relationship patterns
      result = result.replace(/\|\|-->/g, '-->');
      result = result.replace(/--\|\|/g, '-->');
      result = result.replace(/<\|\|--\|\|>/g, '<-->');

      console.log('🔍 CLASS-RELATIONSHIP-FIX: Processing complete');
      return result;
    }, {
    name: 'class-relationship-syntax-fix-2', // Rename duplicate
    priority: 440, // Slightly lower priority to avoid duplicate
    diagramTypes: ['classdiagram']
  });

  registerPreprocessor(
    (definition: string, diagramType: string) => {
      if (diagramType.toLowerCase() !== 'classdiagram' && !definition.trim().startsWith('classDiagram')) {
        return definition;
      }

      console.log('🔍 CLASS-RELATIONSHIP-FIX: Running class diagram relationship fixer (priority 85)');

      // Replace invalid ||--|| syntax FIRST
      let result = definition;

      // Log before changes for debugging
      const beforeCount = (result.match(/\|\|--\|\|/g) || []).length;
      console.log(`🔍 CLASS-RELATIONSHIP-FIX: Found ${beforeCount} instances of ||--||`);

      // Replace all invalid double-pipe relationships
      result = result.replace(/\|\|--\|\|/g, '-->');
      result = result.replace(/\|\|\s*--\s*\|\|/g, '-->');

      // Log after changes
      const afterCount = (result.match(/\|\|--\|\|/g) || []).length;
      console.log(`🔍 CLASS-RELATIONSHIP-FIX: After replacement: ${afterCount} instances remaining`);

      const lines = result.split('\n'); // Use the fixed result
      const fixedLines: string[] = [];
      let inClassDefinition = false;

      for (const line of lines) {
        let fixedLine = line;
        const trimmedLine = line.trim();

        // Check if we're entering or exiting a class definition block
        if (trimmedLine.match(/class\s+\w+\s*{/)) {
          inClassDefinition = true;
        } else if (inClassDefinition && trimmedLine === '}') {
          inClassDefinition = false;
        }

        // Only process relationship lines outside of class definitions
        if (!inClassDefinition) {
          // Fix incorrect relationship syntax (e.g., "User > OrderStatus" should be "User --> OrderStatus")
          const incorrectRelationMatch = trimmedLine.match(/^(\w+)\s+([<>])\s+(\w+)$/);
          if (incorrectRelationMatch) {
            const [, class1, relation, class2] = incorrectRelationMatch;
            const fixedRelation = relation === '>' ? '-->' : '<--';
            fixedLine = `${class1} ${fixedRelation} ${class2}`;
            console.log(`Fixed relationship syntax: "${trimmedLine}" -> "${fixedLine}"`);
          }

          // Fix missing relationship type (e.g., "User -- Order" should be "User --> Order")
          const missingArrowMatch = trimmedLine.match(/^(\w+)\s+--\s+(\w+)$/);
          if (missingArrowMatch) {
            const [, class1, class2] = missingArrowMatch;
            fixedLine = `${class1} --> ${class2}`;
            console.log(`Fixed missing arrow: "${trimmedLine}" -> "${fixedLine}"`);
          }
        }

        fixedLines.push(fixedLine);
      }

      return result; // Return the preprocessed result with ||--|| fixed
    },
    {
      name: 'class-diagram-legacy-relationship-fixer',
      priority: 85,
      diagramTypes: ['classdiagram']
    }
  );
  // Add a simple preprocessor for sequence diagram activation/deactivation issues
  registerPreprocessor((definition: string, diagramType: string) => {
    if (diagramType.toLowerCase() !== 'sequencediagram' && !definition.trim().startsWith('sequenceDiagram')) {
      return definition;
    }

    // This is a targeted fix for participant names that are also Mermaid keywords (e.g., 'opt', 'loop').
    // It finds message lines where a keyword is used as a participant and quotes it.
    const keywords = ['opt', 'alt', 'loop', 'par', 'and', 'else', 'end'];
    let processedDef = definition;

    keywords.forEach(keyword => {
      // Regex for keyword as target: e.g., A->>opt: message
      const targetRegex = new RegExp(`(->>|-->>|->>\\+|-->>\\+|->>-|-->>-)(\\s*)${keyword}\\b`, 'gi');
      processedDef = processedDef.replace(targetRegex, (match, arrow, space) => `${arrow}${space}"${keyword}"`);

      // Regex for keyword as source: e.g., opt->>A: message
      const sourceRegex = new RegExp(`^(\\s*)${keyword}\\b(\\s*)(->>|-->>|->>\\+|-->>\\+|->>-|-->>-)`, 'gim');
      processedDef = processedDef.replace(sourceRegex, (match, pre, post, arrow) => `${pre}"${keyword}"${post}${arrow}`);
    });

    return processedDef;
  }, {
    name: 'sequence-diagram-keyword-participant-fix',
    priority: 285,
    diagramTypes: ['sequencediagram']
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// G-40: mermaid dark-theme + gantt structural fixes
//   D-160 timeline dark palette (light-fill/light-text inconsistency)
//   D-161 linkStyle stroke override dropped under the dark visibility pass
//   D-170 gantt date gridlines painted OVER the task bars (z-order)
// These are pure/DOM helpers, unit-tested; the render-time wiring lives in
// mermaidPlugin.ts (theme variables + post-render passes).
// ─────────────────────────────────────────────────────────────────────────────

/**
 * D-160: explicit, internally-consistent timeline section palette for DARK.
 *
 * Mermaid v11's built-in `dark` theme derives `cScaleLabelN` self-referentially
 * (`cScaleLabel0 = this.cScaleLabel0 || this.cScale1`), so a section can end up
 * with a LIGHT `cScale` fill AND a LIGHT derived label (~1.6:1), while a
 * neighbour goes near-black and its grouping vanishes — the exact both-directions
 * mismatch in mermaid-w1-12 dark. We instead pair a light section FILL with a
 * DARK label per index (mirroring the working light theme), so every band is a
 * light plate with legible dark text regardless of the dark page behind it.
 *
 * Contrast (WCAG 2.x), verified in the G-40 test and with python3:
 *   label #1a1a1a on every fill  >= 8.44:1  (text floor 4.5 cleared)
 *   every fill on the dark page #2e3440 >= 6.06:1  (grouping boundary >= 3)
 * Only applied for dark + timeline, so pie/journey (which also read cScale*)
 * are untouched.
 */
export const TIMELINE_DARK_SECTION_FILLS = [
  '#a6cee3', '#b2df8a', '#fdbf6f', '#fb9a99',
  '#cab2d6', '#ffff99', '#c6dba0', '#f5cba0',
];
export const TIMELINE_DARK_SECTION_LABEL = '#1a1a1a';

export function buildTimelineDarkThemeVariables(): Record<string, string> {
  const vars: Record<string, string> = {};
  // Cover every index mermaid may reference (cScale0..12) by cycling the palette
  // so a timeline with >8 sections never falls back to the inconsistent default.
  for (let i = 0; i <= 12; i++) {
    const fill = TIMELINE_DARK_SECTION_FILLS[i % TIMELINE_DARK_SECTION_FILLS.length];
    vars[`cScale${i}`] = fill;
    vars[`cScaleLabel${i}`] = TIMELINE_DARK_SECTION_LABEL;
  }
  return vars;
}

/**
 * D-154 (mermaid-w1-03 dark): explicit DARK sequence-diagram NOTE colours.
 *
 * The dark `mermaid.initialize` themeVariables block set actor/loop/text
 * colours but never `noteBkgColor` / `noteTextColor`, so a sequence note fell
 * back to mermaid's dark-theme derived pair — a muted grey label on a slate
 * note plate (~2.81:1 in mermaid-w1-03 dark), below the 4.5:1 text floor. We
 * pin an opaque dark note plate with a near-white label, resolved for the DARK
 * theme only (the light branch never merges these, so mermaid's light note —
 * dark text on #fff5ad, 15.68:1 — is left byte-for-byte unchanged).
 *
 * Contrast (WCAG 2.x), verified with python3:
 *   label #eceff4 on note fill #3b4252 = 8.73:1  (text floor 4.5 cleared)
 *   note fill #3b4252 on dark page #1f1f1f       (plate boundary visible)
 * Exported for unit testing.
 */
export function buildSequenceNoteDarkThemeVariables(): Record<string, string> {
  return {
    noteBkgColor: '#3b4252',
    noteTextColor: '#eceff4',
    noteBorderColor: '#88c0d0',
  };
}

/**
 * D-155: count every flowchart link operator so `linkStyle <n>` validation uses
 * mermaid's TRUE 0-based edge count. The previous alternation only recognised
 * `-->`, `---`, `-.->` and marker arrows that ended in `>` (`--x>`/`--o>`), so
 * it missed thick links (`==>`, `===`, `==x`), marker links without the `>`
 * (`--x`, `--o`), dotted variants of any length (`-.-`, `-..->`), invisible
 * links (`~~~`) and bidirectional heads (`<-->`, `<==>`). Undercounting made
 * the linkstyle-fix preprocessor strip any override whose index landed past the
 * short count — the exact "linkStyle stroke override dropped" defect. One match
 * per operator: an optional leading `<`, a dash/equals/dotted/tilde body, and an
 * optional trailing arrowhead (`> x o`). Node text never contains these bodies,
 * so it cannot produce false positives.
 */
export function countFlowchartLinks(definition: string): number {
  const m = definition.match(/<?(?:-{2,}|={2,}|-\.+-|~{3,})[>xo]?/g);
  return m ? m.length : 0;
}

/** A parsed `linkStyle` stroke override. */
export interface LinkStyleStroke {
  /** Explicit edge indices, or 'default' for the catch-all linkStyle. */
  indices: number[] | 'default';
  /** The raw stroke colour the author asked for. */
  stroke: string;
}

/**
 * D-161: extract `linkStyle <idx|default> ... stroke:<colour>` directives from a
 * mermaid definition, in document order. Only the stroke colour is captured
 * (stroke-width and other props are left to mermaid).
 */
export function parseLinkStyleStrokes(definition: string): LinkStyleStroke[] {
  const out: LinkStyleStroke[] = [];
  for (const raw of definition.split('\n')) {
    const line = raw.trim();
    const m = line.match(/^linkStyle\s+(default|\d+(?:\s*,\s*\d+)*)\s+(.+)$/i);
    if (!m) continue;
    const strokeMatch = m[2].match(/(?:^|[;,\s])stroke\s*:\s*([^;,\s]+)/i);
    if (!strokeMatch) continue;
    const stroke = strokeMatch[1].trim();
    if (m[1].toLowerCase() === 'default') {
      out.push({ indices: 'default', stroke });
    } else {
      const idx = m[1].split(',').map(s => parseInt(s.trim(), 10)).filter(n => !isNaN(n));
      if (idx.length) out.push({ indices: idx, stroke });
    }
  }
  return out;
}

/**
 * D-161: re-apply explicit `linkStyle` edge strokes that the dark-theme
 * visibility pass (enhanceSVGVisibility) repaints with the theme lineColor,
 * silently discarding deliberately colour-coded edges.
 *
 * Only runs in DARK — in light the strokes are already honoured, so this leaves
 * the light render byte-identical (returns 0). The honoured colour is passed
 * through `ensureReadableFill` against the dark canvas so a dark-unfriendly
 * author stroke (e.g. #aa0000 = 2.15:1 on #1e1e1e) is HONOURED-THEN-LIGHTENED
 * to clear the 3:1 floor (#aa0000 -> #cc6666 = 4.49:1) rather than either being
 * dropped or left invisible.
 *
 * Returns the number of edges whose stroke was (re)applied.
 */
export function reapplyLinkStyleStrokes(svg: Element, definition: string, isDarkMode: boolean): number {
  if (!isDarkMode) return 0;
  const styles = parseLinkStyleStrokes(definition);
  if (styles.length === 0) return 0;

  let edges: Element[] = Array.from(svg.querySelectorAll('.edgePaths > path'));
  if (edges.length === 0) edges = Array.from(svg.querySelectorAll('path.flowchart-link'));
  if (edges.length === 0) edges = Array.from(svg.querySelectorAll('.edgePath path.path'));
  if (edges.length === 0) edges = Array.from(svg.querySelectorAll('.edgePath path'));
  if (edges.length === 0) return 0;

  let applied = 0;
  // D-421 (w3-05, linkstyle-stroke-low-contrast-on-cluster-fill:dark): a
  // linkStyle stroke that clears contrast against the dark CANVAS (#1e1e1e) can
  // still be low-contrast where the edge crosses a subgraph/cluster fill, which
  // is LIGHTER than the canvas (the dark clusterBkg is #2e3440). Contrast for a
  // lightened stroke DROPS as the background lightens, so when clusters are
  // present we resolve readability against the cluster fill (the worse case),
  // which also clears the darker canvas underneath. No cluster -> unchanged.
  const hasClusters = svg.querySelector('.cluster rect, g.cluster rect, .cluster > rect') !== null;
  const refBg = hasClusters ? '#2e3440' : CHART_DARK_BG;
  const apply = (el: Element, stroke: string) => {
    const safe = ensureReadableFill(stroke, refBg, '#88c0d0', 3);
    (el as unknown as SVGElement).style.setProperty('stroke', safe, 'important');
    // D-155 (regression, linkstyle-stroke-override-dropped:dark): tag every
    // edge whose author linkStyle colour we just honoured. The dark visibility
    // pass runs a DELAYED (500ms) re-run that repaints edges back to the theme
    // lineColor right at the ~500ms headless-capture boundary; the reapply
    // safety-net at 650ms lands AFTER capture, so the author colour is lost in
    // the captured frame and the fix oscillated verified<->regression. The
    // plugin adds `[data-ziya-linkstroke]` to the visibility pass's
    // skipSelectors, so tagging here removes the competing writer entirely
    // (deterministic — no timer race) rather than out-racing it.
    el.setAttribute('data-ziya-linkstroke', '1');
    applied++;
  };
  for (const s of styles) {
    if (s.indices === 'default') {
      edges.forEach(e => apply(e, s.stroke));
    } else {
      s.indices.forEach(i => { if (edges[i]) apply(edges[i], s.stroke); });
    }
  }
  return applied;
}

/**
 * D-170: move the gantt date-gridline group so it paints BEHIND the task bars.
 * Mermaid can emit `<g class="grid">` after the bars, so heavy vertical rules
 * slice through the bars (SVG paint order = document order). We relocate the
 * grid group to just before the first task bar's top-level sibling (keeping it
 * above section bands but below bars). No-op if the grid is already earlier than
 * the bars. Theme-independent. Returns true if it moved the grid.
 */
export function moveGanttGridBehind(svg: Element): boolean {
  const grid = svg.querySelector('g.grid') as Element | null;
  if (!grid || !grid.parentNode) return false;
  const parent = grid.parentNode as Element;

  const firstTask = parent.querySelector('rect.task, .task');
  let ref: ChildNode | null = null;
  if (firstTask) {
    let n: Node | null = firstTask;
    while (n && n.parentNode !== parent) n = n.parentNode;
    ref = (n as ChildNode) || null;
  }
  if (!ref) ref = parent.firstChild;
  if (!ref || ref === grid) return false;

  const kids = Array.from(parent.childNodes);
  if (kids.indexOf(grid) > kids.indexOf(ref as ChildNode)) {
    parent.insertBefore(grid, ref);
    return true;
  }
  return false;
}

/**
 * D-170 (secondary): a crit-task label's contrast depends on WHAT it sits on,
 * which mermaid decides per bar:
 *   - INSIDE-bar labels sit on the pure-red (#ff0000) crit fill. White is
 *     4.00:1 (under the 4.5 floor); black is 5.25:1 on that red in BOTH themes
 *     (the crit fill is theme-independent), so inside labels → black.
 *   - OUTSIDE-bar labels (`taskTextOutsideRight/Left`) sit on the chart
 *     BACKGROUND, not the red fill. Forcing black there is a bug: on the dark
 *     canvas (#1e1e1e) black is 1.26:1 — invisible. Outside labels must resolve
 *     from the theme: dark → #ffffff (16.67:1 on #1e1e1e), light → #000000
 *     (21:1 on #ffffff).
 * Guarded: only touches `.crit`-classed text, no-op otherwise.
 * Returns the number of text nodes recoloured.
 */
export function recolorGanttCritLabels(svg: Element, isDarkMode: boolean = false): number {
  let n = 0;
  // Inside-bar crit labels sit on the red fill → black is legible in both themes.
  const inside = svg.querySelectorAll('text.taskText.crit, .crit > text, text.crit');
  inside.forEach(t => {
    // Skip the outside variants (they also match `text.crit` via className scan
    // in some engines); those are handled below against the background.
    const cls = (t as Element).getAttribute('class') || '';
    if (/taskTextOutside/.test(cls)) return;
    (t as unknown as SVGElement).style.setProperty('fill', '#000000', 'important');
    n++;
  });
  // Outside-bar crit labels sit on the chart background → resolve from the theme.
  const outsideInk = isDarkMode ? '#ffffff' : '#000000';
  const outside = svg.querySelectorAll('text.taskTextOutsideRight.crit, text.taskTextOutsideLeft.crit');
  outside.forEach(t => {
    (t as unknown as SVGElement).style.setProperty('fill', outsideInk, 'important');
    n++;
  });
  return n;
}

/**
 * G-9c6f76 / D-294 (w3-11): spread quadrantChart data points that share
 * (near-)identical coordinates so their markers and labels stop stacking into
 * an unreadable smear.
 *
 * Mermaid's quadrant renderer places every point at its literal [x,y]. A spec
 * with several points at one coordinate — e.g. five points at [0.5, 0.5], the
 * quadrant-boundary intersection at the chart centre — renders all of them
 * exactly on top of one another, so N circles and N labels overprint. That is a
 * PLACEMENT collision, not a contrast problem: it is illegible in BOTH themes
 * (the dark w3-11 failure), and no colour change can fix it. The theme/contrast
 * side of D-294 (w1-13 quadrant point labels, w1-11 mindmap ribbons) is handled
 * separately by buildMermaidLightThemeVariables + enhanceSVGVisibility; this
 * pass only relocates colliding members and never touches any colour.
 *
 * Repair: cluster point groups whose centres are within a small proximity
 * radius and fan each cluster's members onto a rosette around their shared
 * centre, sized so adjacent circles clear one another. It is theme-independent
 * (identical maths in light and dark) and a no-op for charts whose points are
 * already distinct, so a well-placed quadrant chart is untouched.
 *
 * DOM shape (mermaid 11 quadrantRenderer, `dataPointGroup`):
 *   `g.data-points > g.data-point`, each holding a `<circle cx cy r>` and a
 *   `<text>` positioned by its own transform. Translating the whole
 *   `g.data-point` moves the circle and its label together, preserving the
 *   marker↔label relationship.
 *
 * @param svg   the rendered mermaid `<svg>` (or any ancestor of the points)
 * @param opts.minSeparation  minimum centre-to-centre gap to guarantee between
 *                            two members of a cluster (px, default 12)
 * @returns the number of point groups that were moved.
 */
export function dodgeQuadrantPointCollisions(
  svg: Element,
  opts: { minSeparation?: number } = {}
): number {
  const groups = Array.from(svg.querySelectorAll('g.data-point'));
  if (groups.length < 2) return 0;

  interface Pt { g: Element; cx: number; cy: number; r: number; }
  const pts: Pt[] = [];
  for (const g of groups) {
    const circle = g.querySelector('circle');
    const cx = parseFloat(circle?.getAttribute('cx') || 'NaN');
    const cy = parseFloat(circle?.getAttribute('cy') || 'NaN');
    let r = parseFloat(circle?.getAttribute('r') || '5');
    if (Number.isNaN(cx) || Number.isNaN(cy)) continue;
    if (Number.isNaN(r) || r <= 0) r = 5;
    pts.push({ g, cx, cy, r });
  }
  if (pts.length < 2) return 0;

  const minSep = Math.max(opts.minSeparation ?? 12, 1);

  // Union-find clustering by proximity: two points belong together when their
  // centres are closer than (roughly) the room their markers need.
  const n = pts.length;
  const uf = Array.from({ length: n }, (_, i) => i);
  const find = (i: number): number => (uf[i] === i ? i : (uf[i] = find(uf[i])));
  for (let i = 0; i < n; i++) {
    for (let j = i + 1; j < n; j++) {
      const dist = Math.hypot(pts[i].cx - pts[j].cx, pts[i].cy - pts[j].cy);
      // Collide when centres are within the larger of the markers' radii sum or
      // the requested minimum separation. A generous factor catches the near-
      // coincident sub-pixel case (e.g. [0.501, 0.499] beside [0.5, 0.5]).
      const collideDist = Math.max(pts[i].r + pts[j].r, minSep);
      if (dist <= collideDist) uf[find(i)] = find(j);
    }
  }

  const clusters = new Map<number, number[]>();
  for (let i = 0; i < n; i++) {
    const root = find(i);
    const arr = clusters.get(root);
    if (arr) arr.push(i); else clusters.set(root, [i]);
  }

  let moved = 0;
  for (const members of clusters.values()) {
    if (members.length < 2) continue;
    const k = members.length;
    // Shared centre = centroid of the colliding members (for exact overlaps this
    // is just the common point).
    const cxm = members.reduce((s, i) => s + pts[i].cx, 0) / k;
    const cym = members.reduce((s, i) => s + pts[i].cy, 0) / k;
    const rMax = Math.max(...members.map(i => pts[i].r));
    // Ring radius R such that the chord between two adjacent members,
    // 2*R*sin(pi/k), is at least the required separation (2*rMax so the circles
    // do not overlap, and never below minSep so labels have room).
    const wantGap = Math.max(2 * rMax, minSep);
    const ring = Math.max(wantGap / (2 * Math.sin(Math.PI / k)), rMax * 1.6);
    members.forEach((idx, order) => {
      const angle = (2 * Math.PI * order) / k - Math.PI / 2; // first member at top
      const dx = pts[idx].cx - cxm + ring * Math.cos(angle);
      const dy = pts[idx].cy - cym + ring * Math.sin(angle);
      const existing = (pts[idx].g.getAttribute('transform') || '').trim();
      const translate = `translate(${dx.toFixed(3)}, ${dy.toFixed(3)})`;
      pts[idx].g.setAttribute('transform', existing ? `${existing} ${translate}` : translate);
      moved++;
    });
  }
  return moved;
}

/**
 * G-4e869b / D-422 (mermaid w1-13 / w3-11 quadrantChart point labels, w1-11
 * mindmap link ribbons; LIGHT theme only): mermaid 11 paints these through its
 * embedded `<style>`/class palette rather than inline `fill`/`stroke`
 * attributes, and the quadrant renderer ignores the `quadrantPointTextFill`
 * light-theme init variable set by `buildMermaidLightThemeVariables`. The
 * universal `enhanceSVGVisibility` pass keys off inline paint and a fixed
 * selector list, so on the WHITE canvas the quadrant point labels stay white on
 * the pale quadrant fill (~1.02:1) and the mindmap branch ribbons keep their
 * pale per-branch pastel stroke (~1.05:1) — both far below their legibility
 * floor.
 *
 * This pass resolves each element's EFFECTIVE paint via `getComputedStyle` (the
 * embedded stylesheet is live post-render in the headless renderer, exactly as
 * `ensureShapeBordersAgainstCanvas.readPaint` does) and repaints ONLY when the
 * element has dissolved into the theme canvas, to the theme-resolved value:
 *   point-label text -> light `#1a1a1a` (17.40:1 on #ffffff) /
 *                       dark  `#f5f5f5` (15.29:1 on #1e1e1e); floor 4.5 (text)
 *   mindmap ribbon   -> light `#333333` (12.63:1 on #ffffff) /
 *                       dark  `#e6e6e6` (13.36:1 on #1e1e1e); floor 3.0 (graphic)
 * The repaint colour is chosen from `isDarkMode`, so it always lands on the
 * matching surface at strong contrast; a label/ribbon already legible in the
 * current theme (contrast >= its floor) is left byte-for-byte unchanged, which
 * is why the passing DARK renders — whose labels/ribbons are already light on
 * the dark canvas — are untouched. Returns the number of elements repainted.
 */
export function enhanceQuadrantAndMindmapLegibility(
  svg: Element,
  isDarkMode: boolean,
): number {
  const canvasHex = chartSurface(isDarkMode);
  const canvasRgb = resolveStyleColorToRgb(canvasHex);
  if (!canvasRgb) return 0;
  const ink = isDarkMode ? '#f5f5f5' : '#1a1a1a';       // point-label text
  const outline = isDarkMode ? '#e6e6e6' : '#333333';   // mindmap ribbon stroke
  const TEXT_FLOOR = 4.5;
  const GRAPHICAL_FLOOR = 3.0;

  // Effective paint: inline style, then presentation attribute, then the live
  // embedded stylesheet via getComputedStyle (mermaid 11's palette path).
  const readPaint = (el: Element, prop: string): string | null => {
    const styleAttr = el.getAttribute('style') || '';
    const m = styleAttr.match(new RegExp(prop + '\\s*:\\s*([^;!]+)', 'i'));
    if (m) return m[1].trim();
    const attr = el.getAttribute(prop);
    if (attr) return attr.trim();
    try {
      if (typeof window !== 'undefined' && window.getComputedStyle) {
        const c = (window.getComputedStyle(el as any) as any)[prop];
        if (c && c !== 'none') return String(c).trim();
      }
    } catch {
      /* jsdom / non-DOM: fall through */
    }
    return null;
  };

  // A paint has dissolved when it is absent/none/a paint-server ref, or resolves
  // to a colour whose contrast against the canvas is below `testFloor`. An
  // unresolvable token is treated as NOT dissolved (assume mermaid picked a
  // visible value) so a shape we cannot measure is never repainted.
  const dissolved = (paint: string | null, testFloor: number): boolean => {
    if (!paint || paint === 'none' || paint.indexOf('url(') !== -1) return true;
    const rgb = resolveStyleColorToRgb(paint);
    if (!rgb) return false;
    return contrastRatioRgb(rgb, canvasRgb) < testFloor;
  };

  let fixed = 0;

  // quadrantChart point labels: `<text>` inside `g.data-point` / `g.data-points`
  // (mermaid 11 quadrantRenderer). White-on-pale in light. Repaint to the theme
  // ink when the label's own fill has dissolved into the canvas — dark ink is
  // legible on any pale quadrant fill, so measuring against the canvas is a safe
  // proxy for the true (pale) label background.
  svg
    .querySelectorAll(
      'g.data-point text, g.data-points text, .data-point text, .data-points text',
    )
    .forEach((label) => {
      if (!(label.textContent || '').trim()) return;
      if (!dissolved(readPaint(label, 'fill'), TEXT_FLOOR)) return;
      const styleAttr = (label.getAttribute('style') || '')
        .replace(/fill\s*:[^;]*;?/gi, '')
        .replace(/^;+|;+$/g, '');
      const prefix = styleAttr ? styleAttr.replace(/;?$/, ';') : '';
      label.setAttribute('style', `${prefix}fill:${ink} !important;`);
      label.setAttribute('fill', ink);
      fixed++;
    });

  // mindmap link ribbons: `<path>` edges drawn in the pale per-branch section
  // palette. They carry the flow as a STROKE (no meaningful fill), so repaint
  // the stroke to the theme outline when it has dissolved into the canvas.
  svg
    .querySelectorAll(
      'g.mindmap-edges path, .mindmap-edges path, .edge path, path.edge, .mindmap-edge',
    )
    .forEach((ribbon) => {
      if (!dissolved(readPaint(ribbon, 'stroke'), GRAPHICAL_FLOOR)) return;
      const existingWidthRaw = readPaint(ribbon, 'stroke-width');
      const parsedWidth = existingWidthRaw ? parseFloat(existingWidthRaw) : NaN;
      const widthPx = !isNaN(parsedWidth) && parsedWidth > 1.5 ? parsedWidth : 1.5;
      const styleAttr = (ribbon.getAttribute('style') || '')
        .replace(/stroke\s*:[^;]*;?/gi, '')
        .replace(/stroke-width\s*:[^;]*;?/gi, '')
        .replace(/^;+|;+$/g, '');
      const prefix = styleAttr ? styleAttr.replace(/;?$/, ';') : '';
      ribbon.setAttribute(
        'style',
        `${prefix}stroke:${outline} !important;stroke-width:${widthPx}px !important;`,
      );
      ribbon.setAttribute('stroke', outline);
      fixed++;
    });

  return fixed;
}
