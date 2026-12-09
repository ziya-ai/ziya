/**
 * The preprocessor chain must leave the newer mermaid diagram types parseable.
 *
 * - kanban and mindmap share an indentation grammar that rejects a blank line
 *   after the header. The catch-all 'syntax-fixer' pass inserted one whenever
 *   the first entry began with a capital letter, giving
 *   "Expecting 'SPACELINE', 'NL', 'EOF', got 'SPACELIST'".
 * - packet-beta was replaced by a flowchart by a fallback written for a
 *   mermaid version without packet support; mermaid 12 renders it natively.
 * - block-beta, architecture-beta, radar-beta and treemap-beta must pass
 *   through unchanged.
 *
 * Each case goes through preprocessDefinition both without a mermaid object
 * and with one (the path mermaid.render takes, which adds type normalisation).
 */

import { preprocessDefinition, initMermaidEnhancer } from '../mermaidEnhancer';

beforeAll(() => {
  initMermaidEnhancer();
});

// mermaid.parse is async in mermaid 10+, which is all the enhancer relies on.
const fakeMermaid = { parse: (_def: string) => Promise.resolve(true) };

const run = (def: string): string[] => {
  const type = def.split('\n')[0].trim().split(' ')[0];
  return [
    preprocessDefinition(def, type),
    preprocessDefinition(def, type, fakeMermaid),
    preprocessDefinition(def), // type sniffed from the definition
  ];
};

const KANBAN = [
  'kanban',
  '  Todo',
  '    [Create Documentation]',
  '    docs[Create Blog about the new diagram]',
  '  id7[In progress]',
  '    id6[Create renderer so that it works in all cases]',
  '  id11[Done]',
  '    id5[define getData]',
].join('\n');

const MINDMAP = ['mindmap', '  Root', '    Alpha', '      Beta', '    Gamma'].join('\n');

describe('indentation-grammar diagrams keep their line structure', () => {
  it.each([
    ['kanban', KANBAN],
    ['mindmap', MINDMAP],
  ])('%s gets no blank line inserted', (_name, def) => {
    for (const out of run(def)) {
      expect(out).not.toMatch(/\n[ \t]*\n/);
      expect(out.split('\n')).toEqual(def.split('\n'));
    }
  });

  it('kanban behind an init directive is still recognised', () => {
    const def = "%%{init: {'theme': 'default'}}%%\n" + KANBAN;
    const out = preprocessDefinition(def);
    expect(out).toContain('kanban\n  Todo\n');
  });

  it('the syntax-fixer pass still runs for other diagram types', () => {
    // Positive control: the same pass spaces a tight arrow and still splits
    // sections in a flowchart, so the skip above is not the pass being absent.
    const out = preprocessDefinition('flowchart LR\n  a-->b', 'flowchart');
    expect(out).toContain('a --> b');
    const seq = preprocessDefinition('sequenceDiagram\n  Alice->>Bob: hi', 'sequenceDiagram');
    expect(seq).toMatch(/sequenceDiagram\n\s*\n\s*Alice/);
  });
});

describe('packet-beta stays a packet diagram', () => {
  const PACKET = 'packet-beta\n0-15: "Source Port"\n16-31: "Destination Port"\n32-47: "Length"\n48-63: "Checksum"';

  it('is not rewritten into a flowchart', () => {
    for (const out of run(PACKET)) {
      expect(out.trimStart().startsWith('packet-beta')).toBe(true);
      expect(out).not.toMatch(/graph TD|-->/);
      expect(out).toContain('0-15: "Source Port"');
      expect(out).toContain('48-63: "Checksum"');
    }
  });

  it('still gets unquoted field labels quoted', () => {
    const out = preprocessDefinition('packet-beta\n0-15: Source Port', 'packet-beta');
    expect(out).toContain('0-15: "Source Port"');
  });
});

describe('other newer types pass through unchanged', () => {
  it.each([
    ['block-beta', 'block-beta\n  columns 3\n  a["Ingress"] b["Queue"] c["Egress"]\n  d["Scheduler"]:3\n  a --> b\n  b --> c'],
    ['architecture-beta', 'architecture-beta\n  group api(cloud)[API]\n  service db(database)[Database] in api\n  service server(server)[Server] in api\n  db:L -- R:server'],
    ['radar-beta', 'radar-beta\n  title Skills\n  axis a["Speed"], b["Cost"], c["Safety"], d["Reach"]\n  curve x["A"]{4, 3, 5, 2}\n  max 5'],
    ['treemap-beta', 'treemap-beta\n"Disk"\n    "var"\n        "log": 45\n        "cache": 15\n    "usr"\n        "lib": 30'],
  ])('%s', (_name, def) => {
    for (const out of run(def)) {
      expect(out).toBe(def);
    }
  });
});
