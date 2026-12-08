#!/usr/bin/env node
// Heap snapshots of a Ziya tab: at idle floor, mid-stream, and after the
// stream.  Each snapshot is aggregated by node class (self size + count) and
// detached DOM nodes are counted separately, so the three can be diffed.
//
//   node --max-old-space-size=8192 scripts/mem_probe/heapsnap.mjs --port 1989 \
//        --title "<sidebar title fragment>" --stream "<prompt>" [--mid 25]
//
// Output: .ziya/mem-probe/<run>.heap.<phase>.{heapsnapshot,agg.json}
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', '..');
const puppeteer = require(path.join(ROOT, 'tests/mermaid_validator/node_modules/puppeteer-core'));

const args = Object.fromEntries(process.argv.slice(2).reduce((acc, a, i, arr) => {
    if (a.startsWith('--')) acc.push([a.slice(2), arr[i + 1] && !arr[i + 1].startsWith('--') ? arr[i + 1] : 'true']);
    return acc;
}, []));
const PORT = args.port || '1989';
const MID_S = Number(args.mid || 25);
const OUT = path.resolve(ROOT, args.out || '.ziya/mem-probe');
fs.mkdirSync(OUT, { recursive: true });
const run = new Date().toISOString().replace(/[:.]/g, '-');
const log = (...a) => console.log(new Date().toISOString().slice(11, 19), ...a);
const sleep = ms => new Promise(r => setTimeout(r, ms));

const browser = await puppeteer.launch({
    executablePath: args.chrome || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    headless: true, args: ['--no-sandbox', '--js-flags=--expose-gc'], defaultViewport: { width: 1600, height: 1100 },
});
const page = await browser.newPage();
const cdp = await page.createCDPSession();
await cdp.send('HeapProfiler.enable');
await cdp.send('Performance.enable');

async function snapshot(label) {
    await cdp.send('HeapProfiler.collectGarbage');
    await sleep(500);
    const file = path.join(OUT, `${run}.heap.${label}.heapsnapshot`);
    const ws = fs.createWriteStream(file);
    const onChunk = ({ chunk }) => ws.write(chunk);
    cdp.on('HeapProfiler.addHeapSnapshotChunk', onChunk);
    const t = Date.now();
    await cdp.send('HeapProfiler.takeHeapSnapshot', { reportProgress: false, captureNumericValue: false });
    cdp.off('HeapProfiler.addHeapSnapshotChunk', onChunk);
    await new Promise(r => ws.end(r));
    const { metrics } = await cdp.send('Performance.getMetrics');
    const m = Object.fromEntries(metrics.map(x => [x.name, x.value]));
    log(`[${label}] snapshot ${(fs.statSync(file).size / 1048576).toFixed(0)} MB in ${((Date.now() - t) / 1000).toFixed(1)}s; heapUsed=${(m.JSHeapUsedSize / 1048576).toFixed(0)}MB nodes=${m.Nodes}`);
    return aggregate(file, label);
}

