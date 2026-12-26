#!/usr/bin/env node
// New-conversation diagnostic: open a conversation, click "New chat", and
// record what the chat pane shows afterwards (message nodes left on screen,
// the empty banner, console errors).
//
// Writes nothing to the server: every non-GET request is aborted from just
// before the click.  The browser profile is a throwaway.
//
// Usage: node scripts/mem_probe/newchat.mjs <port> <conversationId> [via]
//   via: header (default) | sidebar
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', '..');
const puppeteer = require(path.join(ROOT, 'tests/mermaid_validator/node_modules/puppeteer-core'));
const [port = '6969', conv = '', via = 'header'] = process.argv.slice(2);
const browser = await puppeteer.launch({
    executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    headless: true, args: ['--no-sandbox'], defaultViewport: { width: 1600, height: 1100 },
});
const page = await browser.newPage();
let phase = 'load';
const t0 = Date.now();
const stamp = () => `[${phase} +${((Date.now() - t0) / 1000).toFixed(1)}s]`;
page.on('console', m => {
    const t = m.text();
    if (m.type() === 'error' || /NEW CHAT|removeChild|insertBefore|NotFoundError|Minified React|boundary/i.test(t)) {
        console.log(stamp(), m.type(), t.slice(0, 400));
    }
});
page.on('pageerror', e => console.log(stamp(), 'PAGEERROR', e.message.slice(0, 600)));
const state = () => page.evaluate(() => {
    const box = document.querySelector('.conversation-messages-container');
    const msgs = box ? Array.from(box.querySelectorAll(':scope > .message')) : [];
    const fiberKey = (n) => Object.keys(n).find(k => k.startsWith('__reactFiber'));
    return {
        sessConv: sessionStorage.getItem('ZIYA_CURRENT_CONVERSATION_ID'),
        boxes: document.querySelectorAll('.conversation-messages-container').length,
        directMsgs: msgs.length,
        anyMsgs: document.querySelectorAll('.message').length,
        streamMsgs: document.querySelectorAll('.message.assistant:not([data-message-index])').length,
        withFiber: msgs.filter(n => !!fiberKey(n)).length,
        indices: msgs.slice(0, 3).map(n => n.getAttribute('data-message-index')),
        emptyBanner: /No messages in this conversation yet/.test(document.body.innerText),
        awaiting: !!document.querySelector('.conversation-awaiting-body'),
        boxChildren: box ? Array.from(box.children).slice(0, 12).map(c => (c.className || c.tagName).toString().slice(0, 50)) : [],
    };
});
await page.goto(`http://localhost:${port}/`, { waitUntil: 'networkidle2', timeout: 90_000 });
await new Promise(r => setTimeout(r, 8_000));
const projectId = process.argv[5];
if (projectId) {
    // Land the throwaway profile on the wanted project, as a tab that was
    // on it would after a reload.
    const keys = await page.evaluate((pid, cid) => {
        const out = [];
        for (const k of Object.keys(localStorage)) {
            if (/LAST_PROJECT_ID/.test(k)) { localStorage.setItem(k, pid); out.push(k); }
        }
        for (const k of Object.keys(sessionStorage)) {
            if (/TAB_PROJECT_ID/.test(k)) { sessionStorage.setItem(k, pid); out.push(k); }
        }
        if (/^[0-9a-f-]{36}$/.test(cid)) sessionStorage.setItem('ZIYA_CURRENT_CONVERSATION_ID', cid);
        return out;
    }, projectId, conv);
    console.log('PROJECT keys set', JSON.stringify(keys));
    await page.reload({ waitUntil: 'networkidle2', timeout: 90_000 });
    await new Promise(r => setTimeout(r, 15_000));
}
if (conv) {
    // <conversationId> may also be the start of a title: the sidebar row
    // whose text begins with it is clicked, as a user would.
    const hit = await page.evaluate((prefix) => {
        const all = Array.from(document.querySelectorAll('body *'))
            .filter(n => n.children.length === 0 && (n.textContent || '').trim().startsWith(prefix));
        if (!all.length) return null;
        all[0].click();
        return (all[0].textContent || '').trim().slice(0, 60);
    }, conv);
    console.log('OPENED', hit);
    if (!hit) {
        await page.evaluate((id) => sessionStorage.setItem('ZIYA_CURRENT_CONVERSATION_ID', id), conv);
        await page.reload({ waitUntil: 'networkidle2', timeout: 90_000 });
    }
}
for (let i = 0; i < 12; i++) {
    await new Promise(r => setTimeout(r, 5000));
    const s = await state();
    if (s.directMsgs > 0 && !s.awaiting) break;
}
console.log('BEFORE', JSON.stringify(await state()));
await page.screenshot({ path: '/tmp/newchat_before.png' });
console.log('PROJECT shown', await page.evaluate(() => ({
    title: document.title,
    rows: Array.from(document.querySelectorAll('[data-conversation-id], .MuiListItem-root, .chat-history-item'))
        .slice(0, 8).map(n => (n.textContent || '').trim().slice(0, 50)),
})));

await page.setRequestInterception(true);
page.on('request', req => {
    if (req.method() === 'GET' || req.method() === 'OPTIONS') return req.continue();
    return req.abort();
});
phase = 'click';
const clicked = await page.evaluate((how) => {
    if (how === 'sidebar') {
        const b = Array.from(document.querySelectorAll('button[aria-label="New chat"]'))[0];
        if (b) { b.click(); return 'sidebar'; }
        return null;
    }
    const host = document.querySelector('[data-testid="new-chat-button"]')
        || document.querySelector('.ziya-new-chat');
    const b = host && (host.tagName === 'BUTTON' ? host : host.querySelector('button'));
    if (b) { b.click(); return 'header'; }
    return null;
}, via);
console.log('CLICKED', clicked);
for (const ms of [0, 50, 200, 500, 1000, 2000, 5000, 10000, 20000]) {
    await new Promise(r => setTimeout(r, ms === 0 ? 0 : ms / 2));
    console.log(`AFTER ~${ms}ms`, JSON.stringify(await state()));
    if (ms === 1000) await page.screenshot({ path: '/tmp/newchat_after.png' });
}
await browser.close();
