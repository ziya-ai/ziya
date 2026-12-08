// Import environment utilities
import './utils/logUtils';

// Latch the server instance id off every response before any module fetches.
// Side-effect import so it evaluates ahead of the provider imports below
// (imports are hoisted; a call statement here would run after all of them).
import './utils/installFetchLatchSideEffect';

// Initialize FormatterRegistry globally
import './utils/formatterRegistry';

import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter, Routes, Route } from 'react-router-dom';
import './index.css';
import './styles/mermaid-theme.css';
import './styles/mui-overrides.css';
import './styles/theme-tokens.css';
import { App } from "./components/App";
import { RootErrorBoundary } from "./components/RootErrorBoundary";
import { Debug } from "./components/Debug";
import { SystemInfo } from "./components/SystemInfo";
import { ThemeProvider } from "./context/ThemeContext";
import { ConfigProvider } from './context/ConfigContext';
import { ServerStatusProvider } from './context/ServerStatusContext';
import { AppProviders } from './components/AppProviders';

import { lazyWithRetry } from './utils/lazyWithRetry';
import { initUiZoom } from './utils/uiScale';
import { initBottomInset } from './utils/viewportInset';
import { startFlightRecorder } from './utils/flightRecorder';
// Lazy-load the render harness — only needed for headless diagram export
const DiagramRenderPage = lazyWithRetry(() => import('./components/DiagramRenderPage'));
// Stage-1 feasibility spike route — proves the real MarkdownRenderer mounts
// headlessly under the existing provider stack (see PrintFeasibilitySpike.tsx).
const PrintFeasibilitySpike = lazyWithRetry(() => import('./components/PrintFeasibilitySpike'));
// Production whole-conversation render route (Stage 2). SHARED infrastructure:
// driven by app/services/pdf_exporter.py for BOTH PDF capture (Card I) and
// self-contained HTML extraction (Card II). Renders the real MarkdownRenderer
// pipeline for an entire conversation; see PrintRenderPage.tsx.
const PrintRenderPage = lazyWithRetry(() => import('./components/PrintRenderPage'));

// hide unhandled promise rejections from making console spam
window.addEventListener('unhandledrejection', (event) => {
    // Suppress extension context errors
    if (event.reason?.message?.includes('Extension context invalidated')) {
        event.preventDefault(); // Prevent the error from appearing in console
        return;
    }
    // Suppress network errors from server shutdown — not a client bug
    if (
        event.reason instanceof TypeError &&
        event.reason.message === 'Failed to fetch'
    ) {
        event.preventDefault();
        return;
    }
    // Suppress diagram-library parse errors — these are expected validation
    // failures on invalid user-supplied diagram syntax.  The diagram renderer
    // surfaces them inline; logging pollutes the crash log and buries real bugs.
    {
        const reason = event.reason;
        const msg = typeof reason === 'string' ? reason : (reason?.message || '');
        const stack = reason?.stack || '';
        const name = reason?.name || '';
        if (
            name === 'UnknownDiagramError' ||
            /^Parse error on line \d+/.test(msg) ||
            /^Lexical error on line \d+/.test(msg) ||
            /^Parsing failed:.*(Lexer|Parse) error/i.test(msg) ||
            /mermaid(-parser)?\.core\.mjs/.test(stack) ||
            /mermaidEnhancer\.ts|mermaidPlugin\.ts/.test(stack) ||
            /(gitgraph|requirementDiagram|blockDiagram|architecture|diagram-[A-Z0-9]+)[-A-Z0-9]*\.mjs/.test(stack)
        ) {
            event.preventDefault();
            return;
        }
    }
    // Persist to crash log for post-mortem diagnosis
    try {
        const reason = event.reason;
        const entry = {
            timestamp: new Date().toISOString(),
            message: `[UnhandledRejection] ${reason?.message || String(reason)}`,
            stack: reason?.stack || '(no stack)',
            componentStack: '',
        };
        const raw = localStorage.getItem('ZIYA_CRASH_LOG');
        const log = raw ? JSON.parse(raw) : [];
        log.push(entry);
        while (log.length > 20) log.shift();
        localStorage.setItem('ZIYA_CRASH_LOG', JSON.stringify(log));
        console.error('💥 Unhandled rejection persisted to crash log:', reason);
    } catch { /* non-fatal */ }
});

