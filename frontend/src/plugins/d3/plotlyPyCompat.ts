/**
 * plotly.py idioms that plotly.js does not understand.
 *
 * A model that learned Plotly from Python writes figure JSON with things
 * plotly.py resolves before the figure reaches plotly.js. plotly.js raises
 * nothing for them; it ignores them and draws something else. Two are
 * repaired here.
 *
 * 1. Named colorscales
 *
 * plotly.js resolves a colorscale NAME against a fixed table of 18 scales
 * (PLOTLY_JS_NATIVE_COLORSCALES). plotly.py and Plotly Express accept
 * 76 more (Plasma, Inferno, Magma, Turbo, Spectral, RdYlGn, Tealgrn, ...),
 * resolving them to explicit stops in Python before the figure reaches
 * plotly.js. A figure written directly as JSON skips that step: plotly.js
 * does not recognise the name, raises nothing, and draws its default scale,
 * so the chart renders in colours the author did not ask for. The lookup is
 * also case-sensitive, so "viridis" falls back the same way.
 *
 * normalizeNamedColorscales rewrites every such name to what plotly.js
 * accepts: the canonical spelling for a native scale, an explicit
 * [[offset, colour], ...] array for a plotly.py scale. A "_r" suffix
 * (plotly.py's reversed variant) is honoured. An unknown name is left
 * alone and still falls back.
 *
 * PACKED holds each scale as its evenly spaced stops, six hex digits per
 * stop, taken from plotly.py's _plotly_utils/colors (sequential, diverging,
 * cyclical). Names plotly.js owns are not in it, because the two libraries
 * disagree on some of them (plotly.py's "Blues" is the ColorBrewer ramp).
 *
 * 2. layout.grid.shared_xaxes / shared_yaxes
 *
 * These are arguments of plotly.py's make_subplots, not layout.grid keys.
 * plotly.js drops them, so subplots meant to pan and zoom together keep
 * independent ranges. linkGridSharedAxes removes the keys and, for a plain
 * rows x columns grid with pattern "independent", sets "matches" on the
 * axes the traces use, which is what make_subplots itself emits.
 */

export const PLOTLY_JS_NATIVE_COLORSCALES = [
  'Blackbody', 'Bluered', 'Blues', 'Cividis', 'Earth', 'Electric', 'Greens',
  'Greys', 'Hot', 'Jet', 'Picnic', 'Portland', 'Rainbow', 'RdBu', 'Reds',
  'Viridis', 'YlGnBu', 'YlOrRd',
];

