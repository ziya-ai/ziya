import React, { useState, useEffect, useRef, useMemo, CSSProperties, useCallback } from 'react';
import { useTheme } from '../context/ThemeContext';
import { getAppearance, subscribeAppearance } from '../utils/appearance';
import { Spin, Modal, message } from 'antd';
import { D3RenderPlugin } from '../types/d3';
import { findPluginForSpec, loadPlugin, getAvailablePlugins } from '../plugins/d3/registry';
import { isDiagramDefinitionComplete, stripToolCallArtifacts } from '../utils/diagramUtils';
import { ContainerSizingManager } from '../utils/containerSizing';
import { isSafari } from '../utils/browserUtils';
import { parseD3Spec } from '../utils/d3SpecParser';
import { unwrapDiagramEnvelope } from '../utils/d3EnvelopeUnwrap';
import { pluginDimensionProps, resolveContainerDimensions, resolveFixedContainerWidth, resolveRenderContainerBox } from '../utils/pluginDimensions';
import { attachDiagramDrag } from '../utils/diagramDrag';
import { SLOW_RENDER, watchSlowRender } from '../utils/slowRender';

type RenderType = 'auto' | 'vega-lite' | 'd3';

// Global cache to survive component remounting
const globalRenderCache = new Map<string, {
    rendered: boolean;
    timestamp: number;
}>();

// Rendered DOM handed across a STRUCTURAL remount.  At stream end the live
// message moves from StreamedContent's React subtree to Conversation's, so
// every D3Renderer under it unmounts and a fresh instance mounts for the same
// spec.  globalRenderCache lets the new instance skip decisions, but the DOM
// was destroyed, so it redid the render -- for WebGL-backed Plotly figures
// that meant a new GL context per chart and the page-wide eviction cascade.
// Instead, an unmounting instance with a finished render parks its node (and
// the cleanups that own it); the next instance with the same key and theme
// adopts it.  WebGL contexts survive canvas detach/re-attach, so an adopted
// chart needs no new context.  Unclaimed nodes are cleaned up after the TTL.
const PARKED_RENDER_TTL_MS = 15000;
interface ParkedRender {
    node: HTMLElement;
    cleanups: (() => void)[];
    themeKey: string;
    timer: ReturnType<typeof setTimeout>;
}
const parkedRenders = new Map<string, ParkedRender>();

// What a render's colours were resolved for: dark, or light on one paper
// tone. Light-mode diagrams bake the paper colour in, so a render made on
// one tone must not be adopted after the tone changes.
function renderThemeKey(isDarkMode: boolean): string {
    return isDarkMode ? 'dark' : `light:${getAppearance().paper}`;
}

function runRenderCleanups(cleanups: (() => void)[]): void {
    cleanups.forEach(cleanup => {
        try { cleanup(); } catch (e) { console.warn('Error during parked render cleanup:', e); }
    });
}

function parkRender(key: string, node: HTMLElement, cleanups: (() => void)[], themeKey: string): void {
    const prior = parkedRenders.get(key);
    if (prior) {
        clearTimeout(prior.timer);
        runRenderCleanups(prior.cleanups);
    }
    const timer = setTimeout(() => {
        const entry = parkedRenders.get(key);
        if (!entry || entry.node !== node) return;
        parkedRenders.delete(key);
        runRenderCleanups(entry.cleanups);
    }, PARKED_RENDER_TTL_MS);
    parkedRenders.set(key, { node, cleanups, themeKey, timer });
}

// Returns the parked render for `key` if its theme matches, removing it from
// the park; the caller now owns the node and its cleanups.
function claimParkedRender(key: string, themeKey: string): ParkedRender | null {
    const entry = parkedRenders.get(key);
    if (!entry || entry.themeKey !== themeKey) return null;
    clearTimeout(entry.timer);
    parkedRenders.delete(key);
    return entry;
}

interface D3RendererProps {
    spec: any;
    width?: number;
    height?: number;
    containerId?: string;
    type?: RenderType;
    onLoad?: () => void;
    onError?: (error: Error) => void;
    isStreaming?: boolean;
    isMarkdownBlockClosed?: boolean;
    forceRender?: boolean;
    config?: any;
}

// Helper function to sanitize specs by removing null/undefined values
function sanitizeSpec(obj: any): any {
    if (obj === undefined) {
        return undefined;
    }
    if (obj === null) {
        return null;
    }
    if (Array.isArray(obj)) {
        return obj.map(sanitizeSpec).filter(v => v !== undefined);
    }
    if (typeof obj === 'object') {
        const newObj: any = {};
        for (const key in obj) {
            if (Object.prototype.hasOwnProperty.call(obj, key)) {
                const value = sanitizeSpec(obj[key]);
                if (value !== undefined) {
                    newObj[key] = value;
                }
            }
        }
        return newObj;
    }
    return obj;
}
// Helper function to estimate diagram size based on content
function estimateDiagramSize(spec: any, plugin?: D3RenderPlugin): { width: number; height: number } {
    // Default fallback sizes
    const defaults = { width: 600, height: 400 };

    if (!spec || typeof spec !== 'object') return defaults;

    // If explicit dimensions are provided, use them
    if (spec.width && spec.height) {
        return { width: spec.width, height: spec.height };
    }

    // Plugin-specific size estimation
    if (plugin?.name === 'mermaid-renderer' && spec.definition) {
        const lines = spec.definition.split('\n').length;
        const avgCharsPerLine = spec.definition.length / lines;

        // Rough estimation based on content complexity
        const estimatedWidth = Math.min(Math.max(avgCharsPerLine * 8, 400), 1200);
        const estimatedHeight = Math.min(Math.max(lines * 25, 200), 800);

        return { width: estimatedWidth, height: estimatedHeight };
    }

    return defaults;
}

