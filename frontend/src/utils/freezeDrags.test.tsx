/** @jest-environment jsdom */
import React from 'react';
import { render, fireEvent } from '@testing-library/react';
import fs from 'fs';
import path from 'path';
import ts from 'typescript';
import PanelResizer from '../components/PanelResizer';
import { listenMouseDrag } from './mouseDrag';

jest.mock('../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));

// Execute the actual closed-over handlers/effects, not replicas. These large
// components depend on unrelated stores; inject only their lexical inputs.
// Mounted PanelResizer and SortableTable tests also cover React's event seam.
function source(file: string) { return fs.readFileSync(path.join(__dirname, '..', file), 'utf8'); }
function nodeText(file: string, name: string, effect = false): string {
  const text = source(file);
  const tree = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const hits: ts.Node[] = [];
  const visit = (n: ts.Node) => {
    if (!effect && ((ts.isVariableDeclaration(n) && n.name.getText(tree) === name) ||
        (ts.isFunctionDeclaration(n) && n.name?.text === name))) hits.push(n);
    if (effect && ts.isCallExpression(n) && n.expression.getText(tree) === 'useEffect' &&
        n.arguments[0]?.getText(tree).includes(name)) hits.push(n.arguments[0]);
    ts.forEachChild(n, visit);
  };
  visit(tree);
  expect(hits).toHaveLength(1);
  const n = hits[0];
  return effect ? n.getText(tree) : ts.isVariableDeclaration(n) ? n.initializer!.getText(tree) : n.getText(tree);
}
function load(file: string, name: string, env: Record<string, any>, effect = false): any {
  const code = ts.transpileModule(`const result = ${nodeText(file, name, effect)};`, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
  }).outputText;
  const vars = { listenMouseDrag, useCallback: (f: any) => f, ...env };
  return new Function(...Object.keys(vars), code + ';return result;')(...Object.values(vars));
}
const ref = (current: any = null) => ({ current });
const move = (buttons = 1) => fireEvent.mouseMove(document, { buttons, clientX: 320, clientY: 20 });
const up = () => fireEvent.mouseUp(document, { button: 0, clientX: 320, clientY: 20 });
beforeEach(() => { jest.spyOn(console, 'log').mockImplementation(() => {}); });
afterEach(() => { document.body.innerHTML = ''; document.body.style.cssText = ''; jest.restoreAllMocks(); });

it.each(['blur', 'buttons', 'press', 'escape'])('PanelResizer cancels on %s, restores styles and ignores later movement', cause => {
  let now = 100;
  jest.spyOn(performance, 'now').mockImplementation(() => (now += 20));
  jest.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => { cb(100); return 1; });
  document.body.style.userSelect = 'text';
  const resize = jest.fn();
  const { container, unmount } = render(<PanelResizer onResize={resize} isPanelCollapsed={false} />);
  fireEvent.mouseDown(container.querySelector('.panel-resizer')!, { button: 0 });
  move(); expect(resize).toHaveBeenCalled(); resize.mockClear();
  if (cause === 'blur') fireEvent.blur(window);
  if (cause === 'buttons') move(0);
  if (cause === 'press') fireEvent.mouseDown(document);
  if (cause === 'escape') fireEvent.keyDown(document, { key: 'Escape' });
  expect(document.body.style.userSelect).toBe('text');
  expect(container.querySelector('.dragging')).toBeNull();
  move(); up(); expect(resize).not.toHaveBeenCalled();
  expect(document.body.style.userSelect).toBe('text');
  expect(container.querySelector('.dragging')).toBeNull(); unmount();
});
it('PanelResizer cancels queued frames on unmount and collapse', () => {
  const cancel = jest.spyOn(window, 'cancelAnimationFrame');
  jest.spyOn(window, 'requestAnimationFrame').mockReturnValue(42);
  const resize = jest.fn();
  const { container, rerender, unmount } = render(<PanelResizer onResize={resize} isPanelCollapsed={false} />);
  fireEvent.mouseDown(container.querySelector('.panel-resizer')!); move();
  rerender(<PanelResizer onResize={resize} isPanelCollapsed />);
  expect(cancel).toHaveBeenCalledWith(42); expect(document.body.style.userSelect).toBe('');
  rerender(<PanelResizer onResize={resize} isPanelCollapsed={false} />);
  fireEvent.mouseDown(container.querySelector('.panel-resizer')!); move(); unmount();
  expect(document.body.style.cursor).toBe('');
});

