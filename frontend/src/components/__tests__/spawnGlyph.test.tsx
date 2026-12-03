/**
 * @jest-environment jsdom
 *
 * A conversation the model started with chat_spawn has its own sidebar
 * glyph.  Before this, a spawned child showed ⛓ when it was handoff-style
 * and the fork glyph when it was fork-style, so a spawned child of a large
 * parent read as a handoff continuation.
 *
 * DIRECTION: against the unpatched code SpawnGlyph does not exist (import
 * fails) and MUIChatHistory has no isSpawnedChild / rowIsSpawned.
 */
import * as fs from 'fs';
import * as path from 'path';
import React from 'react';
import { render } from '@testing-library/react';
import SpawnGlyph from '../SpawnGlyph';
import ForkGlyph from '../ForkGlyph';

describe('SpawnGlyph', () => {
    it('renders an inline SVG that inherits text colour', () => {
        const { getByTestId } = render(<SpawnGlyph />);
        const el = getByTestId('spawn-glyph');
        const svg = el.querySelector('svg');
        expect(svg).not.toBeNull();
        expect(svg!.getAttribute('stroke')).toBe('currentColor');
        expect(el.getAttribute('title')).toMatch(/started by the model/i);
    });

    it('is not the fork glyph or the chain', () => {
        const spawn = render(<SpawnGlyph />).getByTestId('spawn-glyph');
        const fork = render(<ForkGlyph />).getByTestId('fork-glyph');
        expect(spawn.querySelectorAll('circle')).toHaveLength(0);
        expect(spawn.innerHTML).not.toBe(fork.innerHTML);
        expect(spawn.textContent).not.toContain('⛓');
    });

    it('accepts a custom tooltip', () => {
        const { getByTestId } = render(<SpawnGlyph title="custom" />);
        expect(getByTestId('spawn-glyph').getAttribute('title')).toBe('custom');
    });
});

describe('seam: MUIChatHistory marks spawned rows', () => {
    const src = fs.readFileSync(path.join(__dirname, '../MUIChatHistory.tsx'), 'utf8');

    it('imports SpawnGlyph', () => {
        expect(src).toMatch(/import SpawnGlyph from '\.\/SpawnGlyph';/);
    });

    it('derives rowIsSpawned from direct creation, not inherited parentage', () => {
        expect(src).toMatch(/import \{[^}]*isDirectSpawn[^}]*\} from '\.\.\/utils\/lineage';/);
        expect(src).toContain('const rowIsSpawned = !isFolder && isDirectSpawn(node.conversation);');
        expect(src).toMatch(/isSpawnedChild=\{rowIsSpawned\}/);
    });

    it('spawn glyph is decided before DNA and the fork glyph, in the same leading slot', () => {
        const spawn = src.indexOf(') : isSpawnedChild ? (');
        const chain = src.indexOf(') : isHandoffContinuation ? (');
        const fork = src.indexOf(') : isForkChild ? (');
        const chatIcon = src.indexOf('<ChatIcon sx=');
        expect(spawn).toBeGreaterThan(-1);
        expect(chain).toBeGreaterThan(spawn);
        expect(fork).toBeGreaterThan(chain);
        expect(chatIcon).toBeGreaterThan(fork);
        expect(src.slice(spawn, chain)).toContain('<SpawnGlyph');
    });
});
