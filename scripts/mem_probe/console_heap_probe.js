// Ziya heap attribution probe.  Paste into the DevTools console of a tab
// whose JS heap is large.  Takes no heap snapshot: it walks the React fiber
// tree and estimates how much data each piece of component state, ref and
// context value holds, so the result says WHICH state is big.
//
// It sees only what React holds (hook state, refs, memo values, class state,
// context values).  Module-level caches, closures and detached DOM are not
// visible to it; if `reactHeldMB` is far below `heapMB`, the rest needs a
// heap snapshot (DevTools > Memory).
//
// Sizes are estimates: string length counts as bytes (a non-Latin1 string is
// twice that), each object 16 bytes plus 8 per field.  Every object and every
// long string is counted once, under the first owner reached.
//
// Result: printed, left in window.__heapProbe, copied to the clipboard.
(async () => {
  const mem = performance.memory || {};
  const out = {
    upHours: +(performance.now() / 3.6e6).toFixed(2),
    heapMB: Math.round((mem.usedJSHeapSize || 0) / 1048576),
    heapTotalMB: Math.round((mem.totalJSHeapSize || 0) / 1048576),
    domNodes: document.getElementsByTagName('*').length,
    conv: sessionStorage.getItem('ZIYA_CURRENT_CONVERSATION_ID'),
  };

  const makeSizer = () => {
    const seen = new WeakSet();
    const seenStr = new Set();
    return (root) => {
      let bytes = 0;
      const stack = [root];
      while (stack.length) {
        const v = stack.pop();
        const t = typeof v;
        if (t === 'string') {
          if (v.length > 64) { if (seenStr.has(v)) continue; seenStr.add(v); }
          bytes += v.length;
          continue;
        }
        if (t === 'number' || t === 'boolean') { bytes += 8; continue; }
        if (t !== 'object' || v === null || seen.has(v)) continue;
        seen.add(v);
        try {
          if (typeof Node !== 'undefined' && v instanceof Node) continue;
          if (v === window || v.$$typeof) continue;
          if ('stateNode' in v && 'memoizedProps' in v) continue; // a fiber
          if (v instanceof ArrayBuffer || ArrayBuffer.isView(v)) { bytes += v.byteLength; continue; }
          bytes += 16;
          if (v instanceof Map) { for (const [k, x] of v) { stack.push(k); stack.push(x); } bytes += v.size * 16; continue; }
          if (v instanceof Set) { for (const x of v) stack.push(x); bytes += v.size * 8; continue; }
          if (Array.isArray(v)) { bytes += v.length * 8; for (let i = 0; i < v.length; i++) stack.push(v[i]); continue; }
          const keys = Object.keys(v);
          bytes += keys.length * 8;
          for (const k of keys) stack.push(v[k]);
        } catch (e) { /* exotic object: skip */ }
      }
      return bytes;
    };
  };

  const shape = (v) => {
    if (v === null || typeof v !== 'object') return typeof v === 'string' ? 'string(' + v.length + ')' : typeof v;
    if (v instanceof Map) { const f = v.values().next().value; return 'Map(' + v.size + ') of ' + shape1(f); }
    if (v instanceof Set) return 'Set(' + v.size + ')';
    if (Array.isArray(v)) return 'Array(' + v.length + ') of ' + shape1(v[0]);
    return shape1(v);
  };
  const shape1 = (v) => {
    if (v === null || typeof v !== 'object') return typeof v === 'string' ? 'string' : typeof v;
    if (Array.isArray(v)) return 'Array(' + v.length + ')';
    if (v instanceof Map) return 'Map(' + v.size + ')';
    try { return '{' + Object.keys(v).slice(0, 8).join(',') + '}'; } catch (e) { return 'object'; }
  };

  const rootEl = document.getElementById('root');
  const key = rootEl && Object.keys(rootEl).find((k) => k.startsWith('__reactContainer$'));
  if (!key) { console.log('heap probe: no React root found on #root'); return; }
  let top = rootEl[key];
  if (top.stateNode && top.stateNode.current) top = top.stateNode.current;

  // Pass 1: find arrays of conversations (objects with id + messages[]).
  const isConvList = (a) => Array.isArray(a) && a.length > 0 && a[0] && typeof a[0] === 'object'
    && 'id' in a[0] && Array.isArray(a[0].messages);
  const convLists = [];
  const slots = []; // { owner, slot, value }
  const fibers = [top];
  let fiberCount = 0;
  while (fibers.length) {
    const f = fibers.pop();
    fiberCount++;
    if (f.sibling) fibers.push(f.sibling);
    if (f.child) fibers.push(f.child);
    const ty = f.type;
    const name = (ty && (ty.displayName || ty.name || (ty.render && (ty.render.displayName || ty.render.name))
      || (ty.type && (ty.type.displayName || ty.type.name)))) || (typeof ty === 'string' ? ty : 'tag' + f.tag);
    if (f.tag === 10) { // context provider
      slots.push({ owner: name + '<Provider>', slot: 'value', value: f.memoizedProps && f.memoizedProps.value });
    } else if (f.tag === 1) { // class component
      slots.push({ owner: name, slot: 'state', value: f.memoizedState });
    } else if (f.tag === 0 || f.tag === 11 || f.tag === 14 || f.tag === 15) {
      let h = f.memoizedState, i = 0;
      while (h && typeof h === 'object' && 'next' in h && i < 500) {
        slots.push({ owner: name, slot: 'hook' + i, value: h.memoizedState });
        h = h.next; i++;
      }
    }
  }
  out.fibers = fiberCount;

  const seenLists = new Set();
  for (const s of slots) {
    const cands = [s.value, s.value && s.value.current, Array.isArray(s.value) ? s.value[0] : null];
    for (const c of cands) if (isConvList(c) && !seenLists.has(c)) { seenLists.add(c); convLists.push(c); }
  }
  // Report the largest list (the provider's state); the others are views of it.
  convLists.sort((a, b) => b.length - a.length);
  if (convLists.length) {
    const list = convLists[0];
    const sizeConv = makeSizer();
    const rows = list.map((c) => {
      const msgs = c.messages || [];
      let images = 0;
      for (const m of msgs) if (m && Array.isArray(m.images)) images += m.images.length;
      return { id: String(c.id).slice(0, 8), title: String(c.title || '').slice(0, 40), shell: !!c._isShell,
        msgs: msgs.length, images, bytes: sizeConv(c) };
    });
    const total = rows.reduce((a, r) => a + r.bytes, 0);
    const full = rows.filter((r) => !r.shell && r.msgs > 2);
    out.conversations = {
      lists: convLists.length,
      count: rows.length,
      shells: rows.filter((r) => r.shell).length,
      withFullMessages: full.length,
      fullMessagesMB: +(full.reduce((a, r) => a + r.bytes, 0) / 1048576).toFixed(1),
      totalMB: +(total / 1048576).toFixed(1),
      largest: rows.sort((a, b) => b.bytes - a.bytes).slice(0, 12)
        .map((r) => ({ ...r, MB: +(r.bytes / 1048576).toFixed(2), bytes: undefined })),
    };
  }

  // Pass 2: attribute everything React holds, each object counted once.
  const size = makeSizer();
  const agg = {};
  let held = 0;
  for (const s of slots) {
    const b = size(s.value);
    held += b;
    if (b < 4096) continue;
    const k = s.owner + ' ' + s.slot + ' ' + shape(s.value && typeof s.value === 'object' && 'current' in s.value
      && Object.keys(s.value).length === 1 ? s.value.current : s.value);
    const r = agg[k] || (agg[k] = { n: 0, bytes: 0 });
    r.n++; r.bytes += b;
  }
  out.reactHeldMB = +(held / 1048576).toFixed(1);
  out.topHolders = Object.entries(agg).sort((a, b) => b[1].bytes - a[1].bytes).slice(0, 25)
    .map(([k, v]) => [+(v.bytes / 1048576).toFixed(2), v.n, k.slice(0, 200)]);

  window.__heapProbe = out;
  const txt = JSON.stringify(out, null, 1);
  console.log(txt);
  try { await navigator.clipboard.writeText(txt); console.log('heap probe: copied to clipboard'); }
  catch (e) { console.log('heap probe: run copy(JSON.stringify(__heapProbe)) to copy'); }
})();