export const D3Renderer: React.FC<D3RendererProps> = ({
    spec,
    width = 600,
    height = 400,
    containerId,
    type = 'auto',
    onLoad,
    onError,
    isStreaming = false,
    forceRender = false,
    isMarkdownBlockClosed = true,
    config = {}
}) => {
    const { isDarkMode } = useTheme();
    const vegaContainerRef = useRef<HTMLDivElement>(null);
    const d3ContainerRef = useRef<HTMLDivElement>(null);
    const vegaViewRef = useRef<any>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [renderError, setRenderError] = useState<string | null>(null);
    const [displayWaitingMessage, setDisplayWaitingMessage] = useState<boolean>(false);
    const [showRawContent, setShowRawContent] = useState(true); // Start with raw content visible
    const [hasAttemptedRender, setHasAttemptedRender] = useState<boolean>(false);
    const [errorDetails, setErrorDetails] = useState<string[]>([]);
    const cleanupRef = useRef<(() => void) | null>(null);
    const simulationRef = useRef<any>(null);
    const [vegaEmbed, setVegaEmbed] = useState<any>(null);
    const [d3, setD3] = useState<any>(null);
    const [plugin, setPlugin] = useState<D3RenderPlugin | null>(null);

    const [isSourceModalVisible, setIsSourceModalVisible] = useState(false);
    const renderIdRef = useRef<number>(0);
    const mounted = useRef(true);
    const isRenderingRef = useRef(false);
    const isLoadingPluginRef = useRef(false);
    // A render that outlasted its time limit and is still running, with the
    // spec it is for.  Its result is shown when it finishes, and the same
    // spec is not rendered again meanwhile (utils/slowRender.ts).
    const lateRenderRef = useRef<{ key: string; work: Promise<unknown> } | null>(null);
    const lastSpecRef = useRef<any>(null);
    const specHashRef = useRef<string>('');
    const streamingContentRef = useRef<string | null>(null);
    const lastUsedPluginRef = useRef<D3RenderPlugin | null>(null);
    const lastValidSpecRef = useRef<any>(null);
    const [renderingStarted, setRenderingStarted] = useState<boolean>(false);
    const hasSuccessfulRenderRef = useRef<boolean>(false);
    const lastThemeRef = useRef<boolean>(isDarkMode);
    const [hasSuccessfulRender, setHasSuccessfulRender] = useState<boolean>(false);
    const [renderedContentHeight, setRenderedContentHeight] = useState<number | null>(null);
    // Drag-out handle for pointer-interactive plugins, revealed on hover.
    const dragHandleRef = useRef<HTMLDivElement>(null);
    const [isHovered, setIsHovered] = useState<boolean>(false);
    const showDragHandle = !!plugin?.pointerInteractive && hasSuccessfulRender && !showRawContent;
    const isDarkModeRef = useRef<boolean>(isDarkMode);
    // initializeVisualization is a useCallback with EMPTY deps (see its
    // definition below), so every prop it closes over is frozen at first
    // mount.  These refs let it read the LIVE streaming flags instead --
    // without which a diagram that first mounts with a partial body mid-stream
    // (every music spec, and any diagram spanning more than one throttled
    // display update) is re-evaluated forever against that stale partial and
    // only renders when the parent remounts it at end of stream.
    const isStreamingRef = useRef<boolean>(isStreaming);
    const isMarkdownBlockClosedRef = useRef<boolean>(isMarkdownBlockClosed);

    // Generate a stable cache key for this spec
    const cacheKey = useMemo(() => {
        if (typeof spec === 'string') {
            return spec;
        } else if (spec?.definition) {
            return spec.definition;
        } else {
            return JSON.stringify(spec);
        }
    }, [spec]);
    // Live copy for the empty-deps unmount cleanup below.
    const cacheKeyRef = useRef<string>(cacheKey);
    cacheKeyRef.current = cacheKey;

    // New state for size reservation and rendering control
    const cleanupFunctionsRef = useRef<(() => void)[]>([]);
    const [reservedSize, setReservedSize] = useState<{ width: number; height: number } | null>(null);
    const sizingManagerRef = useRef<ContainerSizingManager | null>(null);

    // Store the spec in a ref to avoid unnecessary re-renders
    useEffect(() => { lastSpecRef.current = spec; }, [spec]);

    // Keep the streaming flags in refs too — same reason as isStreamingRef.
    useEffect(() => { isStreamingRef.current = isStreaming; }, [isStreaming]);
    useEffect(() => {
        isMarkdownBlockClosedRef.current = isMarkdownBlockClosed;
    }, [isMarkdownBlockClosed]);

    // Keep isDarkMode ref in sync
    useEffect(() => {
        isDarkModeRef.current = isDarkMode;
    }, [isDarkMode]);

    // Get raw content for display during streaming
    const getRawContent = useCallback(() => {
        if (typeof spec === 'string') {
            return spec;
        } else if (spec?.definition) {
            return spec.definition;
        } else if (typeof spec === 'object') {
            return JSON.stringify(spec, null, 2);
        }
        return '';
    }, [spec]);

    const rawContent = getRawContent();

    // Size reservation removed - will be handled after plugin loads

    // Control when to show raw content vs rendered visualization
    // CRITICAL: Check global cache FIRST to avoid hiding successfully rendered diagrams
    useEffect(() => {
        // Check global cache - if this was recently rendered, keep it visible
        const cacheEntry = globalRenderCache.get(cacheKey);
        const wasCachedRecently = cacheEntry && (Date.now() - cacheEntry.timestamp) < 5000;
        
        if (wasCachedRecently && cacheEntry.rendered) {
            console.log('🔍 RENDERER: Cache hit - keeping rendered version visible');
            setShowRawContent(false);
            hasSuccessfulRenderRef.current = true;
            return;
        }
        
        console.log('🔍 RENDERER: showRawContent effect triggered', {
            hasSuccessfulRender: hasSuccessfulRenderRef.current,
            isMarkdownBlockClosed,
            isStreaming,
            hasPlugin: !!plugin,
            pluginName: plugin?.name,
            hasD3: !!d3,
            isLoading,
            currentShowRawContent: showRawContent,
            renderingStarted
        });

        // If we've already had a successful render and the block is closed, always keep showing the rendered version
        if (hasSuccessfulRenderRef.current && isMarkdownBlockClosed) {
            console.log('🔍 RENDERER: Keeping rendered version visible (successful render + closed block)');
            setShowRawContent(false);
            return;
        }

        // Show raw content if:
        // 1. This diagram is being streamed AND we don't have a successful render yet
        // 2. Plugin is not loaded yet
        // 3. Markdown block is not closed
        // 4. d3 is not loaded yet
        if ((isStreaming && !hasSuccessfulRenderRef.current) ||
            !plugin ||
            !d3 ||
            !isMarkdownBlockClosed ||
            isLoading) {
            console.log('🔍 RENDERER: Setting showRawContent=true');
            setShowRawContent(true);
        } else {
            console.log('🔍 RENDERER: Setting showRawContent=false');
            setShowRawContent(false);
        }
    }, [isStreaming, isMarkdownBlockClosed, hasSuccessfulRender, plugin, d3, isLoading]);
    // Comprehensive cleanup on unmount
    useEffect(() => {
        return () => {
            // Clean up old cache entries (> 30 seconds old) to prevent memory leak
            const now = Date.now();
            for (const [key, entry] of globalRenderCache.entries()) {
                if (now - entry.timestamp > 30000) {
                    globalRenderCache.delete(key);
                }
            }

            // Clean up sizing manager
            if (sizingManagerRef.current) {
                sizingManagerRef.current.cleanup();
                sizingManagerRef.current = null;
            }
            mounted.current = false;
            console.debug('D3Renderer cleanup triggered');

            // Hand a finished render to the instance that replaces this one
            // (see parkedRenders).  Live force simulations are not parked.
            const host = d3ContainerRef.current;
            const first = host?.firstElementChild;
            const parkable = hasSuccessfulRenderRef.current && !simulationRef.current
                && first instanceof HTMLElement ? first : null;
            if (parkable) {
                parkable.remove();
                parkRender(cacheKeyRef.current, parkable, cleanupFunctionsRef.current, renderThemeKey(isDarkModeRef.current));
                cleanupFunctionsRef.current = [];
            }

            // Execute all cleanup functions
            cleanupFunctionsRef.current.forEach(cleanup => {
                try {
                    cleanup();
                } catch (e) {
                    console.warn('Error during cleanup:', e);
                }
            });
            cleanupFunctionsRef.current = [];

            // Clean up Vega view
            try {
                if (vegaViewRef.current) {
                    vegaViewRef.current.finalize();
                    vegaViewRef.current = null;
                }
            } catch (e) {
                console.warn('Error finalizing Vega view:', e);
            }

            // Clean up D3 and simulations
            try {
                if (simulationRef.current) {
                    simulationRef.current.stop();
                    simulationRef.current = null;
                }
                if (d3ContainerRef.current) {
                    d3?.select(d3ContainerRef.current).selectAll('*').on('.', null);
                    d3ContainerRef.current.innerHTML = '';
                }
            } catch (e) {
                console.warn('Error cleaning up D3:', e);
            }

            // Disconnect ResizeObservers that plugins store on container elements
            try {
                for (const el of [d3ContainerRef.current, vegaContainerRef.current]) {
                    if (!el) continue;
                    const ro = (el as any)._vegaResizeObserver;
                    if (ro) { ro.disconnect(); delete (el as any)._vegaResizeObserver; }
                    el.querySelectorAll('[data-vega-ro]').forEach((child: Element) => {
                        const cro = (child as any)._vegaResizeObserver;
                        if (cro) { cro.disconnect(); delete (child as any)._vegaResizeObserver; }
                    });
                }
            } catch (e) {
                console.warn('Error cleaning up ResizeObservers:', e);
            }
        };
    }, []);

    // NEW: Listen for Vega-Lite plugin completion events
    useEffect(() => {
        const container = vegaContainerRef.current || d3ContainerRef.current;
        if (!container) return;

        const handleVegaRenderComplete = (event: Event) => {
            const customEvent = event as CustomEvent;
            console.log('🎉 VEGA-COMPLETE: Received vega-render-complete event', customEvent.detail);

            // Measure the rendered content and propagate height via React state
            // so the outer container claims proper space in document flow.
            // DOM manipulation alone doesn't work because React's layout
            // doesn't know about the imperative height changes.
            const eventContainer = vegaContainerRef.current || d3ContainerRef.current;
            if (eventContainer) {
                const renderedSvg = eventContainer.querySelector('svg');
                const vegaEmbedDiv = eventContainer.querySelector('.vega-embed') as HTMLElement;
                const contentEl = renderedSvg || vegaEmbedDiv;
                if (contentEl) {
                    const contentRect = contentEl.getBoundingClientRect();
                    const neededH = Math.ceil(contentRect.height) + 40;
                    setRenderedContentHeight(neededH);
                }
            }
            
            // Update component state to reflect successful render
            if (mounted.current && customEvent.detail?.success) {
                console.log('🎉 VEGA-COMPLETE: Setting component state for successful render');
                setIsLoading(false);
                setRenderError(null);
                hasSuccessfulRenderRef.current = true;
                setHasSuccessfulRender(true); // NEW: Trigger state update for effects
                setShowRawContent(false);
                onLoad?.();

                // Update global cache
                globalRenderCache.set(cacheKey, {
                    rendered: true,
                    timestamp: Date.now()
                });
            }
        };

        container.addEventListener('vega-render-complete', handleVegaRenderComplete);
        return () => container.removeEventListener('vega-render-complete', handleVegaRenderComplete);
    }, []);

    // Initialize visualization with useCallback for better performance and dependency tracking
    const initializeVisualization = useCallback(async (forceRender = false): Promise<void> => {
        if (!mounted.current) return;

        // This callback has EMPTY deps (see its closing `}, []` below), so
        // spec / isStreaming / isMarkdownBlockClosed and the cacheKey derived
        // from them are FROZEN at first mount.  Read the live values the
        // effects above keep in sync, shadowing the stale closure bindings for
        // the rest of the function.  Without this, a diagram that first mounts
        // mid-stream with a partial body (every music spec; any diagram
        // spanning more than one 5fps display update) keeps being re-evaluated
        // against that partial and only renders when the parent remounts it at
        // end of stream.
        let spec = lastSpecRef.current;
        const isStreaming = isStreamingRef.current;
        const isMarkdownBlockClosed = isMarkdownBlockClosedRef.current;
        const cacheKey = typeof spec === 'string'
            ? spec
            : (spec && spec.definition ? spec.definition : JSON.stringify(spec));

        // Adopt the DOM an unmounting instance parked for this spec (the
        // StreamedContent -> Conversation handoff at stream end) instead of
        // rendering it again.
        if (!forceRender) {
            const host = d3ContainerRef.current;
            const parked = host ? claimParkedRender(cacheKey, renderThemeKey(isDarkModeRef.current)) : null;
            if (parked && host) {
                console.info('🔧 D3RENDERER: Adopting parked render across remount');
                host.innerHTML = '';
                host.appendChild(parked.node);
                cleanupFunctionsRef.current.push(...parked.cleanups);
                hasSuccessfulRenderRef.current = true;
                if (mounted.current) {
                    setIsLoading(false);
                    setRenderError(null);
                    setHasSuccessfulRender(true);
                    setShowRawContent(false);
                }
                onLoad?.();
                globalRenderCache.set(cacheKey, { rendered: true, timestamp: Date.now() });
                return;
            }
        }

        // Check global cache to avoid duplicate work across component instances
        const cacheEntry = globalRenderCache.get(cacheKey);
        const wasCachedRecently = cacheEntry && (Date.now() - cacheEntry.timestamp) < 5000;

        if (wasCachedRecently && !forceRender && cacheEntry?.rendered) {
            // Check if this container actually has rendered content (not just a cache hit from a previous instance)
            const containerHasContent = d3ContainerRef.current?.querySelector('svg') !== null ||
                                        d3ContainerRef.current?.querySelector('.mermaid-wrapper') !== null;
            if (containerHasContent) {
                console.info('🔧 D3RENDERER: Skipping - already rendered in THIS instance');
                hasSuccessfulRenderRef.current = true;
                setIsLoading(false);
                setShowRawContent(false);
                return;
            }
            // Cache hit but container is empty (component remounted) - must re-render
            console.info('🔧 D3RENDERER: Cache hit but container empty (remount) - proceeding to render');
        }

        // If we already have a successful render and not forcing, skip
        if (hasSuccessfulRenderRef.current && !forceRender) {
            console.info('🔧 D3RENDERER: Skipping render - already successfully rendered and not forcing');
            return;
        }

        if (lateRenderRef.current?.key === cacheKey && !forceRender) {
            console.info('🔧 D3RENDERER: Earlier render of this spec is still running, not starting another');
            return;
        }
        lateRenderRef.current = null;

        // Prevent concurrent plugin loading
        if (isLoadingPluginRef.current) {
            console.info('🔧 D3RENDERER: Plugin already loading, skipping duplicate call');
            return;
        }

        console.info('🔧 D3RENDERER: initializeVisualization called, isRendering:', isRenderingRef.current, {
            hasPlugin: !!plugin,
            hasD3: !!d3,
            specType: spec?.type
        });

        // Track loaded values for immediate use
        let loadedPlugin: D3RenderPlugin | undefined = undefined;
        let loadedD3: any = undefined;

        // Load the appropriate plugin for this spec
        if (!plugin && spec) {
            // If spec is still a raw string, try parsing it into an object
            // before plugin lookup.  Plugins check spec.type on an object,
            // so a string always fails canHandle().
            if (typeof spec === 'string') {
                const parsed = parseD3Spec(spec);
                if (parsed && typeof parsed === 'object') {
                    spec = parsed;
                }
            }

            // Unwrap {type: 'd3'|'basic-chart', definition: <spec>} envelopes
            // used by DiagramRenderPage / render_diagram / external callers.
            // The inner definition holds the real plugin-targeted spec.  See
            // unwrapDiagramEnvelope for why only 'd3'/'basic-chart' unwrap here
            // (D-320) and why a typeless inner is now substituted (D-321).
            spec = unwrapDiagramEnvelope(spec);

            // Collects the reason any plugin chunk failed to import, so that a
            // load failure below is not reported as "no compatible plugin",
            // which sends diagnosis to the diagram definition instead.
            const loadDiagnostics = { loadFailures: [] as string[] };
            isLoadingPluginRef.current = true;
            console.info('🔧 D3RENDERER: Loading plugin for spec:', spec.type);
            const PLUGIN_LOAD_TIMEOUT_MS = 15000;
            try {
                // Bounded by a race and released in the finally below. This
                // was previously straight-line: set true, await, set false.
                // A rejected OR never-settling load skipped the reset and
                // latched the flag true permanently, so every later attempt
                // returned at the gate above with hasPlugin false --
                // measured at 232,449 attempts before the 35s capture gave
                // up, with pageerrors=[] because nothing ever threw: the
                // plugin chunk import simply never completed.
                loadedPlugin = await Promise.race([
                    findPluginForSpec(spec, loadDiagnostics),
                    new Promise<undefined>((_, reject) => setTimeout(
                        () => reject(new Error(
                            'Timed out loading a renderer plugin for "'
                            + (spec?.type || 'unknown') + '" after '
                            + PLUGIN_LOAD_TIMEOUT_MS + 'ms',
                        )),
                        PLUGIN_LOAD_TIMEOUT_MS,
                    )),
                ]);
            } catch (err: any) {
                // Report rather than stall again: a released latch that says
                // nothing just re-enters the same wait on the next attempt.
                const msg = err?.message || String(err);
                console.error('🔧 D3RENDERER: Plugin load failed:', msg);
                setRenderError(msg);
                setErrorDetails([msg, 'The renderer plugin chunk did not '
                    + 'load or timed out. This is a load failure, not a '
                    + 'problem with the diagram definition.']);
                setIsLoading(false);
                return;
            } finally {
                isLoadingPluginRef.current = false;
            }
            if (!loadedPlugin) {
                console.error('🔧 D3RENDERER: No compatible plugin found for spec:', spec);
                const msg = `No compatible plugin found for visualization type "${spec?.type || 'unknown'}"`;
                setRenderError(msg);
                // Derived from the registry, not hand-maintained: the previous
                // literal had drifted and omitted music, latex, vega, plotly
                // and chord, so a registered plugin looked unsupported and
                // pointed diagnosis away from the real cause (a canHandle
                // predicate rejecting the spec).
                const registeredList = getAvailablePlugins()
                    .map((p) => p.name.replace(/-(renderer|diagram)$/, ''))
                    .sort();
                const registered = registeredList.join(', ');
                const details = [msg, `Registered renderers: ${registered}`];
                if (loadDiagnostics.loadFailures.length > 0) {
                    // A chunk that never imported arrives here as an absent
                    // plugin, identical to a decline.  Name it, otherwise the
                    // message contradicts itself: it lists the renderer as
                    // registered while claiming none was compatible.
                    details.push('Renderer chunks that FAILED TO LOAD (likely cause): '
                        + loadDiagnostics.loadFailures.join('; '));
                    details.push('Reload the page to re-fetch the renderer chunk.');
                } else if (spec?.type && registeredList.includes(spec.type)) {
                    // The type IS registered; its canHandle declined THIS spec.
                    // The bare "no compatible plugin" wording contradicts the
                    // registered list above and misdirects to a missing-renderer
                    // hunt.  Name the real cause: a spec-SHAPE mismatch, whose
                    // usual source is invented fields, fields borrowed from a
                    // different syntax, or an absent/mismatched `type`.
                    details.push(`The "${spec.type}" renderer IS registered but declined this `
                        + 'spec because its shape was not recognised. This is a spec problem, '
                        + 'not a missing renderer: check the field names against the '
                        + `${spec.type} schema (a common cause is invented fields, or fields `
                        + `from a different syntax) and that "type" is "${spec.type}".`);
                } else {
                    details.push('A registered renderer can still decline a spec whose shape it does not recognise.');
                }
                setErrorDetails(details);
                setIsLoading(false);
                return;
            }
            console.info('🔧 D3RENDERER: Plugin loaded:', loadedPlugin.name);
            setPlugin(loadedPlugin);
        }
        
        // Load d3 separately if needed (not tied to plugin loading)
        if (!d3 && !loadedD3) {
            console.info('🔧 D3RENDERER: Loading d3 module');
            loadedD3 = await import('d3');
            setD3(loadedD3);
        }

        // Get current values (either from state or just loaded)
        const currentPlugin = loadedPlugin || plugin;
        const currentD3 = loadedD3 || d3;

        // Early exit if we still don't have plugin or d3
        if (!currentPlugin || !currentD3) {
            console.info('🔧 D3RENDERER: Waiting for plugin and d3 to load...', { hasPlugin: !!plugin, hasD3: !!d3 });
            return;
        }
        
        // CRITICAL: Once we have both plugin and d3, don't reload them
        // This prevents the 19 redundant "Plugin loaded" messages during streaming
        if (!plugin) setPlugin(currentPlugin);
        if (!d3) setD3(currentD3);

        // Once we start rendering, hide the spinner permanently
        if (!renderingStarted) {
            setRenderingStarted(true);
        }

        // Don't show loading state if we're showing raw content
        // But DO show it briefly while loading plugin
        if (!plugin || !d3) {
            setIsLoading(true);
        } else if ((!hasAttemptedRender || !isStreaming) && !hasSuccessfulRenderRef.current && !showRawContent) {
            setIsLoading(true);
        }

        console.info('🔧 D3RENDERER: Starting render with plugin:', currentPlugin.name);

        // Prevent concurrent renders that cause loops in Safari
        // But check AFTER async plugin loading completes
        if (isRenderingRef.current && !forceRender) {
            console.log('Skipping concurrent render to prevent Safari loop');
            return;
        }

        console.info('🔧 D3RENDERER: Setting isRendering=true');
        isRenderingRef.current = true;
        try {
            // Clear previous cleanup functions
            cleanupFunctionsRef.current.forEach(cleanup => cleanup());
            cleanupFunctionsRef.current = [];

            if (!spec) {
                throw new Error('No specification provided');
            }

            let parsed: any;
            let specLines: string[];

            // Determine if we should attempt to render or show waiting message
            let attemptRender = !isStreaming || isMarkdownBlockClosed || forceRender;
            let localShouldShowWaitingPlaceholder = isStreaming && !isMarkdownBlockClosed && !forceRender;

            try {
                if (typeof spec === 'string') {
                    console.debug('Parsing string spec:', spec.substring(0, 100) + '...');
                    // Clean up the spec string
                    specLines = spec
                        .replace(/\r\n/g, '\n')
                        .split('\n')
                        .map(line => line.trim())
                        .filter(line => !line.trim().startsWith('//') && line.trim() !== '');

                    // Check if we have a complete code block
                    if (!specLines.length) {
                        setIsLoading(true);
                        return; // Exit early if code block is incomplete
                    }

                    const cleanSpec = specLines.join('\n').replace(/\/\*[\s\S]*?\*\//g, '');
                    parsed = JSON.parse(cleanSpec);
                } else {
                    console.debug('Using object spec directly');
                    parsed = spec;
                }
            } catch (parseError) {
                // During streaming, this could be an incomplete JSON
                if (isStreaming && !isMarkdownBlockClosed) {
                    streamingContentRef.current = typeof spec === 'string' ? spec : null;
                    if (isLoading && !hasSuccessfulRenderRef.current) setIsLoading(false);
                    setDisplayWaitingMessage(true);
                    return;
                } else {
                    setIsLoading(true); // Keep loading while we wait for complete spec
                    console.debug('Waiting for complete spec:', parseError);
                    return;
                }
            }

            // Strip tool-call / function-call sentinel tags that leaked from the
            // model into the fenced diagram body (e.g. a trailing parameter/invoke
            // close pair). Runs BEFORE the completeness check below -- which reads
            // parsed.definition -- so trailing cruft cannot make a graphviz/mermaid
            // body look unbalanced and stall rendering. Only specific sentinel tag
            // NAMES are removed, never a generic bracketed tag, so the XML-based
            // drawio definition survives. Clone rather than mutate the caller's spec.
            if (parsed && typeof parsed.definition === 'string') {
                const cleanedDefinition = stripToolCallArtifacts(parsed.definition);
                if (cleanedDefinition !== parsed.definition) {
                    parsed = { ...parsed, definition: cleanedDefinition };
                }
            }

            // If we have a parsed spec, determine if it's complete enough to render
            if (parsed) {
                const specType = parsed.type || '';

                // For streaming content, check if the definition is complete enough
                if (isStreaming && !isMarkdownBlockClosed) {
                    // If we have a plugin with isDefinitionComplete method, use it on the original spec string
                    if (plugin?.isDefinitionComplete && typeof spec === 'string') {
                        const isComplete = plugin.isDefinitionComplete(spec);
                        console.debug(`Checking if ${plugin.name} definition is complete:`, isComplete);

                        if (!isComplete) {
                            attemptRender = false;
                        }
                    } else if (specType === 'mermaid' || specType === 'graphviz') {
                        // Use the generic isDiagramDefinitionComplete utility
                        const isComplete = isDiagramDefinitionComplete(
                            parsed.definition || '',
                            specType
                        );

                        if (!isComplete) {
                            attemptRender = false;
                        }
                    }
                }

                // If we're going to attempt rendering, store this as our last valid spec
                if (attemptRender) {
                    lastValidSpecRef.current = parsed;
                }
            }

            // Update the waiting message state based on streaming and render attempt
            setDisplayWaitingMessage(localShouldShowWaitingPlaceholder);

            // If we're not attempting to render, exit early
            if (!attemptRender) {
                return;
            } else {
                // Mark that we've attempted a render
                setHasAttemptedRender(true);
            }

            // Log the parsed spec for debugging
            console.debug('D3Renderer: Successfully parsed spec:', {
                type: parsed.type,
                renderer: parsed.renderer,
                pluginName: plugin?.name
            });

            // Only proceed with rendering if we have a valid parsed spec
            if (currentPlugin && (type === 'd3' || parsed.renderer === 'd3' || typeof parsed.render === 'function')) {
                const container = d3ContainerRef.current;
                if (!container || !currentPlugin) return;

                console.info('🔧 D3RENDERER: About to render with plugin:', currentPlugin.name);

                // Check if this is a Graphviz or Mermaid plugin
                lastUsedPluginRef.current = currentPlugin || null;
                // Initialize sizing manager if we have a plugin with sizing config
                if (currentPlugin?.sizingConfig && !sizingManagerRef.current) {
                    sizingManagerRef.current = new ContainerSizingManager();
                    sizingManagerRef.current.applySizingConfig(container, currentPlugin.sizingConfig, isDarkModeRef.current);
                    cleanupFunctionsRef.current.push(() => {
                        sizingManagerRef.current?.cleanup();
                    });
                }

                // Cleanup existing simulation
                if (simulationRef.current) {
                    try {
                        simulationRef.current.stop();
                        simulationRef.current = null;
                    } catch (error) {
                        console.warn('Error cleaning up simulation:', error);
                    }
                    simulationRef.current = null;
                }

                // Derive container sizing from the plugin's sizingConfig.
                // Plugins without config (or with 'fixed' strategy) get the
                // explicit width/height props; everything else scales to fit.
                const sizingConfig = currentPlugin?.sizingConfig;
                const isFlexible = sizingConfig
                    ? sizingConfig.sizingStrategy !== 'fixed'
                    : false;
                const needsDynamicHeight = sizingConfig?.needsDynamicHeight ?? false;
                const needsOverflowVisible = sizingConfig?.needsOverflowVisible ?? false;
                const configMinHeight = sizingConfig?.minHeight;

                // Also check if container will contain error content
                const willHaveError = renderError !== null;

                // D-001: an explicit spec canvas overrides the flexible default so
                // the requested width/height is laid out (and captured) instead of
                // being clamped to the sizingConfig default. Null for a spec that
                // omits dimensions or a 'fixed' plugin -> existing behaviour.
                // Also null for a plugin that owns its spec dimensions (Vega-Lite):
                // its width/height are plot-area properties, not a canvas.
                const explicitContainerDims = resolveContainerDimensions(parsed, sizingConfig?.sizingStrategy, currentPlugin);
                // D-043 (regression real cause): this imperative block writes the
                // final styles onto the ACTUAL d3 render container (d3ContainerRef,
                // where the SVG lives) AFTER React applies containerStyles, so it
                // wins at runtime. For a 'fixed' plugin (chord) it pinned the
                // container to the component `width` prop (default 600px) with
                // overflow:hidden, clipping the right edge of an explicit canvas
                // wider than the frame (chord-w1-14 860px, w2-10 1400px, w2-14
                // 2000px). resolveContainerDimensions is null for 'fixed', so the
                // JSX containerStyles width fix never survived this override.
                // Adopt the explicit px width here (the width-axis analog of
                // needsDynamicHeight) and relax overflow to 'auto' so the whole
                // canvas is laid out and the ancestor capture-fit unclip reveals
                // it. Null for normal/small fixed canvases -> byte-identical.
                const fixedContainerWidth = resolveFixedContainerWidth(parsed, sizingConfig?.sizingStrategy);
                const renderBox = resolveRenderContainerBox({
                    explicitContainerDims,
                    fixedContainerWidth,
                    isFlexible,
                    fallbackWidthPx: width,
                    needsOverflowVisible,
                    willHaveError,
                });
                container.style.width = renderBox.width;
                container.style.height = (needsDynamicHeight || willHaveError)
                    ? 'auto'
                    : (explicitContainerDims ? explicitContainerDims.height : `${height}px`);
                container.style.minHeight = configMinHeight != null ? `${configMinHeight}px` : 'unset';
                container.style.maxHeight = (needsDynamicHeight || willHaveError || explicitContainerDims) ? 'none' : 'unset';
                container.style.position = 'relative';
                container.style.overflow = renderBox.overflow;

                // Create temporary container for safe rendering
                const tempContainer = document.createElement('div');
                tempContainer.style.width = '100%';
                tempContainer.style.height = 'auto';

                let renderSuccessful = false;

                try {
                    // Clear any existing content
                    if (container.firstChild) {
                        container.removeChild(container.firstChild);
                    }

                    const sanitizedParsed = sanitizeSpec(parsed);
                    if (typeof parsed.render === 'function') {
                        const result = sanitizedParsed.render.call(sanitizedParsed, tempContainer, d3);
                        renderSuccessful = true;

                        // If result is a function, use it as cleanup
                        if (typeof result === 'function') {
                            cleanupRef.current = result;
                            cleanupFunctionsRef.current.push(result);
                        }

                        // Register simulation cleanup if it exists
                        if (simulationRef.current) {
                            cleanupFunctionsRef.current.push(() => {
                                if (simulationRef.current) {
                                    simulationRef.current.stop();
                                    simulationRef.current = null;
                                }
                            });
                        }
                    } else if (currentPlugin) {
                        console.info('🔧 D3RENDERER: Calling plugin.render for:', currentPlugin.name);

                        // Add timeout for plugin render to prevent infinite hang
                        // D-001: an explicit numeric spec.width/height WINS over
                        // the component's container-derived props (which the old
                        // code overwrote them with, silently discarding a
                        // requested canvas). No-op when the spec omits dimensions.
                        // A plugin that ownsSpecDimensions gets neither key: its
                        // spec's width/height are document properties.
                        const pluginDims = pluginDimensionProps(currentPlugin, sanitizedParsed, width, height);
                        const work = Promise.resolve(currentPlugin.render(tempContainer, currentD3, {
                                ...sanitizedParsed,
                                ...pluginDims,
                                // tempContainer is detached until this render
                                // resolves, so the plugin cannot measure its
                                // eventual width; the live container can be.
                                // Width-dependent caps (axis labelLimit) use it.
                                containerWidth: container.clientWidth || undefined,
                                isStreaming: isStreaming,
                                isMarkdownBlockClosed: isMarkdownBlockClosed,
                                forceRender: forceRender,
                            }, isDarkModeRef.current));
                        const renderPromise = watchSlowRender(work, late => {
                            const entry = { key: cacheKey, work: late };
                            lateRenderRef.current = entry;
                            late.then(() => {
                                if (lateRenderRef.current !== entry) return;
                                lateRenderRef.current = null;
                                if (!mounted.current || hasSuccessfulRenderRef.current) return;
                                console.info('🔧 D3RENDERER: Slow render finished, showing it');
                                const lateCleanup = (tempContainer as any).__vizCleanup;
                                if (typeof lateCleanup === 'function') {
                                    cleanupFunctionsRef.current.push(lateCleanup);
                                }
                                container.innerHTML = '';
                                container.appendChild(tempContainer);
                                setIsLoading(false);
                                setRenderError(null);
                                hasSuccessfulRenderRef.current = true;
                                setHasSuccessfulRender(true);
                                setShowRawContent(false);
                                onLoad?.();
                                globalRenderCache.set(cacheKey, { rendered: true, timestamp: Date.now() });
                            }, (lateError: any) => {
                                if (lateRenderRef.current !== entry) return;
                                lateRenderRef.current = null;
                                if (!mounted.current || hasSuccessfulRenderRef.current) return;
                                const lateMessage = lateError?.message || 'Render failed';
                                setRenderError(lateMessage);
                                setErrorDetails([lateMessage]);
                            });
                        }, SLOW_RENDER.ms);

                        console.info('🔧 D3RENDERER: Awaiting plugin render...');
                        await renderPromise;
                        console.info('🔧 D3RENDERER: Plugin render completed');

                        // Plugins holding resources React cannot see (WebGL
                        // contexts, observers) expose a teardown on the container.
                        // Run it with the other cleanups on re-render and unmount.
                        const vizCleanup = (tempContainer as any).__vizCleanup;
                        if (typeof vizCleanup === 'function') {
                            cleanupFunctionsRef.current.push(vizCleanup);
                        }

                        renderSuccessful = true;
                    } else {
                        throw new Error('No render function or compatible plugin found');
                    }
                } catch (renderError) {
                    console.error('D3 render error:', renderError);
                    if (mounted.current) {
                        const errorMessage = renderError instanceof Error ? renderError.message : 'Render failed';
                        setRenderError(errorMessage);
                        setErrorDetails([errorMessage]);

                        // If it was a timeout, show helpful message
                        if (errorMessage.includes('timeout')) {
                            setErrorDetails([
                                'Rendering is taking longer than expected. It is still running and will be shown here if it finishes.',
                                'A renderer library or data request may be waiting behind other requests to the server; otherwise the diagram may be too complex or malformed.'
                            ]);
                        }
                    }
                }

                // Only replace main container content if render was successful
                if (renderSuccessful) {
                    container.innerHTML = '';
                    container.appendChild(tempContainer);

                    if (mounted.current) setIsLoading(false);
                    setRenderError(null);
                    console.log('🔍 RENDERER: Render successful, setting hasSuccessfulRenderRef=true');
                    hasSuccessfulRenderRef.current = true;
                    setHasSuccessfulRender(true);
                    setShowRawContent(false);
                    onLoad?.();

                    // Update global cache
                    globalRenderCache.set(cacheKey, {
                        rendered: true,
                        timestamp: Date.now()
                    });
                } else {
                    // Render failed — keep the error state from the catch block
                    if (mounted.current) setIsLoading(false);
                    console.log('🔍 RENDERER: Render failed, preserving error state');
                }

                // Add retry button for Mermaid diagrams if there was an error
                if (!renderSuccessful && (currentPlugin?.name === 'mermaid-renderer')) {
                    const retryButton = document.createElement('button');
                    retryButton.innerHTML = '🔄 Retry Rendering';
                    retryButton.className = 'diagram-action-button mermaid-retry-button';
                    retryButton.style.cssText = `
                    background-color: #4361ee;
                    color: white;
                    border: none;
                    border-radius: 4px;
                    padding: 8px 16px;
                    margin: 10px auto;
                    cursor: pointer;
                    display: block;
                `;
                    retryButton.onclick = () => {
                        lateRenderRef.current = null;
                        initializeVisualization();
                    };
                    container.appendChild(retryButton);
                }

                return;
            }
        } catch (error: any) {
            if ((isStreaming && !isMarkdownBlockClosed) || !currentPlugin) {
                console.debug('Suppressing streaming error:', error.message);
                // Keep the waiting message visible
                if (!hasSuccessfulRenderRef.current) {
                    setDisplayWaitingMessage(true);
                }
                // Don't update error state during streaming
            } else {
                console.error('Visualization error:', error);
                if (mounted.current) {
                    setRenderError(error.message);
                    setIsLoading(false);
                }
            }
        } finally {
            console.info('🔧 D3RENDERER: Setting isRendering=false');
            isRenderingRef.current = false;
        }
    }, []);

    // Separate effect to trigger re-render when plugin/d3 loads
    // This effect runs ONLY when plugin or d3 changes from null to loaded
    useEffect(() => {
        // Don't trigger if we already have a successful render and spec hasn't changed
        // This prevents ~10 redundant trigger attempts after initial success
        if (hasSuccessfulRenderRef.current) {
            console.info('🔧 D3RENDERER: Plugin/d3 available but already rendered, skipping');
            return;
        }

        if (plugin && d3 && spec) {
            console.info('🔧 D3RENDERER: Plugin and d3 available, triggering render');
            initializeVisualization(forceRender);
        }
    }, [plugin, d3]); // Removed spec, initializeVisualization, forceRender to prevent redundant triggers
    // Note: spec changes are already handled by the main rendering useEffect below
    // This effect only needs to trigger when dependencies become available

    // Main rendering useEffect with stable dependencies
    useEffect(() => {
        if (!mounted.current) return;

        // Create a stable hash that excludes timestamp and streaming flags
        const specHash = typeof spec === 'string' ? spec :
            [
                spec?.definition || '',
                spec?.type || '',
                spec?.width || '',
                spec?.height || ''
            ].join('|');

        // Skip if spec hasn't changed AND we already have a successful render
        if (specHash === specHashRef.current && !forceRender && hasSuccessfulRenderRef.current) {
            console.debug('Skipping render - spec unchanged and already successfully rendered');
            return;
        }

        // Update hash even if we don't render yet (to track changes)
        specHashRef.current = specHash;

        // Trigger rendering immediately when markdown block closes, even during streaming
        const shouldRender = (
            !hasSuccessfulRenderRef.current ||
            isMarkdownBlockClosed ||  // Render as soon as block closes, don't wait for streaming to end
            forceRender
        ) && spec && (typeof spec === 'string' ? spec.trim().length > 0 : true);

        if (shouldRender) {
            const currentRender = ++renderIdRef.current;
            console.debug(`Starting render #${currentRender}, isStreaming: ${isStreaming}, blockClosed: ${isMarkdownBlockClosed}, hasPlugin: ${!!plugin}, hasSuccessfulRender: ${hasSuccessfulRenderRef.current}`);
            initializeVisualization(forceRender);
        }
    }, [spec, isStreaming, isMarkdownBlockClosed, forceRender, initializeVisualization]);
    // Separate effect for theme changes to avoid circular dependencies
    useEffect(() => {
        // Show Safari-specific warning for diagram rendering issues
        if (isSafari() && (renderError || !hasSuccessfulRenderRef.current)) {
            console.warn('🍎 SAFARI-COMPAT: Safari detected with rendering issues. Consider showing browser upgrade notice.');
        }

        // Detect Safari for theme change handling
        const safariDetected = isSafari();

        // For Safari users, add an additional notice about potential issues
        if (safariDetected && renderError) {
            console.warn('🍎 SAFARI-NOTICE: Diagram rendering failed on Safari. This is a known compatibility issue.');
        }

        console.log('🎨 THEME-EFFECT: Theme effect triggered', {
            isDarkMode,
            lastTheme: lastThemeRef.current,
            themeChanged: isDarkMode !== lastThemeRef.current,
            hasSpec: !!lastSpecRef.current,
            hasSuccessfulRender: hasSuccessfulRenderRef.current,
            renderingStarted
        });

        // Only re-render for theme changes if we've already had a successful render
        // and the theme actually changed from the last render
        if (lastSpecRef.current && hasSuccessfulRenderRef.current && renderingStarted &&
            isDarkMode !== lastThemeRef.current) {
            console.log('Theme changed, re-rendering visualization');
            lastThemeRef.current = isDarkMode; // Update to track the new theme

            // Use a longer debounce for Safari to prevent render loops
            const debounceTime = safariDetected ? 1000 : 100; // Even longer for Safari

            const themeChangeTimer = setTimeout(() => {
                // Extra safety check for Safari
                if (isSafari() && isRenderingRef.current) {
                    console.log('Safari: Skipping theme change render due to concurrent operation');
                    return;
                }

                try {
                    initializeVisualization(true); // Force render on theme change
                } catch (error) {
                    console.error('Theme change render failed:', error);
                }
            }, debounceTime);

            return () => clearTimeout(themeChangeTimer);
        }
    }, [isDarkMode]); // Remove initializeVisualization dependency to break circular dependency

    // Light-mode diagrams take their surface, label chips and contrast
    // reference from the paper tone. Re-render when it changes. Dark does not
    // use the paper, so nothing is done there.
    useEffect(() => {
        let timer: ReturnType<typeof setTimeout> | null = null;
        let lastPaper = getAppearance().paper;
        const unsubscribe = subscribeAppearance(prefs => {
            if (prefs.paper === lastPaper) return;
            lastPaper = prefs.paper;
            if (isDarkModeRef.current || !lastSpecRef.current || !hasSuccessfulRenderRef.current) return;
            if (timer) clearTimeout(timer);
            timer = setTimeout(() => {
                timer = null;
                try {
                    initializeVisualization(true);
                } catch (error) {
                    console.error('Paper tone change render failed:', error);
                }
            }, 100);
        });
        return () => {
            unsubscribe();
            if (timer) clearTimeout(timer);
        };
    }, []);

    const isD3Render = useMemo(() => {
        return type === 'd3' || (typeof spec === 'object' && (spec?.renderer === 'd3' || !!plugin));
    }, [type, spec]);

    // Drag-out: the rendered diagram can be dragged into other applications
    // as a PNG. The whole container is the drag source for a static diagram;
    // a plugin that owns pointer gestures (pointerInteractive) gets a small
    // handle instead, so dragging the diagram itself still pans/zooms/brushes.
    // Such a plugin may expose __vizExportPng on its render root when its
    // SVG alone is not the picture (Plotly's WebGL traces are on a canvas).
    useEffect(() => {
        const container = d3ContainerRef.current;
        if (!container || !plugin) return;
        const handle = dragHandleRef.current ?? undefined;
        if (plugin.pointerInteractive && !handle) return;
        return attachDiagramDrag(container, {
            // Static diagrams drag from anywhere; interactive ones only from the handle.
            dragSource: plugin.pointerInteractive ? handle : undefined,
            copySource: handle,
            exportPng: () => {
                const exporter = (container.firstElementChild as any)?.__vizExportPng;
                return typeof exporter === 'function' ? exporter() : null;
            },
            onCopied: (ok) => (ok
                ? message.success('Diagram copied as image — paste it into Slack or a document')
                : message.error('Could not copy the diagram to the clipboard')),
        });
        // d3ContainerRef.current exists only on the isD3Render branch.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [plugin, isD3Render, showDragHandle]);

    // Get container styles from plugin config or use defaults
    const containerStyles = useMemo(() => {
        if (plugin?.sizingConfig?.containerStyles) {
            const baseStyles = plugin.sizingConfig.containerStyles;

            // Apply sizing strategy overrides
            if (plugin.sizingConfig.sizingStrategy === 'auto-expand') {
                return {
                    ...baseStyles,
                    height: 'auto',
                    maxHeight: 'none',
                    minHeight: 'auto',
                    overflow: plugin.sizingConfig.needsOverflowVisible ? 'visible' : (baseStyles.overflow || 'auto')
                };
            } else if (plugin.sizingConfig.sizingStrategy === 'responsive') {
                // D-001: an explicit spec canvas (e.g. 220x2400, 3600x2600) must
                // survive the responsive default (width 100%, fixed 400px height,
                // overflow hidden) that otherwise crops it to ~600x400. When the
                // spec asked for a size, adopt it on the container and lift the
                // width cap / enable scroll so the whole canvas is laid out and
                // captured. A spec without explicit dims is untouched (null).
                const explicit = resolveContainerDimensions(spec, 'responsive', plugin);
                if (explicit) {
                    return {
                        ...baseStyles,
                        width: explicit.width,
                        height: explicit.height,
                        maxWidth: 'none',
                        maxHeight: 'none',
                        overflow: baseStyles.overflow || 'auto'
                    };
                }
                return {
                    ...baseStyles,
                    width: '100%',
                    maxWidth: '100%'
                };
            }

            // For plugins that need responsive width, don't use the width prop
            if (plugin?.name === 'drawio-renderer') {
                return {
                    ...baseStyles,
                    width: '100%'
                };
            }

            // D-043 (regression): a 'fixed'-strategy plugin (chord) with an
            // explicit spec canvas WIDER than the ~632px capture frame was
            // clipped on the right — the inner render container defaulted to
            // width:100% + overflow:auto, and the capture-fit unclip only relaxes
            // the container's ancestors, never this inner wrapper. Adopt the
            // explicit width on the container (the width-axis analog of
            // needsDynamicHeight) so it holds the full canvas and the ancestor
            // unclip reveals it. Normal/small fixed canvases return null and are
            // byte-identical.
            if (plugin.sizingConfig.sizingStrategy === 'fixed') {
                const fixedWidth = resolveFixedContainerWidth(spec, 'fixed');
                if (fixedWidth) {
                    return {
                        ...baseStyles,
                        width: fixedWidth,
                        maxWidth: 'none',
                        overflow: baseStyles.overflow || 'auto',
                    };
                }
            }

            return baseStyles;
        }
        return {
            width: '100%',
            height: 'auto',
            overflow: 'auto'
        };
    }, [plugin, height, spec]);
    const outerContainerStyle: CSSProperties = {
        position: 'relative',
        width: '100%',
        maxWidth: '100%',
        height: 'auto',
        minHeight: renderedContentHeight ? `${renderedContentHeight}px` : 'auto',
        display: 'block',
        margin: '1em 0',
        padding: 0,
        boxSizing: 'border-box',
        minWidth: plugin?.sizingConfig?.sizingStrategy === 'content-driven' ? 'unset' : '100%',
        // Reserve space based on estimated size to prevent layout shifts
        ...(reservedSize && !hasSuccessfulRenderRef.current ? {
            minHeight: `${reservedSize.height}px`,
            minWidth: `${Math.min(reservedSize.width, 800)}px` // Cap width to prevent horizontal overflow
        } : {})
    };

    // Function to open visualization in a popout window
    const openInPopout = (svg: SVGElement, title: string = 'Visualization') => {
        if (!svg) return;

        // Get the SVG dimensions - need to cast to SVGGraphicsElement to access getBBox
        const svgGraphics = svg as unknown as SVGGraphicsElement;
        let width = 600;
        let height = 400;

        try {
            // Try to get the bounding box
            const bbox = svgGraphics.getBBox();
            width = Math.max(bbox.width + 50, 400); // Add padding, minimum 400px
            height = Math.max(bbox.height + 100, 300); // Add padding, minimum 300px
        } catch (e) {
            console.warn('Could not get SVG dimensions, using defaults', e);
            // Use default dimensions if getBBox fails
        }

        // Get SVG data
        const svgData = new XMLSerializer().serializeToString(svg);

        // Create an HTML document that will display the SVG responsively
        const htmlContent = `
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>${title}</title>
            <style>
                body {
                    margin: 0;
                    padding: 0;
                    display: flex;
                    flex-direction: column;
                    height: 100vh;
                    background-color: #f8f9fa;
                    font-family: system-ui, -apple-system, sans-serif;
                }
                .toolbar {
                    background-color: #f1f3f5;
                    border-bottom: 1px solid #dee2e6;
                    padding: 8px;
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                }
                .toolbar button {
                    background-color: #4361ee;
                    color: white;
                    border: none;
                    border-radius: 4px;
                    padding: 6px 12px;
                    cursor: pointer;
                    margin-right: 8px;
                    font-size: 14px;
                }
                .toolbar button:hover {
                    background-color: #3a0ca3;
                }
                .container {
                    flex: 1;
                    display: flex;
                    justify-content: center;
                    align-items: center;
                    overflow: auto;
                    padding: 20px;
                }
                svg {
                    max-width: 100%;
                    max-height: 100%;
                    height: auto;
                    width: auto;
                }
                @media (prefers-color-scheme: dark) {
                    body {
                        background-color: #212529;
                        color: #f8f9fa;
                    }
                    .toolbar {
                        background-color: #343a40;
                        border-bottom: 1px solid #495057;
                    }
                }
            </style>
        </head>
        <body>
            <div class="toolbar">
                <div>
                    <button onclick="zoomIn()">Zoom In</button>
                    <button onclick="zoomOut()">Zoom Out</button>
                    <button onclick="resetZoom()">Reset</button>
                </div>
                <div>
                    <button onclick="downloadSvg()">Download SVG</button>
                </div>
            </div>
            <div class="container" id="svg-container">
                ${svgData}
            </div>
            <script>
                const svg = document.querySelector('svg');
                let currentScale = 1;
                
                // Make sure SVG is responsive
                svg.setAttribute('width', '100%');
                svg.setAttribute('height', '100%');
                svg.style.maxWidth = '100%';
                svg.style.maxHeight = '100%';
                svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
                
                function zoomIn() {
                    currentScale *= 1.2;
                    svg.style.transform = \`scale(\${currentScale})\`;
                }
                
                function zoomOut() {
                    currentScale /= 1.2;
                    svg.style.transform = \`scale(\${currentScale})\`;
                }
                
                function resetZoom() {
                    currentScale = 1;
                    svg.style.transform = 'scale(1)';
                }
                
                function downloadSvg() {
                    const svgData = new XMLSerializer().serializeToString(svg);
                    const svgBlob = new Blob([svgData], {type: 'image/svg+xml'});
                    const url = URL.createObjectURL(svgBlob);
                    
                    const link = document.createElement('a');
                    link.href = url;
                    link.download = '${title.toLowerCase().replace(/[^a-z0-9]/g, '-')}-${Date.now()}.svg';
                    document.body.appendChild(link);
                    link.click();
                    document.body.removeChild(link);
                    
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                }
            </script>
        </body>
        </html>
        `;

        // Create a blob with the HTML content
        const blob = new Blob([htmlContent], { type: 'text/html' });
        const url = URL.createObjectURL(blob);

        // Open in a new window with specific dimensions
        const popupWindow = window.open(
            url,
            'D3Visualization',
            `width=${width},height=${height},resizable=yes,scrollbars=yes,status=no,toolbar=no,menubar=no,location=no`
        );

        // Focus the new window
        if (popupWindow) {
            popupWindow.focus();
        }

        // Clean up the URL object after a delay
        setTimeout(() => URL.revokeObjectURL(url), 10000);
    };

    // Function to save SVG
    const saveSvg = (svg: SVGElement, filename: string = `visualization-${Date.now()}.svg`) => {
        if (!svg) return;

        // Create a new SVG with proper XML declaration and doctype
        const svgData = new XMLSerializer().serializeToString(svg);

        // Create a properly formatted SVG document with XML declaration
        const svgDoc = `<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">
${svgData}`;

        // Create a blob with the SVG content
        const blob = new Blob([svgDoc], { type: 'image/svg+xml' });
        const url = URL.createObjectURL(blob);

        // Create a download link
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);

        // Clean up the URL object after a delay
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };

    return (
        <div
            id={containerId || 'd3-container'}
            style={outerContainerStyle}
            className={`d3-container ${isStreaming ? 'streaming' : ''}`}
            data-render-id={renderIdRef.current}
            data-visualization-type={typeof spec === 'object' && spec?.type ? spec.type : 'unknown'}
            data-viz-source-hash={(() => {
                // Fingerprint for content-based diagram matching during export.
                // Must stay in sync with _viz_fingerprint() in conversation_exporter.py.
                const src = (typeof spec === 'string' ? spec
                    : spec?.definition ?? JSON.stringify(spec)).trim();
                return `${src.length}:${src.substring(0, 64)}`;
            })()}
            onMouseEnter={() => setIsHovered(true)}
            onMouseLeave={() => setIsHovered(false)}
        >
            {/* Show raw content during streaming */}
            {showRawContent && rawContent ? (
                <div style={{
                    position: 'relative',
                    backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                    border: `1px solid ${isDarkMode ? '#303030' : '#e1e4e8'}`,
                    borderRadius: '6px',
                    padding: '16px',
                    margin: '16px 0'
                }}>
                    <div style={{
                        fontSize: '12px',
                        color: isDarkMode ? '#8b949e' : '#586069',
                        marginBottom: '8px',
                        fontWeight: 'bold'
                    }}>
                        {typeof spec === 'object' && spec?.type ? `${spec.type.charAt(0).toUpperCase() + spec.type.slice(1)} Specification` : 'Diagram Specification'}
                    </div>
                    <pre style={{
                        margin: 0,
                        color: isDarkMode ? '#e6e6e6' : '#24292e',
                        fontSize: '13px',
                        lineHeight: '1.45',
                        whiteSpace: 'pre-wrap',
                        wordBreak: 'break-word',
                        fontFamily: 'Monaco, Menlo, "Ubuntu Mono", monospace'
                    }}>{rawContent}</pre>
                </div>
            ) : null}

            {isD3Render ? (
                <>
                    {isSafari() && (
                        <div style={{
                            backgroundColor: isDarkMode ? '#2b2111' : '#fffbe6',
                            border: `1px solid ${isDarkMode ? '#d4b106' : '#d4b106'}`,
                            borderRadius: '4px',
                            padding: '12px',
                            margin: '8px 0',
                            fontSize: '13px',
                            color: isDarkMode ? '#faad14' : '#d46b08'
                        }}>
                            ⚠️ <strong>Safari Compatibility Notice:</strong> Diagrams may not render correctly in Safari.
                            For best results, please use Chrome, Edge, Firefox, or another modern browser.
                        </div>
                    )}
                    <div
                        ref={d3ContainerRef}
                        className={`d3-container ${plugin?.name ? `${plugin.name}-container` : ''}`}
                        style={{
                            width: plugin?.name === 'drawio-renderer' ? '100%' : (containerStyles.width || '100%'),
                            height: containerStyles.height || 'auto',
                            display: showRawContent ? 'none' : 'flex',
                            flexDirection: 'column',
                            // 'center' is only right for a child NARROWER than the
                            // container — for a responsive plugin it converts any
                            // width shortfall into symmetric wasted whitespace,
                            // which is what made under-sized charts read as
                            // "small, floating, centered". Responsive plugins
                            // stretch to fill; content-driven ones (which have a
                            // genuine intrinsic size) keep centering.
                            alignItems: plugin?.sizingConfig?.sizingStrategy === 'content-driven'
                                ? 'center' : 'stretch',
                            position: 'relative',
                            boxSizing: 'border-box',
                            // Apply remaining containerStyles (excluding width/height to avoid override)
                            overflow: containerStyles.overflow,
                            maxWidth: containerStyles.maxWidth,
                            minHeight: containerStyles.minHeight,
                            maxHeight: containerStyles.maxHeight
                        }}
                    />
                    {showDragHandle && (
                        <div
                            ref={dragHandleRef}
                            role="button"
                            aria-label="Copy as image, or drag to export"
                            title="Click to copy the diagram as an image (paste into Slack). Drag to export it into another application."
                            data-diagram-drag-handle="true"
                            style={{
                                position: 'absolute',
                                left: 8,
                                bottom: 8,
                                zIndex: 1000,
                                width: 28,
                                height: 28,
                                borderRadius: 6,
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'center',
                                fontSize: 15,
                                lineHeight: 1,
                                cursor: 'grab',
                                userSelect: 'none',
                                background: isDarkMode ? 'rgba(40, 40, 40, 0.92)' : 'rgba(255, 255, 255, 0.92)',
                                border: `1px solid ${isDarkMode ? '#555' : '#ccc'}`,
                                color: isDarkMode ? '#ddd' : '#333',
                                opacity: isHovered ? 1 : 0,
                                pointerEvents: isHovered ? 'auto' : 'none',
                                transition: 'opacity 0.2s'
                            }}
                        >🖼</div>
                    )}
                    {/* Error display for d3/plugin render path (mirrors vegaContainerRef branch) */}
                    {renderError && !isStreaming && isMarkdownBlockClosed && !hasSuccessfulRender && (
                        <pre style={{
                            padding: '16px',
                            margin: '8px',
                            backgroundColor: isDarkMode ? '#2a1215' : '#fff1f0',
                            border: `1px solid ${isDarkMode ? '#5c2223' : '#ffa39e'}`,
                            borderRadius: '4px',
                            color: isDarkMode ? '#ff4d4f' : '#cf1322',
                            whiteSpace: 'pre-wrap',
                            wordWrap: 'break-word',
                            maxHeight: '200px',
                            overflowY: 'auto',
                            fontSize: '14px',
                            lineHeight: '1.5',
                            fontFamily: 'monospace'
                        }}>
                            <strong>Error:</strong>
                            {errorDetails.map((line, i) => <div key={i}>{line}</div>)}
                        </pre>
                    )}
                </>
            ) : (
                <div
                    ref={vegaContainerRef}
                    id="vega-container"
                    className="vega-lite-container"
                    style={{
                        width: '100%',
                        minWidth: '100%',
                        maxWidth: '100%',
                        display: !isD3Render ? 'block' : 'none',
                        position: 'relative',
                        height: height || '100%'
                    }}
                >
                    {renderError && !isStreaming && isMarkdownBlockClosed && (
                        <pre style={{
                            padding: '16px',
                            margin: '8px',
                            backgroundColor: isDarkMode ? '#2a1215' : '#fff1f0',
                            border: `1px solid ${isDarkMode ? '#5c2223' : '#ffa39e'}`,
                            borderRadius: '4px',
                            color: isDarkMode ? '#ff4d4f' : '#cf1322',
                            whiteSpace: 'pre-wrap',
                            wordWrap: 'break-word',
                            maxHeight: '200px',
                            overflowY: 'auto',
                            fontSize: '14px',
                            lineHeight: '1.5',
                            fontFamily: 'monospace'
                        }}>
                            <strong>Error:</strong>
                            {errorDetails.map((line, i) => <div key={i}>{line}</div>)}
                        </pre>
                    )}
                </div>
            )}
            <Modal
                title="Visualization Source"
                open={isSourceModalVisible}
                onCancel={() => setIsSourceModalVisible(false)}
                footer={null}
                width={800}
            >
                <pre style={{
                    backgroundColor: isDarkMode ? '#1f1f1f' : '#f6f8fa',
                    padding: '16px',
                    borderRadius: '4px',
                    overflowX: 'auto',
                    overflowY: 'auto',
                    maxHeight: '60vh',
                    color: isDarkMode ? '#e6e6e6' : '#24292e',
                    margin: 0
                }}>
                    <code style={{
                        display: 'block',
                        whiteSpace: 'pre-wrap',
                        overflowX: 'auto',
                        overflowY: 'auto',
                        wordBreak: 'break-word',
                        wordWrap: 'break-word',
                        minWidth: '100%',
                        width: 'max-content'
                    }}>{typeof spec === 'string' ? spec : JSON.stringify(spec, null, 2)}</code>
                </pre>
            </Modal>
        </div>
    );
};
