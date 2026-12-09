/**
 * Ziya's D2 renderer is an in-house parser + ELK layout, not the Terrastruct D2
 * compiler, and implements a subset of the language. Four defects in how the
 * unimplemented part (and one stylesheet collision) showed:
 *
 *  1. `shape: sequence_diagram` (root or container) fell through to the
 *     simple-node branch: a box with id "shape" labelled "sequence_diagram" was
 *     drawn and the messages became a node-link graph. Now refused with the
 *     reason, as a `data-diagram-error` card.
 *  2. `grid-rows` / `grid-columns` / gaps became boxes labelled "2", "3". Now
 *     ignored, with a notice under the drawing and a console warning.
 *  3. `shape: class` parsed its members but drew a plain rect, dropping them.
 *     Now drawn as a titled box with one row per member (as sql_table).
 *  4. The container rect carried class `container`, which the app stylesheet
 *     (`.container { height: calc(...) }`, index.css) stretched to the
 *     viewport height. Now `d2-container`.
 *
 * DIRECTION: every describe block below fails against the unpatched plugin
 * (phantom `shape` / `grid-rows` nodes; no `unsupported`; class box 40px high;
 * rect class `container`).
 */
import {
  D2Parser,
  d2Plugin,
  d2SqlColumns,
  d2NodeBoxSize,
  d2UnsupportedNotices,
  D2_SEQUENCE_UNSUPPORTED,
} from '../d2Plugin';

const parse = (def: string): any => new D2Parser().parse(def);
const nodeIds = (out: any) => out.nodes.map((n: any) => n.originalId).sort();

const SEQ = [
  'shape: sequence_diagram',
  'client -> api: POST /order',
  'api -> db: INSERT',
  'db -> api: ok',
  'api -> client: 201',
].join('\n');

const CLASS = [
  'Parser: {',
  '  shape: class',
  '  +tokens: "[]Token"',
  '  -pos: int',
  '  +parse(): AST',
  '}',
  'Lexer: {',
  '  shape: class',
  '  +next(): Token',
  '}',
  'Parser -> Lexer: uses',
].join('\n');

const GRID = [
  'dash: Dashboard {',
  '  grid-rows: 2',
  '  grid-columns: 3',
  '  a: CPU',
  '  b: Mem',
  '  c: Disk',
  '}',
].join('\n');

describe('parser: scope keywords are not nodes', () => {
  test('root `shape: sequence_diagram` is recorded, not drawn as a box', () => {
    const out = parse(SEQ);
    expect(nodeIds(out)).toEqual(['api', 'client', 'db']);
    expect(out.edges).toHaveLength(4); // the path ran: messages still parsed
    expect(out.unsupported).toEqual([
      { feature: 'sequence_diagram', scope: '', detail: 'shape: sequence_diagram' },
    ]);
  });

  test('`shape: sequence_diagram` inside a container names that container', () => {
    const out = parse('seq: Order flow {\n  shape: sequence_diagram\n  client -> api: POST\n}');
    expect(nodeIds(out)).toEqual(['seq.api', 'seq.client']);
    expect(out.unsupported).toEqual([
      { feature: 'sequence_diagram', scope: 'seq', detail: 'shape: sequence_diagram' },
    ]);
  });

  test('grid keys in a container are recorded once per scope and leave the children', () => {
    const out = parse(GRID);
    expect(nodeIds(out)).toEqual(['dash.a', 'dash.b', 'dash.c']);
    expect(out.unsupported).toEqual([{ feature: 'grid', scope: 'dash', detail: 'grid-rows: 2' }]);
  });

  test('root grid keys', () => {
    const out = parse('grid-columns: 2\nhorizontal-gap: 10\na\nb');
    expect(nodeIds(out)).toEqual(['a', 'b']);
    expect(out.unsupported.map((u: any) => u.feature)).toEqual(['grid']);
  });

  test('a container-level shape other than sequence_diagram is recorded as scope-shape', () => {
    const out = parse('box {\n  shape: cylinder\n  a\n}');
    expect(nodeIds(out)).toEqual(['box.a']);
    expect(out.unsupported).toEqual([{ feature: 'scope-shape', scope: 'box', detail: 'shape: cylinder' }]);
  });

  test('a node body `shape:` is still the node attribute and records nothing', () => {
    const out = parse('db: Orders {\n  shape: cylinder\n}\napi -> db');
    expect(out.nodes.find((n: any) => n.originalId === 'db').shape).toBe('cylinder');
    expect(out.unsupported).toEqual([]);
  });

  test('a supported diagram records nothing', () => {
    expect(parse('a -> b: x\nc: C {shape: circle}').unsupported).toEqual([]);
  });
});

