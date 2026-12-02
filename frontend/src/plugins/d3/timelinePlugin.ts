/**
 * D3 render plugin for timelines (`type: 'timeline'`).
 *
 * Layout and SVG generation live in utils/d3Plugins/timelinePlugin.  The engine
 * takes d3 as an argument (this project's jest cannot parse d3's ESM build), so
 * this wrapper is the only thing connecting D3Renderer's resolved d3 to it.  It
 * also mounts the SVG and owns the error card, the same split as the railroad
 * and packet plugins.  The engine draws the title inside the SVG, so no HTML
 * heading is added here.
 */
import { D3RenderPlugin } from '../../types/d3';
import { addDiagramActions, diagramSourceText } from './diagramActions';
import {
    renderTimelineSvg,
    lenientJsonParse,
    type TimelineD3,
} from '../../utils/d3Plugins/timelinePlugin';
import {
    extractDefinition,
    isStreamingIncomplete,
} from '../../utils/d3Plugins/specEnvelope';
import { RENDERER_ENVELOPE_KEYS } from '../../utils/pluginDimensions';

/** Shared by the streaming guard in render() and isDefinitionComplete. */
const timelineDefinitionComplete = (definition: string): boolean =>
    lenientJsonParse(definition) !== undefined;

const escapeHtml = (s: string) => s
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/**
 * The timeline document: the `definition` of an envelope, or a direct spec
 * minus the keys D3Renderer adds (the engine rejects unknown keys).
 */
function timelineBody(rawSpec: any): any {
    const def = extractDefinition(rawSpec);
    if (def !== rawSpec || !def || typeof def !== 'object' || Array.isArray(def)) return def;
    const body: Record<string, any> = { ...def };
    for (const k of RENDERER_ENVELOPE_KEYS) delete body[k];
    return body;
}

function renderError(container: HTMLElement, message: string, rawSpec: any,
                     isDarkMode: boolean): void {
    const def = extractDefinition(rawSpec);
    const specStr = typeof def === 'string' ? def : JSON.stringify(def, null, 2);

    container.innerHTML = `
    <div style="
      padding: 16px;
      margin: 8px;
      background: ${isDarkMode ? '#2a1215' : '#fff1f0'};
      border: 1px solid ${isDarkMode ? '#5c2223' : '#ffa39e'};
      border-radius: 4px;
      color: ${isDarkMode ? '#ff4d4f' : '#cf1322'};
      font-family: monospace;
      font-size: 14px;
      line-height: 1.5;
    ">
      <strong>Timeline error:</strong> ${escapeHtml(message)}
      <details style="margin-top: 8px; cursor: pointer;">
        <summary style="font-weight: bold;">Show Definition</summary>
        <pre style="
          max-height: 400px;
          overflow: auto;
          background: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};
          padding: 12px;
          border-radius: 4px;
          margin: 8px 0 0 0;
          word-break: break-word;
          white-space: pre-wrap;
          color: ${isDarkMode ? '#e0e0e0' : '#24292e'};
        "><code>${escapeHtml(specStr || '(empty)')}</code></pre>
      </details>
    </div>
  `;
    // setAttribute, not template interpolation: the message embeds
    // model-authored keys and escapeHtml does not escape quotes.  The marker
    // lets the headless harness fail fast with this message.
    const card = container.firstElementChild;
    if (card) card.setAttribute('data-diagram-error', message);
}

function render(container: HTMLElement, d3: any, rawSpec: any,
                isDarkMode: boolean): void {
    // Mid-stream the body is truncated; wait for the next chunk rather than
    // flashing an error card.  A body that parses but is invalid still errors.
    if (isStreamingIncomplete(rawSpec, timelineDefinitionComplete)) return;

    let result;
    try {
        result = renderTimelineSvg(timelineBody(rawSpec), isDarkMode, d3 as TimelineD3);
    } catch (e: any) {
        renderError(container, e?.message || String(e), rawSpec, isDarkMode);
        return;
    }

    container.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.style.overflowX = 'auto';
    const holder = document.createElement('div');
    holder.innerHTML = result.svg;
    const svg = holder.firstElementChild as SVGElement | null;
    if (svg) {
        (svg as any).style.display = 'block';
        (svg as any).style.maxWidth = '100%';
        (svg as any).style.height = 'auto';
        wrap.appendChild(svg);
    }
    container.appendChild(wrap);
    addDiagramActions(container, {
        view: wrap,
        source: diagramSourceText(rawSpec),
        title: result.title || 'Timeline',
        filenameBase: 'timeline',
        isDarkMode,
    });
}

export const timelinePlugin: D3RenderPlugin = {
    name: 'timeline-renderer',
    priority: 6,
    // The spec's width is the timeline's own; D3Renderer must not inject
    // width/height into a direct spec.
    ownsSpecDimensions: true,
    sizingConfig: {
        sizingStrategy: 'content-driven',
        needsDynamicHeight: true,
        needsOverflowVisible: true,
        observeResize: false,
        containerStyles: {
            width: '100%',
            height: 'auto',
            minHeight: 'unset',
            overflow: 'visible',
        },
    },
    canHandle: (spec: any): boolean =>
        !!spec && typeof spec === 'object' && !Array.isArray(spec) && spec.type === 'timeline',
    isDefinitionComplete: timelineDefinitionComplete,
    render,
};