const PACKED: Record<string, string> = {
  Aggrnyl: '2456680f72790d8f8139ab7e6ec574a9dc67edef5d',
  Agsunset: '4b2991872ca2c0369dea4f88fa7876f6a97aedd9a3',
  algae: 'd6f9cfbae4ae9cd18f7cbf7355ae5b259d51078a4e0d7547175f3d194b31173723112414',
  amp: 'f1ecece6d1cbddb6aad59c89cd8167c46649ba4a2fac2c24951327780e28590d1f3c0911',
  Armyrose: '798234a3ad62d0d3a2fdfbe4f0c6c3df91a3d46780',
  balance: '171c42293a8f0b66bd4590b98eb5c2d2d8dbe6d2ccd59d89c46548ac2b24780e283c0911',
  Blugrn: 'c4e6c396d2a46dbc904da28436877a266b6e1d4f60',
  Bluyl: 'f7feaeb7e6a57ccba246aea008909900718b045275',
  BrBG: '5430058c510abf812ddfc27df6e8c3f5f5f5c7eae580cdc135978f01665e003c30',
  Brwnyl: 'ede5cfe0c2a2d39c83c1766fa65461813753541f3f',
  BuGn: 'f7fcfde5f5f9ccece699d8c966c2a441ae76238b45006d2c00441b',
  BuPu: 'f7fcfde0ecf4bfd3e69ebcda8c96c68c6bb188419d810f7c4d004b',
  Burg: 'ffc6c4f4a3a8e38191cc607dad466c8b3058672044',
  Burgyl: 'fbe6c5f5ba98ee8a82dc7176c8586c9c3f5d70284a',
  curl: '141d431c485d1273753f9c8199bd9cdfe1d3f1dacee0a089cb6563a436606f175b330d35',
  Darkmint: 'd2fbd4a5dbc27bbcb0559c9e3a7c89235d72123f5a',
  deep: 'fdfdccceecb39cdba56fc9a356b1a34c99a044829b3e6c963e528f403c73362b4d271a2c',
  delta: '101f3f263e901e6ea13c9aab8cc1bad9e5daefe29cc3b63b739805227824124e2b172312',
  dense: 'e6f0f0bfdde59cc9e281b4e3739ae4757fdd7864ca774aaf71328d641f68501442360e24',
  Edge: '3131313d019d3810dc2d47f92593ff2adef660fdfaaefdfff3f3f1fffda9fafd5bf7da29ff8e25f8432dd90d3997023d313131',
  Emrld: 'd3f2a397e1966cc08b4c9b82217a79105965074050',
  Fall: '3d5941778868b5b991f6edbdedbb8ade8a5aca562c',
  Geyser: '00808070a494b4c8a8f6edbdedbb8ade8a5aca562c',
  GnBu: 'f7fcf0e0f3dbccebc5a8ddb57bccc44eb3d32b8cbe0868ac084081',
  gray: '0000001010102626263b3b3b5150506665657c7b7a929291ababaac5c5c3e0e0dffefefd',
  haline: '29186b2a23a00f4799125f8e267489358888419d8551b27c6fc66ba0d65bd4e170fdee99',
  HSV: 'ff0000ffa700afff0008ff0000ff9f00b7ff0010ff9700ffff00bfff0000',
  ice: '0305121919332c2a573a3c7d3e53a03e6db24886bb599fc472b8cd95cfd8c0e5e8eafcfd',
  IceFire: '000000001f4d0037860e58a8217eb830a4ca54c8df9be4efe1e9d1f3d573e7b000da8200c65400ac23018200004c0000000000',
  Inferno: '0000041b0c414a0c6b781c6da52c60cf4446ed6925fb9b06f7d13dfcffa4',
  Magenta: 'f3cbd3eaa9bddd88acca699db14d8e91357d6c2167',
  Magma: '000004180f3d440f76721f819e2f7fcd4071f1605dfd9668feca8dfcfdbf',
  matter: 'fdedb0facd91f6ad77f08e62e76d54d85053c3385aa828608a1d636b185d4c15502f0f3d',
  Mint: 'e4f1e1b4d9cc89c0b663a6a0448c8a2872740d585f',
  mrybm: 'f884f7f968c4ea4388cf244bb51a15bd4304cc6904d58f04cfaa27a19f62588a932269c43e3ef06b4ef9956bfacd7dfef884f7',
  mygbm: 'ef55f1fb84cefbafa1fcd471f0ed35c6e51696d31061c10b31ac284390643d719a284ec82e21ea6324f59139fac543faef55f1',
  Oranges: 'fff5ebfee6cefdd0a2fdae6bfd8d3cf16913d94801a636037f2704',
  OrRd: 'fff7ecfee8c8fdd49efdbb84fc8d59ef6548d7301fb300007f0000',
  Oryel: 'ecda9aefc47ef3ad6af7945df97b57f66356ee4d5a',
  oxy: '3f050565060d8a1109605f5f7776768e8d8da6a6a5c1c0bfdededceff85ae6d229dcae19',
  Peach: 'fde0c5facba6f8b58bf59e72f2855def6a4ceb4a40',
  Phase: 'a7770cc56033d94360dd26a3c43be09961f45f7fe42890b70f978827994f778d11a7770c',
  Pinkyl: 'fef6b5ffdd9affc285ffa679fa8a76f16d7ae15383',
  PiYG: '8e0152c51b7dde77aef1b6dafde0eff7f7f7e6f5d0b8e1867fbc414d9221276419',
  Plasma: '0d088746039f7201a89c179ebd3786d8576bed7953fb9f3afdca26f0f921',
  Plotly3: '0508b81910d83c19f06b1cfb981cfdbf1cfddd2bfdf246fefc67fdfe88fcfea5fdfebefefec3fe',
  PRGn: '40004b762a839970abc2a5cfe7d4e8f7f7f7d9f0d3a6dba05aae611b783700441b',
  PuBu: 'fff7fbece7f2d0d1e6a6bddb74a9cf3690c00570b0045a8d023858',
  PuBuGn: 'fff7fbece2f0d0d1e6a6bddb67a9cf3690c002818a016c59014636',
  PuOr: '7f3b08b35806e08214fdb863fee0b6f7f7f7d8daebb2abd28073ac5427882d004b',
  PuRd: 'f7f4f9e7e1efd4b9dac994c7df65b0e7298ace125698004367001f',
  Purp: 'f3e0f7e4c7f1d1afe8b998dd9f82ce826dba63589f',
  Purples: 'fcfbfdefedf5dadaebbcbddc9e9ac8807dba6a51a354278f3f007d',
  Purpor: 'f9dddaf2b9c4e597b9ce78b3ad5fad834ba0573b88',
  RdGy: '67001fb2182bd6604df4a582fddbc7ffffffe0e0e0bababa8787874d4d4d1a1a1a',
  RdPu: 'fff7f3fde0ddfcc5c0fa9fb5f768a1dd3497ae017e7a017749006a',
  RdYlBu: 'a50026d73027f46d43fdae61fee090ffffbfe0f3f8abd9e974add14575b4313695',
  RdYlGn: 'a50026d73027f46d43fdae61fee08bffffbfd9ef8ba6d96a66bd631a9850006837',
  Redor: 'f6d2a9f5b78ef19c7cea8171dd686cca5268b13f64',
  solar: '3313174f1c216c2424872f209d4219ae5814bc6f13c78916d1a420d9c02cdede3be0fd4a',
  Spectral: '9e0142d53e4ff46d43fdae61fee08bffffbfe6f598abdda466c2a53288bd5e4fa2',
  speed: 'fefccdefe19cddc96ac2b63b9da7157499054b8a142379240b642c124e2b193822172312',
  Sunset: 'f3e79bfac484f8a07eeb7f86ce6693a059a05c53a5',
  Sunsetdark: 'fcde9cfaa476f0746ee34f6fdc3977b9257a7c1d6f',
  Teal: 'd1eeeaa8dbd985c4c968abb84f90a63b738f2a5674',
  Tealgrn: 'b0f2bc89e8ac67dba54cc8a338b2a32c98a0257d98',
  Tealrose: '00939272aaa1b1c7b3f1eac8e5b9add98994d0587e',
  tempo: 'fef5f4dee0d2bdceb599bd9c6ead8a419d8119897d127475195e6a1c485d193350141d43',
  Temps: '00939239b1859ccb86e9e29ceeb479e88471cf597e',
  thermal: '0323330d306435329b5d3e997e4d8f9e5987c16479e17161f68b45fbad3cf6d346e7fa5a',
  Tropic: '009b9e42b7b9a7d3d4f1f1f1e4c1d9d691c1c75dab',
  turbid: 'e8f5abdcdb89d1c16bc7a853ba8f42aa793c97673a815738684835503b2e392d25221e1b',
  Turbo: '30123b4145ab4675ed39a2fc1bcfd424eca661fc6ca4fc3bd1e834f3c63afe9b2df36315d93806b119017a0402',
  Twilight: 'e2d9e29ebbc96785be5e43a54212574713408e2c50ba6657ceac94e2d9e2',
  YlGn: 'ffffe5f7fcb9d9f0a3addd8e78c67941ab5d238443006837004529',
  YlOrBr: 'ffffe5fff7bcfee391fec44ffe9929ec7014cc4c02993404662506',
};

