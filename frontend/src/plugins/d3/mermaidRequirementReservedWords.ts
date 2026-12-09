/**
 * Quote requirementDiagram names and free-text values that collide with the
 * grammar's keywords.
 *
 * Mermaid's requirement lexer is case-insensitive and tries its keyword rules
 * before the free-text rule, so a bare value or name that STARTS WITH a
 * keyword as a whole word is lexed as that keyword:
 *   element drill { type: test }
 *   -> "Expecting 'unqString', 'qString', got 'VERIFY_TEST'"
 * The same happens for `type: high-level design`, `docref: test plan`,
 * `id: test`, `element test {`, `test - satisfies -> r1`. A double-quoted
 * string is accepted in every one of those positions.
 *
 * Rewritten: element `type` / `docref`, requirement `id` / `text`, block
 * names, and relationship endpoints. A value is quoted only when it would not
 * lex as plain text (keyword prefix, or a character outside word / space /
 * dot / slash); single-quoted values become double-quoted.
 * Never rewritten: `risk` and `verifymethod` (the grammar requires bare
 * keywords there), values already in double quotes, comments, and any diagram
 * that is not a requirementDiagram.
 */

const KEYWORDS = [
  'id', 'text', 'risk', 'verifymethod',
  'requirement', 'functionalrequirement', 'interfacerequirement',
  'performancerequirement', 'physicalrequirement', 'designconstraint',
  'low', 'medium', 'high',
  'analysis', 'demonstration', 'inspection', 'test',
  'element', 'contains', 'copies', 'derives', 'satisfies', 'verifies',
  'refines', 'traces', 'type', 'docref', 'style', 'classdef', 'class',
];

const KEYWORD_PREFIX = new RegExp(`^(?:${KEYWORDS.join('|')})\\b`, 'i');

// Text the lexer's free-text rule takes whole, with margin: it stops at
// `: , { < > - =`, so anything beyond word chars, space, dot and slash is quoted.
const SAFE_BARE = /^\w[\w ./]*$/;

const BLOCK_HEAD =
  /^(\s*)(requirement|functionalRequirement|interfaceRequirement|performanceRequirement|physicalRequirement|designConstraint|element)(\s+)(.+?)(\s*(?::::[^{]*)?\{\s*)$/i;
const PROPERTY = /^(\s*)(id|text|type|docref)(\s*:\s*)(.*?)\s*$/i;
const RELATIONSHIP =
  /^(\s*)(.+?)(\s+(?:<-|-)\s*(?:contains|copies|derives|satisfies|verifies|refines|traces)\s*(?:->|-)\s+)(.+?)\s*$/i;

export function isRequirementDiagramForQuoting(definition: string): boolean {
  if (typeof definition !== 'string') return false;
  for (const line of definition.split('\n')) {
    const t = line.trim();
    if (!t || t.startsWith('%%')) continue;
    return /^requirementDiagram\b/i.test(t);
  }
  return false;
}

function quoteIfNeeded(raw: string): string {
  let v = raw.trim();
  if (!v) return raw;
  if (/^"[^"]*"$/.test(v)) return v;
  const wrapped = v.length >= 2 && (/^'.*'$/.test(v) || /^".*"$/.test(v));
  if (wrapped) v = v.slice(1, -1);
  // An unwrapped value with a double quote inside it (`say "hi"`) is one
  // free-text token to the lexer unless it starts with the quote or with a
  // keyword, so it is left as written.
  if (!wrapped && v.includes('"') && !v.startsWith('"')
    && SAFE_BARE.test(v.replace(/"/g, '')) && !KEYWORD_PREFIX.test(v)) return v;
  // The grammar has no escape for a double quote inside a string.
  const bare = v.replace(/"/g, "'");
  if (!bare.trim()) return raw;
  if (bare === v && SAFE_BARE.test(bare) && !KEYWORD_PREFIX.test(bare)) return bare;
  return `"${bare}"`;
}

export function quoteRequirementReservedWords(definition: string): string {
  if (!isRequirementDiagramForQuoting(definition)) return definition;

  let block: 'element' | 'requirement' | null = null;

  return definition
    .split('\n')
    .map((line) => {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith('%%')) return line;

      if (block) {
        if (trimmed === '}') {
          block = null;
          return line;
        }
        const p = line.match(PROPERTY);
        if (!p) return line;
        const key = p[2].toLowerCase();
        const freeText =
          block === 'element' ? key === 'type' || key === 'docref' : key === 'id' || key === 'text';
        if (!freeText) return line;
        return `${p[1]}${p[2]}${p[3]}${quoteIfNeeded(p[4])}`;
      }

      const h = line.match(BLOCK_HEAD);
      if (h) {
        block = h[2].toLowerCase() === 'element' ? 'element' : 'requirement';
        return `${h[1]}${h[2]}${h[3]}${quoteIfNeeded(h[4])}${h[5]}`;
      }

      const r = line.match(RELATIONSHIP);
      if (r) return `${r[1]}${quoteIfNeeded(r[2])}${r[3]}${quoteIfNeeded(r[4])}`;

      return line;
    })
    .join('\n');
}
