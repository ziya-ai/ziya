import { D3RenderPlugin } from '../../types/d3';
import { importWithRetry } from '../../utils/lazyWithRetry';

// Plugin metadata for registration (lightweight)
interface PluginMetadata {
  name: string;
  priority: number;
  loader: () => Promise<D3RenderPlugin>;
}

// Lazy-loadable plugin registry
const pluginMetadata: PluginMetadata[] = [
  {
    name: 'vega-renderer',
    priority: 9,
    loader: async () => (await import('./vegaPlugin')).vegaPlugin
  },
  {
    name: 'plotly-renderer',
    priority: 9,
    loader: async () => (await import('./plotlyPlugin')).plotlyPlugin
  },
  {
    name: 'force-directed',
    priority: 5,
    loader: async () => (await import('./forceDirectedPlugin')).forceDirectedPlugin
  },
  {
    name: 'chord-renderer',
    priority: 5,
    loader: async () => (await import('./chordPlugin')).chordPlugin
  },
  {
    name: 'network-diagram',
    priority: 1,
    loader: async () => (await import('./networkDiagram')).networkDiagramPlugin
  },
  {
    name: 'basic-chart',
    priority: 10,
    loader: async () => (await import('./basicChart')).basicChartPlugin
  },
  {
    name: 'mermaid-renderer',
    priority: 5,
    loader: async () => (await import('./mermaidPlugin')).mermaidPlugin
  },
  {
    name: 'graphviz-renderer',
    priority: 5,
    loader: async () => (await import('./graphvizPlugin')).graphvizPlugin
  },
  {
    name: 'vega-lite-renderer',
    priority: 8,
    loader: async () => (await import('./vegaLitePlugin')).vegaLitePlugin
  },
  {
    name: 'joint-renderer',
    priority: 6,
    loader: async () => (await import('./jointPlugin')).jointPlugin
  },
  {
    name: 'd2-renderer',
    priority: 6,
    loader: async () => (await import('./d2Plugin')).d2Plugin
  },
  {
    name: 'drawio-renderer',
    priority: 7,
    loader: async () => (await import('./drawioPlugin')).drawioPlugin
  },
  {
    name: 'packet-renderer',
    priority: 6,
    loader: async () => (await import('./packetPlugin')).packetPlugin
  },
  {
    name: 'music-renderer',
    priority: 6,
    loader: async () => (await import('./musicPlugin')).musicPlugin
  },
  {
    name: 'railroad-renderer',
    priority: 6,
    loader: async () => (await import('./railroadPlugin')).railroadPlugin
  },
  {
    name: 'wavedrom-renderer',
    priority: 6,
    loader: async () => (await import('./wavedromPlugin')).wavedromPlugin
  },
  {
    name: 'flamegraph-renderer',
    priority: 6,
    loader: async () => (await import('./flamegraphPlugin')).flamegraphPlugin
  },
  {
    name: 'timeline-renderer',
    priority: 6,
    loader: async () => (await import('./timelinePlugin')).timelinePlugin
  },
  {
    // Satellites, orbits, coverage and beams on a 3D globe (globe.gl/three.js,
    // satellite.js).  WebGL; the chunk is ~1.2 MB and loads on first use.
    name: 'orbit-renderer',
    priority: 6,
    loader: async () => (await import('./orbitPlugin')).orbitPlugin
  },
  {
    // Unlike every other entry here, this plugin renders SERVER-side: it POSTs
    // to /api/render-latex, which drives a local TeX installation, and mounts
    // the returned SVG (or PNG).  The dynamic chunk is therefore tiny -- no
    // LaTeX engine ships to the browser -- but the render is async and takes
    // 0.5-3s, so the plugin owns a spinner and an abortable request.
    name: 'latex-renderer',
    priority: 6,
    loader: async () => (await import('./latexPlugin')).latexPlugin
  }
];

// Cache for loaded plugins
const loadedPlugins = new Map<string, D3RenderPlugin>();

// Why a named plugin's chunk failed to load, keyed by plugin name.  Kept
// separate from loadedPlugins so a failure is reportable rather than merely an
// absent entry -- an absent entry is indistinguishable from "the plugin
// declined this spec" at the findPluginForSpec call site below.
const pluginLoadFailures = new Map<string, string>();

/** Reason the named plugin last failed to load, if it did. */
export function getPluginLoadFailure(name: string): string | undefined {
  return pluginLoadFailures.get(name);
}

/**
 * Dynamically load a plugin by name
 */