const MUI = 'components/MUIChatHistory.tsx';
function history(nodeType: 'folder' | 'conversation' = 'conversation') {
  const root = document.createElement('div'); document.body.append(root);
  const row = document.createElement('div'); row.dataset.nodeId = 'folder'; root.append(row);
  const zone = document.createElement('div'); zone.dataset.rootDropZone = ''; root.append(zone);
  const ghost = document.createElement('div'); ghost.id = 'mui-drag-ghost'; root.append(ghost);
  document.body.style.userSelect = 'none';
  const env: any = {
    dragSettlingRef: ref(false), dragSelectRef: ref('text'), dropContextRef: ref(null),
    pendingPressRef: ref(null), setCustomDragState: jest.fn(),
    customDragState: { isDragging: true, draggedNodeId: nodeType === 'folder' ? 'folder-a' : 'conv-a', draggedNodeType: nodeType, ghostElement: ghost },
    handleMoveConversation: jest.fn().mockResolvedValue(undefined), handleMoveFolder: jest.fn(),
    message: { error: jest.fn() }, chatHistoryRef: ref(root), treeContainerRef: ref(root),
    conversationsRef: ref([]), folders: [], conversations: [], pinnedFolders: new Set(), toLayoutPx: (x: number) => x,
  };
  env.clearDragVisuals = source(MUI).includes('const clearDragVisuals =') ? load(MUI, 'clearDragVisuals', env) : () => {};
  env.cancelCustomDrag = source(MUI).includes('const cancelCustomDrag =') ? load(MUI, 'cancelCustomDrag', env) : () => {};
  env.endCustomDrag = load(MUI, 'endCustomDrag', env);
  const cleanup = load(MUI, 'const lastMousePos', env, true)();
  Object.defineProperty(document, 'elementFromPoint', { configurable: true, value: jest.fn(() => zone) });
  return { env, root, row, zone, ghost, cleanup };
}
it.each(['blur', 'buttons', 'press', 'escape'])('conversation %s cancellation never moves to root on next click', cause => {
  const { env, ghost, cleanup } = history();
  if (cause === 'blur') fireEvent.blur(window);
  if (cause === 'buttons') move(0);
  if (cause === 'press') fireEvent.mouseDown(document);
  if (cause === 'escape') fireEvent.keyDown(document, { key: 'Escape' });
  up(); up();
  expect(env.handleMoveConversation).not.toHaveBeenCalled();
  expect(ghost.isConnected).toBe(false); expect(document.body.style.userSelect).toBe('text'); cleanup();
});
it.each(['root', 'folder', 'outside'])('conversation real %s drop is explicit and commits at most once', async target => {
  const { env, row, zone, ghost, cleanup } = history();
  (document.elementFromPoint as jest.Mock).mockReturnValue(target === 'root' ? zone : target === 'folder' ? row : document.body);
  up(); up(); await Promise.resolve();
  if (target === 'outside') expect(env.handleMoveConversation).not.toHaveBeenCalled();
  else { expect(env.handleMoveConversation).toHaveBeenCalledTimes(1); expect(env.handleMoveConversation).toHaveBeenCalledWith('conv-a', target === 'root' ? null : 'folder'); }
  expect(ghost.isConnected).toBe(false); cleanup();
});
it('conversation failed drop has already removed ghost and restored selection', async () => {
  const { env, ghost, cleanup } = history();
  jest.spyOn(console, 'error').mockImplementation(() => {});
  env.handleMoveConversation.mockRejectedValue(new Error('offline'));
  up(); for (let i = 0; i < 10; i++) await Promise.resolve();
  expect(env.message.error).toHaveBeenCalled(); expect(ghost.isConnected).toBe(false); cleanup();
});