// Aggregate self_size and count by node name; count Detached DOM separately.
function aggregate(file, label) {
    const snap = JSON.parse(fs.readFileSync(file, 'utf8'));
    const f = snap.snapshot.meta.node_fields;
    const types = snap.snapshot.meta.node_types[0];
    const N = f.length, iType = f.indexOf('type'), iName = f.indexOf('name'), iSize = f.indexOf('self_size');
    const iDet = f.indexOf('detachedness');
    const nodes = snap.nodes, strings = snap.strings;
    const byName = new Map();
    let detachedCount = 0, detachedBytes = 0, total = 0;
    const detachedByName = new Map();
    for (let i = 0; i < nodes.length; i += N) {
        const type = types[nodes[i + iType]];
        let name = strings[nodes[i + iName]];
        const size = nodes[i + iSize];
        total += size;
        const key = type === 'object' || type === 'native' ? name : `(${type})`;
        const e = byName.get(key) || { count: 0, bytes: 0 };
        e.count++; e.bytes += size; byName.set(key, e);
        const detached = (iDet >= 0 && nodes[i + iDet] === 2) || /^Detached /.test(name);
        if (detached) {
            detachedCount++; detachedBytes += size;
            const d = detachedByName.get(name) || { count: 0, bytes: 0 };
            d.count++; d.bytes += size; detachedByName.set(name, d);
        }
    }
    const top = (m, n, by) => [...m.entries()].sort((a, b) => b[1][by] - a[1][by]).slice(0, n)
        .map(([k, v]) => ({ name: k, count: v.count, mb: +(v.bytes / 1048576).toFixed(2) }));
    const agg = {
        label, totalMB: +(total / 1048576).toFixed(1), nodeCount: nodes.length / N,
        detached: { count: detachedCount, mb: +(detachedBytes / 1048576).toFixed(2), top: top(detachedByName, 15, 'count') },
        topByBytes: top(byName, 30, 'bytes'), topByCount: top(byName, 30, 'count'),
    };
    fs.writeFileSync(path.join(OUT, `${run}.heap.${label}.agg.json`), JSON.stringify(agg, null, 2));
    log(`[${label}] heap ${agg.totalMB} MB, ${agg.nodeCount} nodes; detached DOM: ${detachedCount} nodes / ${agg.detached.mb} MB`);
    for (const r of agg.topByBytes.slice(0, 12)) log(`   ${String(r.mb).padStart(8)} MB  ${String(r.count).padStart(8)}  ${r.name}`);
    return agg;
}

// ── open the conversation the same way probe.mjs does ─────────────────────
await page.goto(`http://localhost:${PORT}/`, { waitUntil: 'networkidle2', timeout: 90_000 });
await sleep(12_000);
if (args.title) {
    const tab = await page.evaluateHandle(() => [...document.querySelectorAll('button, [role="tab"], div, span')]
        .find(e => e.children.length === 0 && e.textContent.trim() === 'Chats'));
    if (tab && tab.asElement()) { await tab.asElement().click(); await sleep(3000); }
    const clicked = await page.evaluate((needle) => {
        const all = [...document.querySelectorAll('div, span, p')].filter(e => e.textContent.includes(needle));
        const deepest = all.sort((a, b) => b.textContent.length - a.textContent.length).pop();
        if (!deepest) return null;
        deepest.click();
        return deepest.textContent.slice(0, 80);
    }, args.title);
    log('clicked:', clicked);
    await sleep(10_000);
}
log('rendered .message-content nodes:', await page.evaluate(() => document.querySelectorAll('.message-content').length));

const result = { port: PORT, title: args.title, phases: {} };
result.phases.floor = await snapshot('floor');

if (args.stream && args.stream !== 'true') {
    const input = await page.$('[contenteditable="true"][data-placeholder]');
    await input.focus();
    await page.keyboard.type(args.stream);
    await page.keyboard.press('Enter');
    log(`sent prompt; snapshot in ${MID_S}s`);
    await sleep(MID_S * 1000);
    const streaming = await page.evaluate(() => /feedback for running tools/i.test(
        document.querySelector('[contenteditable="true"][data-placeholder]')?.getAttribute('data-placeholder') || ''));
    log('still streaming at mid snapshot:', streaming);
    result.phases.mid = await snapshot('mid');
    // wait for the stream to end
    const t0 = Date.now();
    while (Date.now() - t0 < 300_000) {
        await sleep(2000);
        const s = await page.evaluate(() => /feedback for running tools/i.test(
            document.querySelector('[contenteditable="true"][data-placeholder]')?.getAttribute('data-placeholder') || ''));
        if (!s) break;
    }
    await sleep(5000);
    result.phases.after = await snapshot('after');
}
fs.writeFileSync(path.join(OUT, `${run}.heap.summary.json`), JSON.stringify(result, null, 2));
log('summary →', path.join(OUT, `${run}.heap.summary.json`));
await browser.close();
