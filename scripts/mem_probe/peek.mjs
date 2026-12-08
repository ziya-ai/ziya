#!/usr/bin/env node
// Screenshot + text dump of what the headless probe tab sees.  Debug helper for probe.mjs.
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', '..');
const puppeteer = require(path.join(ROOT, 'tests/mermaid_validator/node_modules/puppeteer-core'));
const [port = '1989', conv = '', wait = '15000'] = process.argv.slice(2);
const browser = await puppeteer.launch({
    executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    headless: true, args: ['--no-sandbox'], defaultViewport: { width: 1600, height: 1100 },
});
const page = await browser.newPage();
page.on('console', m => { const t = m.text(); if (/error|fail|warn|SYNC|sync|project|Project/i.test(t)) console.log('CONSOLE', m.type(), t.slice(0, 220)); });
page.on('pageerror', e => console.log('PAGEERROR', e.message.slice(0, 300)));
await page.goto(`http://localhost:${port}/`, { waitUntil: 'networkidle2', timeout: 90_000 });
if (conv) {
    await page.evaluate((id) => sessionStorage.setItem('ZIYA_CURRENT_CONVERSATION_ID', id), conv);
    await page.reload({ waitUntil: 'networkidle2', timeout: 90_000 });
}
await new Promise(r => setTimeout(r, Number(wait)));
// Open the Chats panel and dump how conversation rows are marked up.
const chatsTab = await page.evaluateHandle(() => [...document.querySelectorAll('button, [role="tab"], div, span')].find(e => e.children.length === 0 && e.textContent.trim() === 'Chats'));
if (chatsTab && chatsTab.asElement()) { await chatsTab.asElement().click(); await new Promise(r => setTimeout(r, 4000)); }
const rows = await page.evaluate(() => {
    const cands = [...document.querySelectorAll('[class*="conversation"], [class*="chat-item"], [class*="tree-item"], li[role="treeitem"], [role="treeitem"]')];
    return cands.slice(0, 6).map(e => ({ tag: e.tagName, cls: e.className?.toString().slice(0, 120), attrs: [...e.attributes].map(a => a.name).join(','), text: e.textContent.slice(0, 60) }));
});
console.log('ROWS', JSON.stringify(rows, null, 1));
const out = path.join(ROOT, '.ziya/mem-probe/peek.png');
await page.screenshot({ path: out });
const info = await page.evaluate(() => ({
    nodes: document.getElementsByTagName('*').length,
    title: document.title,
    rootText: (document.getElementById('root')?.innerText || '').slice(0, 1500),
    lastProject: localStorage.getItem('ZIYA_LAST_PROJECT_ID'),
    sessConv: sessionStorage.getItem('ZIYA_CURRENT_CONVERSATION_ID'),
    msgNodes: document.querySelectorAll('.message-content').length,
}));
console.log(JSON.stringify(info, null, 2));
console.log('screenshot →', out);
await browser.close();
