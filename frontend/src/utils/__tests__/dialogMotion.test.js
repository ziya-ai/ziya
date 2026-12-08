/** @jest-environment node */
const fs = require('fs');
const os = require('os');
const path = require('path');
const webpack = require('webpack');
const { JSDOM } = require('jsdom');

// Bundle through the application's actual webpack hook, not a mock of Modal,
// rc-dialog or rc-motion. This also covers Modal.confirm's separate React root.
const frontend = path.resolve(__dirname, '../../..');
const craco = require(path.join(frontend, 'craco.config.js'));
jest.setTimeout(15000);
let dir, dom, win;
beforeAll(async () => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dialog-motion-'));
    fs.writeFileSync(path.join(dir, 'entry.js'), `
        const React = require('react');
        const { createRoot } = require('react-dom/client');
        const { flushSync } = require('react-dom');
        const Modal = require('antd/es/modal').default;
        const root = createRoot(document.getElementById('root'));
        window.closeCount = 0;
        window.changes = [];
        window.renderModal = (open, extra = {}) => flushSync(() => root.render(
            React.createElement(Modal, {open, title:'Test',
                afterClose: () => window.closeCount++,
                afterOpenChange: v => window.changes.push(v), ...extra},
                React.createElement('input', {id:'persistent', defaultValue:'kept'}))));
        window.confirmModal = () => Modal.confirm({title:'Confirm', afterClose:()=>window.closeCount++});
        window.unmountModal = () => flushSync(() => root.unmount());
    `);
    const config = craco.webpack.configure({
        mode: 'development', target: 'web', entry: path.join(dir, 'entry.js'),
        output: { path: dir, filename: 'bundle.js' }, devtool: false,
        resolve: { extensions: ['.tsx', '.ts', '.js'], modules: [path.join(frontend, 'node_modules')] },
        resolveLoader: { modules: [path.join(frontend, 'node_modules')] },
        module: { rules: [{ test: /\.tsx?$/, use: { loader: 'babel-loader', options: {
            babelrc:false, configFile:false, presets: [require.resolve('babel-preset-react-app')]
        } } }] },
    });
    await new Promise((resolve, reject) => {
        const compiler = webpack(config);
        compiler.run((err, stats) => compiler.close(() => {
            if (err || stats.hasErrors()) reject(err || new Error(stats.toString({all:false,errors:true})));
            else resolve();
        }));
    });
}, 120000);
beforeEach(() => {
    dom = new JSDOM('<!doctype html><button id="trigger">Outside</button><div id="root"></div>', {
        url:'http://localhost', runScripts:'dangerously', pretendToBeVisual:true,
    });
    win = dom.window;
    win.AnimationEvent = win.Event;
    win.TransitionEvent = win.Event;
    win.matchMedia = () => ({matches:false,addListener(){},removeListener(){}});
    // rAF is deliberately held; timers and React continue normally.
    let id = 0;
    const frames = new Map();
    win.requestAnimationFrame = cb => { frames.set(++id, cb); return id; };
    win.cancelAnimationFrame = key => frames.delete(key);
    win.frame = () => { const batch = [...frames.values()]; frames.clear(); batch.forEach(cb => cb(0)); };
    win.eval(fs.readFileSync(path.join(dir, 'bundle.js'), 'utf8'));
});
afterEach(() => { dom.window.close(); });
afterAll(() => { fs.rmSync(dir, {recursive:true,force:true}); });
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const wrap = () => win.document.querySelector('.ant-modal-wrap');
const isBlocking = () => !!wrap() && wrap().style.display !== 'none';
async function advanceMotion() {
    for (let i=0; i<10; i++) { win.frame(); await wait(0); }
}
async function finishMotion() {
    // React's scheduler uses real tasks in this isolated window. Wait for
    // active motion instead of assuming a fixed number of frame pumps.
    for (let i=0; i<60; i++) {
        win.frame();
        await wait(5);
        const active = win.document.querySelectorAll('[class*="-active"]');
        active.forEach(el => el.dispatchEvent(new win.Event('animationend', {bubbles:true})));
    }
    await wait(30);
}
async function open(extra) {
    win.document.getElementById('trigger').focus();
    win.renderModal(true, extra);
    await finishMotion();
    expect(isBlocking()).toBe(true);
    expect(win.changes).toContain(true);
    expect(win.document.querySelector('style[rc-util-key^="rc-util-locker-"]')).not.toBeNull();
}
test('lost frame callbacks: closes through lifecycle, preserves content and restores focus', async () => {
    await open();
    const input = win.document.getElementById('persistent');
    input.value = 'edited';
    win.renderModal(false);
    await wait(100);
    expect(isBlocking()).toBe(true); // normal leave is not cut short
    await wait(1100);              // no frames or animationend at all
    expect(isBlocking()).toBe(false);
    expect(win.closeCount).toBe(1);
    expect(win.document.activeElement.id).toBe('trigger');
    expect(win.document.querySelector('style[rc-util-key^="rc-util-locker-"]')).toBeNull();
    const mask = win.document.querySelector('.ant-modal-mask');
    expect(!mask || mask.classList.contains('ant-modal-mask-hidden')).toBe(true);
    win.renderModal(true);
    await finishMotion();
    expect(isBlocking()).toBe(true);
    expect(win.document.getElementById('persistent')).toBe(input);
    expect(input.value).toBe('edited');
});
test('lost animationend after active leave has the same deadline', async () => {
    await open();
    win.renderModal(false);
    await advanceMotion();
    expect(win.document.querySelector('.ant-modal').className).toContain('leave-active');
    await wait(1100);
    expect(isBlocking()).toBe(false);
    expect(win.closeCount).toBe(1);
});
test('normal end runs once, preserves animation and cancels deadline', async () => {
    await open();
    win.renderModal(false);
    await advanceMotion();
    expect(win.document.querySelector('.ant-modal').className).toContain('leave-active');
    await finishMotion();
    expect(isBlocking()).toBe(false);
    expect(win.closeCount).toBe(1);
    await wait(1100);
    expect(win.closeCount).toBe(1);
});
test('reopen cancels old close deadline; open modal keeps blocking', async () => {
    await open();
    win.renderModal(false);
    await wait(200);
    win.renderModal(true);
    await finishMotion();
    await wait(1100);
    expect(isBlocking()).toBe(true);
    expect(win.closeCount).toBe(0);
});
test('forceRender stays mounted when hidden and repeated closes remain bounded', async () => {
    win.renderModal(false, {forceRender:true});
    await wait(1100);
    expect(isBlocking()).toBe(false);
    expect(win.closeCount).toBe(0);
    for (let i=0; i<2; i++) {
        await open({forceRender:true});
        win.renderModal(false, {forceRender:true});
        await wait(1100);
        expect(isBlocking()).toBe(false);
        expect(win.document.getElementById('persistent')).not.toBeNull();
        expect(win.closeCount).toBe(i+1);
    }
});
test('unmount cancels a pending close deadline', async () => {
    await open();
    win.renderModal(false);
    win.unmountModal();
    await wait(1100);
    expect(wrap()).toBeNull();
    expect(win.closeCount).toBe(0);
    expect(win.document.querySelector('style[rc-util-key^="rc-util-locker-"]')).toBeNull();
});
test('destroyOnHidden and static confirm both clean up without frames', async () => {
    await open({destroyOnHidden:true});
    win.renderModal(false, {destroyOnHidden:true});
    await wait(1100);
    expect(wrap()).toBeNull();
    const handle = win.confirmModal();
    await wait(40);
    await finishMotion();
    expect(isBlocking()).toBe(true);
    handle.destroy();
    await wait(1150);
    expect(wrap()).toBeNull();
    expect(win.closeCount).toBe(2);
});
