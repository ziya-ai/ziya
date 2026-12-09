/**
 * Regression tests for quoteRequirementReservedWords.
 *
 * Mermaid's requirementDiagram lexer is case-insensitive and tries keyword
 * rules before free text, so a bare name or value that starts with a keyword
 * as a whole word fails to parse:
 *   element drill { type: test }
 *   -> "Expecting 'unqString', 'qString', got 'VERIFY_TEST'"
 * Double-quoting is accepted for element type/docref, requirement id/text,
 * block names and relationship endpoints, but NOT for risk / verifymethod.
 *
 * Every expected output below was parsed with the real mermaid 12.2.0
 * `mermaid.parse` (which does not initialise under jsdom, so it cannot run
 * here). The pipeline cases go through preprocessDefinition and so fail
 * against a tree where the pass is not registered.
 */
import {
  quoteRequirementReservedWords,
  isRequirementDiagramForQuoting,
} from '../mermaidRequirementReservedWords';
import { preprocessDefinition, initMermaidEnhancer } from '../mermaidEnhancer';

beforeAll(() => {
  initMermaidEnhancer();
});

const REQ = [
  '  requirement r1 {',
  '    id: 1',
  '    text: hello',
  '    risk: low',
  '    verifymethod: test',
  '  }',
];

const element = (...props: string[]) =>
  ['requirementDiagram', ...REQ, '  element e1 {', ...props, '  }', '  e1 - satisfies -> r1'].join('\n');

// Verbatim from the failing render.
const FAILING = [
  'requirementDiagram',
  '  requirement uptime {',
  '    id: 1',
  '    text: 99.9 percent monthly',
  '    risk: high',
  '    verifymethod: analysis',
  '  }',
  '  performanceRequirement failover {',
  '    id: 2',
  '    text: under 30 s',
  '    risk: medium',
  '    verifymethod: test',
  '  }',
  '  element drill {',
  '    type: test',
  '  }',
  '  failover - derives -> uptime',
  '  drill - verifies -> failover',
].join('\n');

describe('isRequirementDiagramForQuoting', () => {
  it('recognizes the header, incl. after a directive or comment', () => {
    expect(isRequirementDiagramForQuoting('requirementDiagram\n element a {\n type: x\n }')).toBe(true);
    expect(isRequirementDiagramForQuoting('%%{init:{}}%%\n\nrequirementDiagram\n')).toBe(true);
  });
  it('rejects other diagram types and bad input', () => {
    expect(isRequirementDiagramForQuoting('flowchart LR\n test --> high')).toBe(false);
    expect(isRequirementDiagramForQuoting(null as unknown as string)).toBe(false);
  });
});

describe('quoteRequirementReservedWords — element values', () => {
  it.each([
    'test', 'Test', 'analysis', 'inspection', 'demonstration',
    'high', 'medium', 'low', 'satisfies', 'contains', 'element',
    'requirement', 'id', 'text', 'type', 'docref', 'style', 'class',
    'test case', 'high-level design', 'low latency',
  ])('quotes type and docref value %p', (word) => {
    const out = quoteRequirementReservedWords(element(`    type: ${word}`, `    docref: ${word}`));
    expect(out).toContain(`    type: "${word}"`);
    expect(out).toContain(`    docref: "${word}"`);
  });

  it.each(['simulation', 'Entity', 'word doc', 'reqs/test_entity', 'testing', 'lowest', 'test_case', 'my test'])(
    'leaves the plain value %p bare',
    (word) => {
      const src = element(`    type: ${word}`, `    docRef: ${word}`);
      expect(quoteRequirementReservedWords(src)).toBe(src);
    },
  );

  it('quotes values holding characters the free-text rule stops at', () => {
    const out = quoteRequirementReservedWords(element('    type: k=v', '    docref: a:b'));
    expect(out).toContain('type: "k=v"');
    expect(out).toContain('docref: "a:b"');
  });

  it('turns single quotes into double quotes', () => {
    expect(quoteRequirementReservedWords(element("    type: 'test'"))).toContain('type: "test"');
  });

  it('leaves a value with an interior double quote alone (it already parses; the grammar has no escape)', () => {
    const src = element('    type: say "hi"');
    expect(quoteRequirementReservedWords(src)).toBe(src);
  });

  it('repairs a double-quoted value that holds further double quotes', () => {
    // What requirement-master-fix produces for `text: say "hi"`.
    const src = ['requirementDiagram', '  requirement r1 {', '    id: 1', '    text: "say "hi""', '    risk: low', '    verifymethod: test', '  }'].join('\n');
    expect(quoteRequirementReservedWords(src)).toContain(`text: "say 'hi'"`);
  });

  it('leaves an already double-quoted value alone and is idempotent', () => {
    const src = element('    type: "test"');
    expect(quoteRequirementReservedWords(src)).toBe(src);
    const once = quoteRequirementReservedWords(element('    type: test'));
    expect(quoteRequirementReservedWords(once)).toBe(once);
  });
});

