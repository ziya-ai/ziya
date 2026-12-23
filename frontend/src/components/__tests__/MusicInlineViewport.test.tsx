/**
 * @jest-environment jsdom
 *
 * Inline `music:` codespan: the drawn notation must lie inside the SVG's
 * visible area.
 *
 * The bug this pins: the inline staff was drawn into a fixed 60px-tall SVG,
 * but VexFlow's System places the stave at y=10 and a Stave reserves four
 * line-spaces (40px) of headroom, so the five staff lines sat at y=50..90.
 * Only the top line was inside the viewport; every notehead of the
 * documented example `music: C4/q, E4/q, G4/q, C5/h` was cropped away and the
 * chat showed one stray line.  The existing lifecycle tests could not see it:
 * they only check that an <svg> with some <path> exists, which a cropped
 * staff satisfies.  This test compares geometry to the viewBox instead.
 */

jest.mock('marked', () => {
    const marked = (s: string) => s;
    Object.assign(marked, {
        parse: (s: string) => s,
        setOptions: () => {},
        use: () => {},
        walkTokens: () => {},
        parseInline: (s: string) => s,
    });
    return { marked, Tokens: {} };
});
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));

import React from 'react';
import { render, waitFor } from '@testing-library/react';
import { MusicInlineRenderer } from '../MarkdownRenderer';

/** The visible vertical range of the SVG: its viewBox, else 0..height. */
const visibleYRange = (svg: SVGSVGElement): [number, number] => {
    const vb = svg.getAttribute('viewBox');
    if (vb) {
        const [, minY, , h] = vb.trim().split(/[\s,]+/).map(Number);
        return [minY, minY + h];
    }
    return [0, Number(svg.getAttribute('height'))];
};

/** Every y coordinate the notation was drawn at: path vertices and glyph anchors. */
const drawnYs = (svg: SVGSVGElement): number[] => {
    const ys: number[] = [];
    svg.querySelectorAll('path').forEach((p) => {
        const nums = (p.getAttribute('d') || '').match(/-?\d+(?:\.\d+)?/g) || [];
        for (let i = 1; i < nums.length; i += 2) ys.push(Number(nums[i]));
    });
    svg.querySelectorAll('text').forEach((t) => {
        const y = t.getAttribute('y');
        if (y !== null && y !== '') ys.push(Number(y));
    });
    return ys.filter(Number.isFinite);
};

const drawSvg = async (dsl: string): Promise<SVGSVGElement> => {
    const { container } = render(<MusicInlineRenderer dsl={dsl} isDarkMode={false} />);
    let svg: SVGSVGElement | null = null;
    await waitFor(() => {
        svg = container.querySelector('.music-inline svg');
        expect(svg).not.toBeNull();
        expect(container.querySelector('.music-inline-fallback')).toBeNull();
    });
    return svg!;
};

describe('inline music: notation fits its viewport', () => {
    // The documented skill example and the phrase from the rendering sweep,
    // plus the extremes the guard allows (ledger lines above and below).
    it.each([
        'C4/q, D4/q, E4/q, F4/q',
        'C4/q, E4/q, G4/q, C5/h',
        'A3/q, C6/q',
        'eb5/8, F#4/8, Bb4/q',
    ])('every drawn coordinate of "%s" is inside the viewBox', async (dsl) => {
        const svg = await drawSvg(dsl);
        const [lo, hi] = visibleYRange(svg);
        const ys = drawnYs(svg);
        // Positive control: the staff and notes were actually drawn.
        expect(ys.length).toBeGreaterThan(10);
        const outside = ys.filter((y) => y < lo || y > hi);
        expect({ range: [lo, hi], outside }).toEqual({ range: [lo, hi], outside: [] });
    });

    it('draws all five staff lines inside the viewport', async () => {
        const svg = await drawSvg('C4/q, E4/q, G4/q, C5/h');
        const [lo, hi] = visibleYRange(svg);
        // Stave lines are horizontal paths "M x y L x2 y" with equal y.
        const lineYs = new Set<number>();
        svg.querySelectorAll('path').forEach((p) => {
            const m = /^M\s*(-?[\d.]+)[\s,]+(-?[\d.]+)\s*L\s*(-?[\d.]+)[\s,]+(-?[\d.]+)\s*$/
                .exec((p.getAttribute('d') || '').trim());
            if (m && m[2] === m[4] && Number(m[3]) - Number(m[1]) > 50) lineYs.add(Number(m[2]));
        });
        const visible = Array.from(lineYs).filter((y) => y >= lo && y <= hi);
        expect(visible.length).toBeGreaterThanOrEqual(5);
    });

    it('draws a clef so the pitches can be read', async () => {
        const svg = await drawSvg('C4/q, E4/q, G4/q, C5/h');
        expect(svg.querySelector('.vf-clef')).not.toBeNull();
    });
});