export const PLOTLY_PY_COLORSCALE_NAMES = Object.keys(PACKED);

const NATIVE_BY_LOWER = new Map(PLOTLY_JS_NATIVE_COLORSCALES.map(n => [n.toLowerCase(), n] as [string, string]));
const PACKED_BY_LOWER = new Map(Object.entries(PACKED).map(([n, v]) => [n.toLowerCase(), v] as [string, string]));

type Stops = Array<[number, string]>;

function unpack(packed: string, reversed: boolean): Stops {
  const colours: string[] = [];
  for (let i = 0; i < packed.length; i += 6) colours.push('#' + packed.slice(i, i + 6));
  if (reversed) colours.reverse();
  const last = colours.length - 1;
  return colours.map((c, i) => [i / last, c] as [number, string]);
}

export type ResolvedColorscale =
  | { kind: 'native'; name: string; reversed: boolean }
  | { kind: 'stops'; stops: Stops };

/** Resolve a colorscale name. Returns null for a name neither library
 *  defines, and for a string that is not a name (a JSON-encoded array). */
export function resolveColorscaleName(value: string): ResolvedColorscale | null {
  let key = value.trim().toLowerCase();
  if (!key || key[0] === '[') return null;
  let reversed = false;
  if (key.endsWith('_r')) { reversed = true; key = key.slice(0, -2); }
  const native = NATIVE_BY_LOWER.get(key);
  if (native) return { kind: 'native', name: native, reversed };
  const packed = PACKED_BY_LOWER.get(key);
  if (packed) return { kind: 'stops', stops: unpack(packed, reversed) };
  return null;
}

/** layout.colorscale holds default scales under these keys instead of
 *  under a key named "colorscale". */
const LAYOUT_DEFAULT_SCALE_KEYS = ['sequential', 'sequentialminus', 'diverging'];

function rewriteScaleSlot(container: any, key: string, allowReverseFlag: boolean): any {
  const value = container[key];
  if (typeof value !== 'string') return container;
  const r = resolveColorscaleName(value);
  if (!r) return container;
  if (r.kind === 'stops') return { ...container, [key]: r.stops };
  if (!r.reversed) return r.name === value ? container : { ...container, [key]: r.name };
  // A reversed native scale: plotly.js has the stops, so name it and flip
  // the sibling reversescale flag. Where there is no such flag the name is
  // left alone.
  if (!allowReverseFlag) return container;
  return { ...container, [key]: r.name, reversescale: !container.reversescale };
}