describe('quoteRequirementReservedWords — requirement blocks', () => {
  const req = (kind: string, name: string, id: string, text: string) =>
    ['requirementDiagram', `  ${kind} ${name} {`, `    id: ${id}`, `    text: ${text}`, '    risk: high', '    verifymethod: test', '  }'].join('\n');

  it('quotes reserved id and text in every requirement kind', () => {
    for (const kind of ['requirement', 'functionalRequirement', 'performanceRequirement', 'designConstraint']) {
      const out = quoteRequirementReservedWords(req(kind, 'r1', 'test', 'high availability'));
      expect(out).toContain('id: "test"');
      expect(out).toContain('text: "high availability"');
    }
  });

  it('never quotes risk or verifymethod (the grammar requires bare keywords)', () => {
    const out = quoteRequirementReservedWords(req('requirement', 'r1', 'test', 'test'));
    expect(out).toContain('    risk: high');
    expect(out).toContain('    verifymethod: test');
    expect(out).not.toMatch(/risk:\s*"/);
    expect(out).not.toMatch(/verifymethod:\s*"/);
  });

  it('leaves ordinary ids and text bare', () => {
    const src = req('requirement', 'test_req', 'UC001', 'the test text.');
    expect(quoteRequirementReservedWords(src)).toBe(src);
  });
});

describe('quoteRequirementReservedWords — names and relationships', () => {
  it('quotes a reserved block name and every relationship endpoint that uses it', () => {
    const src = [
      'requirementDiagram', ...REQ,
      '  element test {', '    type: x', '  }',
      '  test - satisfies -> r1',
      '  r1 <- copies - test',
    ].join('\n');
    const out = quoteRequirementReservedWords(src);
    expect(out).toContain('  element "test" {');
    expect(out).toContain('  "test" - satisfies -> r1');
    expect(out).toContain('  r1 <- copies - "test"');
    expect(out).toContain('  requirement r1 {');
  });

  it('quotes a reserved requirement name but keeps a class shorthand', () => {
    const out = quoteRequirementReservedWords(
      ['requirementDiagram', '  requirement high:::important {', '    id: 1', '    text: t', '    risk: low', '    verifymethod: test', '  }'].join('\n'),
    );
    expect(out).toContain('  requirement "high":::important {');
  });

  it('does not touch a valid styled diagram', () => {
    const src = [
      'requirementDiagram', '  direction LR',
      '  requirement r1:::important {', '    id: 1', '    text: "quoted text"', '    risk: low', '    verifymethod: test', '  }',
      '  element "my elem" {', '    type: "test"', '  }',
      '  "my elem" - satisfies -> r1',
      '  classDef important fill:#f96',
      '  %% test - a comment that looks like a relationship -> x',
    ].join('\n');
    expect(quoteRequirementReservedWords(src)).toBe(src);
  });
});

describe('quoteRequirementReservedWords — scope', () => {
  it('returns other diagram types unchanged', () => {
    const flow = 'flowchart LR\n  test - satisfies -> high\n  element test {';
    expect(quoteRequirementReservedWords(flow)).toBe(flow);
  });
});

describe('preprocessDefinition applies the repair (registration seam)', () => {
  it('repairs the diagram that failed to render', () => {
    const out = preprocessDefinition(FAILING, 'requirementDiagram');
    expect(out).toMatch(/element\s+drill\s*\{\s*\n\s*type: "test"/);
    // The rest of the pipeline still ran and the diagram is otherwise intact.
    expect(out).toMatch(/text:\s*"99\.9 percent monthly"/);
    expect(out).toMatch(/verifymethod:\s*analysis/);
    expect(out).toContain('drill - verifies -> failover');
  });

  it('re-quotes an id whose quotes an earlier pass strips', () => {
    const src = ['requirementDiagram', '  requirement r1 {', '    id: "test"', '    text: t', '    risk: low', '    verifymethod: test', '  }'].join('\n');
    expect(preprocessDefinition(src, 'requirementDiagram')).toMatch(/id: "test"/);
  });

  it('works when the diagram type is sniffed rather than passed', () => {
    expect(preprocessDefinition(FAILING)).toMatch(/type: "test"/);
  });

  it('leaves a non-reserved element type bare', () => {
    const src = element('    type: simulation');
    expect(preprocessDefinition(src, 'requirementDiagram')).toMatch(/type: simulation/);
  });

  it('does not quote flowchart node ids that are requirement keywords', () => {
    const out = preprocessDefinition('flowchart LR\n  test --> high', 'flowchart');
    expect(out).not.toContain('"test"');
    expect(out).not.toContain('"high"');
  });
});