// ── WHITE SCREEN DETECTOR ──────────────────────────────────────
// Polls the DOM to detect when React's root element loses all children
// (white screen crash).  When detected, snapshots console errors and
// DOM state to localStorage before the evidence disappears on reload.
let _wsDetectorActive = false;
function startWhiteScreenDetector() {
    if (_wsDetectorActive) return;
    _wsDetectorActive = true;
    const root = document.getElementById('root');
    if (!root) return;
    let consecutiveEmpty = 0;
    let lastChildCount = 0;
    const check = () => {
        const childCount = root.childElementCount;
        // Only trigger if root HAD children (app mounted) then lost them
        if (childCount === 0 && lastChildCount > 0) {
            consecutiveEmpty++;
            if (consecutiveEmpty >= 2) {
                try {
                    const entry = {
                        timestamp: new Date().toISOString(),
                        message: '[WHITE_SCREEN] React root lost all children',
                        stack: new Error('White screen detected').stack || '',
                        componentStack: `lastChildCount=${lastChildCount}`,
                        recentErrors: (window as any).__recentErrors?.slice(-10) || [],
                    };
                    const raw = localStorage.getItem('ZIYA_CRASH_LOG');
                    const log = raw ? JSON.parse(raw) : [];
                    log.push(entry);
                    while (log.length > 20) log.shift();
                    localStorage.setItem('ZIYA_CRASH_LOG', JSON.stringify(log));
                    console.error('💥 WHITE SCREEN DETECTED — crash data saved to ZIYA_CRASH_LOG');
                } catch { }
                consecutiveEmpty = 0;
            }
        } else {
            consecutiveEmpty = 0;
        }
        lastChildCount = childCount;
    };
    setInterval(check, 500);
}
setTimeout(startWhiteScreenDetector, 3000);

// ── RECENT ERROR BUFFER ────────────────────────────────────────
// Rolling buffer of console.error calls so the white screen detector
// can capture what happened right before death.
(function() {
    const origError = console.error;
    const buffer: string[] = [];
    (window as any).__recentErrors = buffer;
    console.error = function(...args: any[]) {
        try {
            buffer.push(args.map(a => {
                if (a instanceof Error) return `${a.message}\n${a.stack}`;
                if (typeof a === 'string') return a;
                try { return JSON.stringify(a)?.slice(0, 500); } catch { return String(a); }
            }).join(' '));
            while (buffer.length > 20) buffer.shift();
        } catch { }
        return origError.apply(console, args);
    };
})();

window.addEventListener('error', (event) => {
    try {
        // ResizeObserver warnings are benign browser noise — don't persist
        if (event.message?.includes('ResizeObserver loop')) {
            event.preventDefault();
            return;
        }
        const entry = {
            timestamp: new Date().toISOString(),
            message: `[GlobalError] ${event.message}`,
            stack: event.error?.stack || `at ${event.filename}:${event.lineno}:${event.colno}`,
            componentStack: '',
        };
        const raw = localStorage.getItem('ZIYA_CRASH_LOG');
        const log = raw ? JSON.parse(raw) : [];
        log.push(entry);
        while (log.length > 20) log.shift();
        localStorage.setItem('ZIYA_CRASH_LOG', JSON.stringify(log));
    } catch { /* non-fatal */ }
});

// Load enterprise plugin formatters if available (provided by an optional enterprise build)
try {
    require('./formatters/enterprise-formatters');
} catch (e) {
    // No enterprise plugin present - this is fine
}

// Narrow viewports (< 1300 CSS px, typically OS display scaling) get a
// browser-like CSS zoom step so the layout fits without Cmd-minus.  Decided
// once, before first render; headless export routes are exempt.  See uiScale.ts.
initUiZoom();

// On Windows a maximized window can extend under a taskbar that does not
// auto-hide, which covers the bottom of the app.  Detected from window
// geometry and re-read on resize.  See viewportInset.ts.
initBottomInset();

// Renderer deaths (heap exhaustion, discard, kill) run no JavaScript, so the
// handlers above never see them.  The recorder reports the previous session's
// death on this load and keeps a trail for the next one.  See flightRecorder.ts.
startFlightRecorder();

const root = ReactDOM.createRoot(
    document.getElementById('root') as HTMLElement
);
root.render(
    // StrictMode temporarily disabled to eliminate duplicate API calls in development
    // <React.StrictMode>
    <ConfigProvider>
        <ThemeProvider>
            <ServerStatusProvider>
                <RootErrorBoundary>
                    <AppProviders>
                                    <BrowserRouter>
                                        <Routes>
                                            <Route path="/" element={<App />} />
                                            <Route
                                                path="/render"
                                                element={
                                                    <React.Suspense fallback={<div>Loading…</div>}>
                                                        <DiagramRenderPage />
                                                    </React.Suspense>
                                                }
                                            />
                                            <Route
                                                path="/print-spike"
                                                element={
                                                    <React.Suspense fallback={<div>Loading…</div>}>
                                                        <PrintFeasibilitySpike />
                                                    </React.Suspense>
                                                }
                                            />
                                            <Route
                                                path="/print"
                                                element={
                                                    <React.Suspense fallback={<div>Loading…</div>}>
                                                        <PrintRenderPage />
                                                    </React.Suspense>
                                                }
                                            />
                                            <Route
                                                path="/info"
                                                element={<SystemInfo />}
                                            />
                                            <Route
                                                path="/debug"
                                                element={<Debug />}
                                            />
                                        </Routes>
                                    </BrowserRouter>
                    </AppProviders>
                </RootErrorBoundary>
            </ServerStatusProvider>
        </ThemeProvider>
    </ConfigProvider>
    // </React.StrictMode>
);