it.each([
  ['components/TaskCard/TaskCardsLibrary.tsx', 'if (!resizing)', 'sidebar'],
  ['components/TaskCard/TaskCardsLibrary.tsx', 'if (!dialogResizing)', 'dialog'],
  ['components/TaskCard/TaskCardsLibrary.tsx', 'if (!paneDragging)', 'pane'],
  ['components/TaskCard/RunThreadPane.tsx', 'if (!dragging)', 'thread'],
])('%s %s stops on lost release without release-only commits', (file, marker, kind) => {
  const env: any = {
    resizing: true, dialogResizing: true, paneDragging: true, dragging: true,
    dragRef: ref({ startX: 0, startWidth: 300, startW: 300, raw: 300, moved: true }),
    dialogDragRef: ref({ startX: 0, startY: 0, startWidth: 600, startHeight: 400 }),
    paneDragRef: ref({ startX: 0, startWidth: 400, available: 800, raw: 400 }),
    setSidebarWidth: jest.fn(), setDialogSize: jest.fn(), setDragRunWidth: jest.fn(), setCardWidth: jest.fn(),
    setResizing: jest.fn(), setDialogResizing: jest.fn(), setDragging: jest.fn(), setLayout: jest.fn(),
    setCardAway: jest.fn(), commitWidth: jest.fn(), readWidth: () => 300, storageKey: 'test',
    toLayoutPx: (x: number) => x, clampSidebarWidth: (x: number) => x, clampDialogWidth: (x: number) => x,
    clampDialogHeight: (x: number) => x, clampCardWidth: (x: number) => x, containerWidth: () => 800, CARD_SNAP_WIDTH: 50,
  };
  const cleanup = load(file, marker, env, true)();
  move(); expect(document.body.style.userSelect).toBe('none');
  move(0); up();
  expect(env.setLayout).not.toHaveBeenCalled(); expect(env.commitWidth).not.toHaveBeenCalled(); expect(env.setCardAway).not.toHaveBeenCalled();
  const setter = kind === 'sidebar' ? env.setResizing : kind === 'dialog' ? env.setDialogResizing : kind === 'pane' ? env.setDragRunWidth : env.setDragging;
  expect(setter).toHaveBeenCalledWith(kind === 'pane' ? null : false);
  cleanup(); expect(document.body.style.userSelect).toBe('');
});

it('drawio pan releases on blur and detached container, without permanent window listeners', async () => {
  const el = document.createElement('div'); document.body.append(el);
  el.style.userSelect = 'text';
  load('plugins/d3/drawioPlugin.ts', 'enableDragPan', {})(el, () => true);
  fireEvent.mouseDown(el, { button: 0, clientX: 20 }); move();
  expect(el.scrollLeft).not.toBe(0);
  fireEvent.blur(window); const at = el.scrollLeft; move();
  expect(el.scrollLeft).toBe(at); expect(el.style.userSelect).toBe('text');
  fireEvent.mouseDown(el); el.remove(); await Promise.resolve();
  expect(el.style.userSelect).toBe('text'); move(); expect(el.scrollLeft).toBe(at);
});
it('GraphPanel stops resizing on blur and owner teardown', () => {
  const env = { width: 500, dragging: ref(false), detachRef: ref(), setWidth: jest.fn(), toLayoutPx: (x: number) => x };
  const start = load('components/ConversationGraph/GraphPanel.tsx', 'onResizeStart', env);
  start({ button: 0, clientX: 400, preventDefault() {} }); move(); expect(env.setWidth).toHaveBeenCalled();
  env.setWidth.mockClear(); fireEvent.blur(window); move(); expect(env.setWidth).not.toHaveBeenCalled();
  start({ button: 0, clientX: 400, preventDefault() {} }); env.detachRef.current(); move(); expect(env.setWidth).not.toHaveBeenCalled();
});
it('MemoryBrowser unpins the node on blur and unmount', () => {
  const node = { x: 0, y: 0, pinned: false };
  const env = { nodeMap: new Map([['a', node]]), dragRef: ref(), detachDragRef: ref(), svgRef: ref(document.createElement('div')), toLayoutPx: (x: number) => x };
  const start = load('components/MemoryBrowser.tsx', 'handleMouseDown', env);
  start('a', { button: 0, clientX: 0, clientY: 0, preventDefault() {} }); move(); expect(node.x).toBe(320);
  fireEvent.blur(window); expect(node.pinned).toBe(false); expect(env.dragRef.current).toBeNull();
  start('a', { button: 0, clientX: 0, clientY: 0, preventDefault() {} }); env.detachDragRef.current();
  expect(node.pinned).toBe(false);
});