export async function loadPlugin(name: string): Promise<D3RenderPlugin | undefined> {
  // Return cached plugin if already loaded
  if (loadedPlugins.has(name)) {
    return loadedPlugins.get(name);
  }

  // Find and load the plugin
  const metadata = pluginMetadata.find(p => p.name === name);
  if (!metadata) {
    console.warn(`Plugin ${name} not found in registry`);
    return undefined;
  }

  try {
    // Route the chunk import through the same stale-build recovery every
    // other lazy import in the app uses (index.tsx, App.tsx, ChatContext).
    // This was the one dynamic-import site that opted out: after a rebuild
    // the content-hashed chunk this loader names is gone, the fetch 404s as
    // a ChunkLoadError, and webpack marks the chunk dead in its JSONP
    // registry so no later attempt re-requests it -- which surfaced as
    // "no compatible plugin found", blaming the diagram definition.
    const plugin = await importWithRetry(() => metadata.loader());
    if (!plugin) {
      // The module resolved but its named export was undefined (circular
      // import, or a renamed export).  Caching that poisons the entry for the
      // rest of the session: the cache is probed with has(), not a truthiness
      // test, so every later call short-circuits to undefined and the diagram
      // stays unrenderable until a full page reload.  It was also silent.
      const why = 'module loaded but its plugin export was undefined';
      console.error(`Failed to load plugin ${name}: ${why}`);
      pluginLoadFailures.set(name, why);
      return undefined;
    }
    pluginLoadFailures.delete(name);
    loadedPlugins.set(name, plugin);
    return plugin;
  } catch (error: any) {
    console.error(`Failed to load plugin ${name}:`, error);
    pluginLoadFailures.set(name, error?.message || String(error));
    return undefined;
  }
}

/**
 * Get all available plugin metadata (without loading them)
 */
export function getAvailablePlugins(): Array<{ name: string; priority: number }> {
  return pluginMetadata.map(({ name, priority }) => ({ name, priority }));
}

/**
 * Load all plugins (for compatibility with old code)
 * WARNING: This defeats lazy loading - use sparingly
 */
export async function loadAllPlugins(): Promise<D3RenderPlugin[]> {
  const plugins = await Promise.all(
    pluginMetadata.map(async ({ name }) => await loadPlugin(name))
  );
  return plugins.filter((p): p is D3RenderPlugin => p !== undefined);
}

// For backward compatibility - but this defeats lazy loading!
// TODO: Remove this and update all callers to use loadPlugin() instead
const pluginRegistry: D3RenderPlugin[] = [];

pluginRegistry.forEach(plugin => {
  if (!plugin.name) {
    throw new Error('Plugin missing required name property');
  }
  if (typeof plugin.priority !== 'number') {
    throw new Error(`Plugin ${plugin.name} missing required priority number`);
  }
  if (typeof plugin.canHandle !== 'function') {
    throw new Error(`Plugin ${plugin.name} missing required canHandle function`);
  }
  if (typeof plugin.render !== 'function') {
    throw new Error(`Plugin ${plugin.name} missing required render function`);
  }
});

// Export empty array - plugins should be loaded dynamically now
export const d3RenderPlugins = Object.freeze(pluginRegistry);

/**
 * Get plugin by name (lazy loads if needed)
 */
export const getPluginByName = async (name: string): Promise<D3RenderPlugin | undefined> => {
  return await loadPlugin(name);
};

/**
 * Find and load the best plugin for a given spec
 */
 export async function findPluginForSpec(
   spec: any,
   diagnostics?: { loadFailures: string[] },
 ): Promise<D3RenderPlugin | undefined> {
  // Sort metadata by priority
  const sortedMetadata = [...pluginMetadata].sort((a, b) => b.priority - a.priority);

  // Try each plugin in priority order
  for (const metadata of sortedMetadata) {
    const plugin = await loadPlugin(metadata.name);
     if (!plugin) {
       // A plugin whose chunk failed to import is indistinguishable from one
       // that declined the spec once this returns undefined, and the caller
       // then blames the definition.  Report the load failure instead.
       diagnostics?.loadFailures.push(
         `${metadata.name}: ${pluginLoadFailures.get(metadata.name) || 'chunk did not load'}`,
       );
       continue;
     }
    // canHandle runs against EVERY spec, not only the ones it accepts:
    // the walk routes a vega-lite spec through basic-chart, vega and
    // plotly first. An unguarded throw rejected the whole search,
    // losing a render on behalf of a plugin that was never the right
    // one -- and in D3Renderer that rejection latched the
    // plugin-loading flag on permanently, wedging the component for
    // the rest of the page's life.
    let accepts = false;
    try {
      accepts = plugin.canHandle(spec);
    } catch (e) {
      console.error(`Plugin ${metadata.name} canHandle threw; skipping:`, e);
      continue;
    }
    if (accepts) {
      console.debug(`Selected plugin ${plugin.name} for spec`);
      return plugin;
    }
  }

  console.warn('No plugin found for spec:', spec);
  return undefined;
}

/**
 * Preload specific plugins (useful for anticipated renders)
 */
export async function preloadPlugins(names: string[]): Promise<void> {
  await Promise.all(names.map(name => loadPlugin(name)));
}

/**
 * Clear plugin cache (useful for development/testing)
 */
export function clearPluginCache(): void {
  loadedPlugins.clear();
}