function walk(node: any): any {
  if (Array.isArray(node)) {
    // Data arrays (x, y, z rows) hold primitives; nothing to rewrite.
    if (node.length === 0 || node[0] === null || typeof node[0] !== 'object') return node;
    let changed = false;
    const out = node.map(x => { const n = walk(x); if (n !== x) changed = true; return n; });
    return changed ? out : node;
  }
  if (!node || typeof node !== 'object') return node;
  let out: any = node;
  for (const k of Object.keys(node)) {
    const v = node[k];
    if (v && typeof v === 'object') {
      let nv = walk(v);
      if (k === 'colorscale' && !Array.isArray(nv)) {
        for (const dk of LAYOUT_DEFAULT_SCALE_KEYS) nv = rewriteScaleSlot(nv, dk, false);
      }
      if (nv !== v) { if (out === node) out = { ...node }; out[k] = nv; }
    }
  }
  return rewriteScaleSlot(out, 'colorscale', true);
}

/** Rewrite every colorscale name in a spec (traces, marker/line, coloraxis,
 *  layout defaults, frames) to a form plotly.js resolves. Returns the input
 *  by reference when nothing changes. */
export function normalizeNamedColorscales<T>(spec: T): T {
  return walk(spec);
}

type SharedMode = 'columns' | 'rows' | 'all';

function sharedMode(value: any, whenTrue: SharedMode): SharedMode | null {
  if (value === true) return whenTrue;
  return value === 'columns' || value === 'rows' || value === 'all' ? value : null;
}

/** Axis ids ("x", "x2", ...) that at least one trace is drawn on. */
function usedAxisNumbers(data: any, letter: 'x' | 'y'): Set<number> {
  const used = new Set<number>();
  if (!Array.isArray(data)) return used;
  const re = new RegExp('^' + letter + '(\\d*)$');
  for (const trace of data) {
    if (!trace || typeof trace !== 'object') continue;
    const ref = trace[letter + 'axis'];
    if (ref === undefined || ref === null) { used.add(1); continue; }
    const m = re.exec(String(ref));
    if (m) used.add(m[1] === '' ? 1 : Number(m[1]) || 1);
  }
  return used;
}

/** Translate make_subplots' shared_xaxes / shared_yaxes, written into
 *  layout.grid, to axis "matches". The keys are always removed. Axes are
 *  linked only for a grid whose cell-to-axis mapping is the default one
 *  (pattern "independent", no subplots / xaxes / yaxes override), and an
 *  axis that already sets "matches" keeps it. */
export function linkGridSharedAxes<T extends { data?: any; layout?: any }>(spec: T): T {
  const layout = spec && spec.layout;
  const grid = layout && layout.grid;
  if (!grid || typeof grid !== 'object' || Array.isArray(grid)) return spec;
  if (!('shared_xaxes' in grid) && !('shared_yaxes' in grid)) return spec;

  const { shared_xaxes, shared_yaxes, ...restGrid } = grid;
  const nextLayout: any = { ...layout, grid: restGrid };
  const rows = Number(grid.rows);
  const columns = Number(grid.columns);
  const plainGrid = grid.pattern === 'independent'
    && Number.isInteger(rows) && Number.isInteger(columns) && rows > 0 && columns > 0
    && !grid.subplots && !grid.xaxes && !grid.yaxes;

  if (plainGrid) {
    const plans: Array<['x' | 'y', SharedMode | null]> = [
      ['x', sharedMode(shared_xaxes, 'columns')],
      ['y', sharedMode(shared_yaxes, 'rows')],
    ];
    for (const [letter, mode] of plans) {
      if (!mode) continue;
      const used = usedAxisNumbers(spec.data, letter);
      for (let n = 2; n <= rows * columns; n++) {
        if (!used.has(n)) continue;
        const row = Math.floor((n - 1) / columns);
        const column = (n - 1) % columns;
        const anchor = mode === 'all' ? 1 : mode === 'columns' ? column + 1 : row * columns + 1;
        if (anchor === n || !used.has(anchor)) continue;
        const key = letter + 'axis' + n;
        const current = nextLayout[key] && typeof nextLayout[key] === 'object' ? nextLayout[key] : {};
        if (current.matches) continue;
        nextLayout[key] = { ...current, matches: anchor === 1 ? letter : letter + anchor };
      }
    }
  }
  return { ...spec, layout: nextLayout };
}
