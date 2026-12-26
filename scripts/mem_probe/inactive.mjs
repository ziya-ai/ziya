#!/usr/bin/env node
// Fresh-tab diagnostic: reload with a saved conversation id and report what
// the tab holds for it (IndexedDB record, the server's list entry, what the
// pane shows) and every console line that names it.
//
// Read-only: every request other than GET / OPTIONS is aborted from the
// first navigation, so the tab cannot write to the server.
//
// Usage: node scripts/mem_probe/inactive.mjs <port> <conversationId> <projectId> [waitMs]
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', '..');
const puppeteer = require(path.join(ROOT, 'tests/mermaid_validator/node_modules/puppeteer-core'));
const [port = '6969', conv = '', projectId = '', wait = '30000'] = process.argv.slice(2);
const short = conv.slice(0, 8);
const browser = await puppeteer.launch({
    executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    headless: true, args: ['--no-sandbox'], defaultViewport: { width: 1600, height: 1100 },
});
const page = await browser.newPage();
const aborted = [];
await page.setRequestInterception(true);
// POSTs that only read.  Blocking bulk-get would itself keep a body from loading.
const READ_POST = /\/chats\/bulk-get$|\/token-count$|\/accurate-token-count$|\/context-estimate$|\/files\/validate$/;
page.on('request', req => {
    if (req.method() === 'GET' || req.method() === 'OPTIONS') return req.continue();
    if (req.method() === 'POST' && READ_POST.test(new URL(req.url()).pathname)) return req.continue();
    aborted.push(`${req.method()} ${new URL(req.url()).pathname}`);
    return req.abort();
});
let phase = 'first-load';
const t0 = Date.now();
const KEEP = new RegExp(`${short}|HISTORY_CORRUPTION|RESTORED|Saved conversation ID|FORCE LOAD|ORPHAN|server fallback|PRELOAD|placeholder|RECOVERY|inactive`, 'i');
page.on('console', async m => {
    const t = m.text();
    if (!KEEP.test(t)) return;
    console.log(`[${phase} +${((Date.now() - t0) / 1000).toFixed(1)}s] ${m.type()} ${t.slice(0, 300)}`);
    if (!/HISTORY_CORRUPTION/.test(t)) return;
    // The record the sidebar found, as the tab holds it.
    try {
        const rec = await m.args()[2].evaluate(r => ({
            isActive: r.isActive, _isShell: r._isShell, full: r._fullMessageCount,
            n: Array.isArray(r.messages) ? r.messages.length : null, projectId: r.projectId,
            _version: r._version, lastAccessedAt: r.lastAccessedAt, isGlobal: r.isGlobal,
            keys: Object.keys(r).join(','),
        }));
        console.log('  record in memory:', JSON.stringify(rec));
    } catch (e) { console.log('  record unreadable:', String(e).slice(0, 120)); }
});
const state = () => page.evaluate(async (id, pid) => {
    const out = {
        sessConv: sessionStorage.getItem('ZIYA_CURRENT_CONVERSATION_ID'),
        msgNodes: document.querySelectorAll('.conversation-messages-container > .message').length,
        emptyBanner: /No messages in this conversation yet/.test(document.body.innerText),
        awaiting: !!document.querySelector('.conversation-awaiting-body'),
    };
    try {
        const dbs = await indexedDB.databases();
        out.idb = [];
        for (const d of dbs) {
            const db = await new Promise((res, rej) => { const r = indexedDB.open(d.name); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
            for (const s of Array.from(db.objectStoreNames)) {
                const rec = await new Promise(res => {
                    try { const r = db.transaction(s).objectStore(s).get(id); r.onsuccess = () => res(r.result); r.onerror = () => res(undefined); }
                    catch { res(undefined); }
                });
                if (rec) out.idb.push({ db: d.name, store: s, isActive: rec.isActive, _isShell: rec._isShell,
                    n: Array.isArray(rec.messages) ? rec.messages.length : null, full: rec._fullMessageCount,
                    projectId: rec.projectId, _version: rec._version });
            }
            db.close();
        }
    } catch (e) { out.idbError = String(e); }
    try {
        const r = await fetch(`/api/v1/projects/${pid}/chats/${id}`);
        const j = r.ok ? await r.json() : null;
        out.server = { status: r.status, isActive: j?.isActive, n: j?.messages?.length, _version: j?._version };
    } catch (e) { out.serverError = String(e); }
    return out;
}, conv, projectId);
await page.goto(`http://localhost:${port}/`, { waitUntil: 'networkidle2', timeout: 90_000 });
await new Promise(r => setTimeout(r, 8_000));
await page.evaluate((pid, cid) => {
    for (const k of Object.keys(localStorage)) if (/LAST_PROJECT_ID/.test(k)) localStorage.setItem(k, pid);
    for (const k of Object.keys(sessionStorage)) if (/TAB_PROJECT_ID/.test(k)) sessionStorage.setItem(k, pid);
    sessionStorage.setItem('ZIYA_CURRENT_CONVERSATION_ID', cid);
}, projectId, conv);
phase = 'reload';
await page.reload({ waitUntil: 'networkidle2', timeout: 90_000 });
for (let waited = 0; waited < Number(wait); waited += 10_000) {
    await new Promise(r => setTimeout(r, 10_000));
    console.log(`STATE +${(waited + 10_000) / 1000}s`, JSON.stringify(await state()));
}
console.log('ABORTED writes', JSON.stringify([...new Set(aborted)].slice(0, 30)), 'total', aborted.length);
await browser.close();