describe('class shape: members are rows', () => {
  test('members are kept on the node and sized into the box', () => {
    const out = parse(CLASS);
    expect(nodeIds(out)).toEqual(['Lexer', 'Parser']);
    const p = out.nodes.find((n: any) => n.originalId === 'Parser');
    expect(p.shape).toBe('class');
    expect(d2SqlColumns(p)).toEqual(['+tokens: []Token', '-pos: int', '+parse(): AST']);
    expect(d2NodeBoxSize(p).height).toBeGreaterThan(d2NodeBoxSize({ id: 'Parser', label: 'Parser' }).height + 40);
    expect(out.unsupported).toEqual([]);
  });
});

describe('d2UnsupportedNotices', () => {
  test('grid and scope-shape get a sentence; sequence_diagram does not (it is refused)', () => {
    const notices = d2UnsupportedNotices([
      { feature: 'grid', scope: 'dash', detail: 'grid-rows: 2' },
      { feature: 'grid', scope: '', detail: 'grid-columns: 2' },
      { feature: 'scope-shape', scope: 'box', detail: 'shape: cylinder' },
      { feature: 'sequence_diagram', scope: '', detail: 'shape: sequence_diagram' },
    ]);
    expect(notices).toHaveLength(2);
    expect(notices[0]).toMatch(/grid layout.*not supported.*in "dash".*at the top level/);
    expect(notices[1]).toMatch(/"shape: cylinder" in "box"/);
    expect(d2UnsupportedNotices([])).toEqual([]);
    expect(d2UnsupportedNotices(undefined)).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// Render level, through d2Plugin.render — the surface the chat and
// render_diagram use. elkjs is an echo layout; d3 is a recording mock.
// ---------------------------------------------------------------------------
jest.mock('elkjs', () => ({
  __esModule: true,
  default: class {
    async layout(graph: any) {
      const place = (g: any): any => ({
        ...g,
        children: (g.children || []).map((c: any, i: number) => place({
          ...c, x: i * 200, y: i * 100, width: c.width || 100, height: c.height || 50,
        })),
      });
      return place(graph);
    }
  },
}));

type El = { tag: string; attrs: Record<string, any>; text?: any; datum: any };

function recorder() {
  const store: El[] = [];
  function sel(els: El[], data: any[] | null, mode: 'normal' | 'enter'): any {
    const self: any = { __isSel: true };
    self.append = (tag: string) => {
      let created: El[];
      if (mode === 'enter' && data && data.length) {
        created = data.map((d) => { const e: El = { tag, attrs: {}, datum: d }; store.push(e); return e; });
      } else if (mode === 'enter') {
        created = [];
      } else {
        const e: El = { tag, attrs: {}, datum: els[0] ? els[0].datum : undefined };
        store.push(e);
        created = [e];
      }
      return sel(created, null, 'normal');
    };
    self.select = () => sel(els, null, 'normal');
    self.selectAll = () => sel([], null, 'normal');
    self.data = (arr: any[]) => sel([], Array.isArray(arr) ? arr : [], 'normal');
    self.enter = () => sel(els, data, 'enter');
    self.attr = (k: string, v: any) => {
      els.forEach((e, i) => { e.attrs[k] = typeof v === 'function' ? v(e.datum, i) : v; });
      return self;
    };
    self.style = () => self;
    self.text = (v: any) => {
      els.forEach((e, i) => { e.text = typeof v === 'function' ? v(e.datum, i) : v; });
      return self;
    };
    self.each = function (fn: any) {
      els.forEach((e, i) => { fn.call(sel([e], null, 'normal'), e.datum, i); });
      return self;
    };
    return self;
  }
  const d3: any = { select: (arg: any) => (arg && arg.__isSel ? arg : sel([], null, 'normal')) };
  return { d3, store };
}

async function render(def: string, isDark = false) {
  const { d3, store } = recorder();
  const container = document.createElement('div');
  await d2Plugin.render!(container, d3, { type: 'd2', definition: def } as any, isDark);
  return { container, store };
}

describe('render', () => {
  let warn: jest.SpyInstance;
  beforeEach(() => { warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined); });
  afterEach(() => warn.mockRestore());

  for (const isDark of [false, true]) {
    test(`a sequence diagram is refused with the reason, nothing drawn [dark=${isDark}]`, async () => {
      const { container, store } = await render(SEQ, isDark);
      const card = container.querySelector('[data-diagram-error]');
      expect(card).not.toBeNull();
      expect(card!.getAttribute('data-diagram-error')).toBe(D2_SEQUENCE_UNSUPPORTED);
      expect(card!.textContent).toContain('sequenceDiagram'); // names the alternative
      expect(store.filter((e) => e.tag === 'svg')).toHaveLength(0);
    });
  }

  test('a sequence diagram nested in a container is refused too', async () => {
    const { container } = await render('seq: Flow {\n  shape: sequence_diagram\n  a -> b: hi\n}\nx -> y');
    expect(container.querySelector('[data-diagram-error]')).not.toBeNull();
  });

  test('grid keys: drawn without phantom boxes, with a notice and a console warning', async () => {
    const { container, store } = await render(GRID);
    expect(container.querySelector('[data-diagram-error]')).toBeNull();
    const labels = store.filter((e) => e.tag === 'tspan').map((e) => e.text);
    expect(labels.sort()).toEqual(['CPU', 'Disk', 'Mem']);
    const note = container.querySelector('[data-diagram-notice]');
    expect(note).not.toBeNull();
    expect(note!.textContent).toMatch(/grid layout.*not supported.*in "dash"/);
    expect(warn.mock.calls.some((c) => /^D2: D2 grid layout/.test(String(c[0])))).toBe(true);
  });

  test('a supported diagram has no notice and no error', async () => {
    const { container, store } = await render('a -> b: x');
    expect(store.some((e) => e.tag === 'svg')).toBe(true);
    expect(container.querySelector('[data-diagram-notice]')).toBeNull();
    expect(container.querySelector('[data-diagram-error]')).toBeNull();
  });

  test('class members are drawn as text rows inside a box grown to hold them', async () => {
    const { store } = await render(CLASS);
    const texts = store.filter((e) => e.tag === 'text').map((e) => e.text);
    expect(texts).toEqual(expect.arrayContaining(['Parser', '+tokens: []Token', '-pos: int', '+parse(): AST', 'Lexer', '+next(): Token']));
    const parserRect = store.find((e) => e.tag === 'rect' && e.datum && e.datum.originalId === 'Parser');
    expect(parserRect).toBeDefined();
    expect(parserRect!.attrs.height).toBeGreaterThanOrEqual(26 + 3 * 20);
  });

  test('the container rect does not carry the app-wide `container` class', async () => {
    const { store } = await render('cloud {\n  lb: LB\n  app: App\n  lb -> app\n}');
    const rects = store.filter((e) => e.tag === 'rect');
    expect(rects.some((e) => e.attrs['class'] === 'd2-container')).toBe(true);
    expect(rects.some((e) => e.attrs['class'] === 'container')).toBe(false);
  });
});