it('shared listener cancels hidden pages and detaches before callbacks', () => {
  const moved = jest.fn(), released = jest.fn(), cancelled = jest.fn(() => up());
  const detach = listenMouseDrag(moved, released, cancelled);
  move(); expect(moved).toHaveBeenCalledTimes(1);
  const spy = jest.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  fireEvent(document, new Event('visibilitychange'));
  expect(cancelled).toHaveBeenCalledTimes(1); expect(released).not.toHaveBeenCalled();
  move(); expect(moved).toHaveBeenCalledTimes(1); detach(); spy.mockRestore();
});
it('shared listener normal release is one-shot; teardown does not synthesize release', () => {
  const released = jest.fn(), cancelled = jest.fn();
  const detach = listenMouseDrag(() => {}, released, cancelled);
  up(); up(); expect(released).toHaveBeenCalledTimes(1); expect(cancelled).not.toHaveBeenCalled(); detach();
  const stop = listenMouseDrag(() => {}, released, cancelled); stop(); up();
  expect(released).toHaveBeenCalledTimes(1);
});
it('conversation owner unmount restores visuals and detaches pending press', () => {
  const { env, ghost, cleanup } = history();
  env.pendingPressRef.current = jest.fn();
  const unmount = load(MUI, 'pendingPressRef.current?.()', env, true)();
  cleanup(); unmount();
  up(); expect(env.handleMoveConversation).not.toHaveBeenCalled();
  expect(ghost.isConnected).toBe(false); expect(document.body.style.userSelect).toBe('text');
  expect(env.pendingPressRef.current).toHaveBeenCalled();
});
it('conversation press detector cancels before the threshold on blur or buttons=0', () => {
  const root = document.createElement('div'); document.body.append(root);
  const env = { chatHistoryRef: ref(root), pendingPressRef: ref(), startCustomDrag: jest.fn(),
    classifyRowGesture: () => 'drag', nodeId: 'conv-a', isFolder: false, labelText: 'A' };
  const press = load(MUI, 'handleCustomMouseDown', env);
  press({ target: root, button: 0, clientX: 0, clientY: 0 }); fireEvent.blur(window); move();
  expect(env.startCustomDrag).not.toHaveBeenCalled();
  press({ target: root, button: 0, clientX: 0, clientY: 0 }); move(0); move();
  expect(env.startCustomDrag).not.toHaveBeenCalled();
  press({ target: root, button: 0, clientX: 0, clientY: 0 }); move();
  expect(env.startCustomDrag).toHaveBeenCalledWith('conv-a', 'conversation', 'A');
});

it('every owner mounts its lifecycle and disposes it on teardown', () => {
  expect(source(MUI)).toContain('onMouseDown={handleCustomMouseDown}');
  expect(source(MUI)).toContain('listenMouseDrag(detect, cleanup, cleanup)');
  expect(source('components/ConversationGraph/GraphPanel.tsx')).toContain('onMouseDown={onResizeStart}');
  expect(source('components/ConversationGraph/GraphPanel.tsx')).toContain('detachRef.current?.()');
  expect(source('components/MemoryBrowser.tsx')).toContain('onMouseDown={(e) => handleMouseDown(');
  expect(source('components/MemoryBrowser.tsx')).toContain('detachDragRef.current?.()');
  expect(source('plugins/d3/drawioPlugin.ts')).toContain('enableDragPan(graphContainer, () => !graph.isEnabled())');
});

it('folder cancellation and explicit root drop use different paths', () => {
  const cancelled = history('folder');
  fireEvent.blur(window); up();
  expect(cancelled.env.handleMoveFolder).not.toHaveBeenCalled(); cancelled.cleanup();
  const dropped = history('folder'); up(); up();
  expect(dropped.env.handleMoveFolder).toHaveBeenCalledTimes(1);
  expect(dropped.env.handleMoveFolder).toHaveBeenCalledWith('folder-a', null, undefined); dropped.cleanup();
});
it('drawio intentional release preserves pan and restores selection', () => {
  const el = document.createElement('div'); document.body.append(el);
  load('plugins/d3/drawioPlugin.ts', 'enableDragPan', {})(el, () => true);
  fireEvent.mouseDown(el, { button: 0, clientX: 20 }); move();
  const at = el.scrollLeft; expect(at).not.toBe(0); up(); move();
  expect(el.scrollLeft).toBe(at); expect(el.style.userSelect).toBe('');
});
