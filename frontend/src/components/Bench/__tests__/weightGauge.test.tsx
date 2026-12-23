/**
 * @jest-environment jsdom
 *
 * The weight bar reads in lane order: environment, on hand | within reach.
 * The sent part is always to scale and never gets less than MIN_SENT_SHARE of
 * the bar; within reach is hollow, and torn when it does not fit to scale.
 */
import React from 'react';
import { render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { WeightGauge, MIN_SENT_SHARE } from '../WeightGauge';
import { BenchPanel, BenchPanelModel } from '../BenchPanel';
import { mk } from '../benchTestUtils';

const items = () => [
    { ...mk('skill:Concise', { project: 'always', def: 'off' }), tokens: 10 },
    { ...mk('mcp:jira', { provenance: 'user' }), tokens: 30 },
    mk('skill:Review'),                                   // default ondemand: within reach
    mk('mcp:shell', { tier: 'environment' }),
];
const width = (id: string) => parseFloat(screen.getByTestId(id).style.width);

describe('WeightGauge', () => {
    it('nothing within reach: the sent part is the whole bar and no hollow part is drawn', () => {
        render(<WeightGauge items={items()} weight={{ always: 40, ondemand: 0, environment: 10 }} />);
        expect(width('weight-sent')).toBeCloseTo(100);
        expect(screen.queryByTestId('weight-reach')).toBeNull();
        expect(screen.queryByTestId('weight-reach-label')).toBeNull();
        expect(screen.getByTestId('weight-gauge')).toHaveTextContent('Sent every turn · 50');
    });

    it('within reach that fits is drawn to the same scale, untorn', () => {
        // sent 50, reach 10: 83.33% / 16.67%
        render(<WeightGauge items={items()} weight={{ always: 40, ondemand: 10, environment: 10 }} />);
        expect(width('weight-sent')).toBeCloseTo(83.33, 1);
        expect(width('weight-reach')).toBeCloseTo(16.67, 1);
        expect(screen.queryByTestId('weight-reach-tear')).toBeNull();
        expect(screen.queryByTestId('weight-not-to-scale')).toBeNull();
        expect(screen.getByTestId('weight-reach-label')).toHaveTextContent('Within reach 10');
        expect(screen.getByTestId('weight-reach-label')).toHaveTextContent('1 item · not sent until loaded');
    });

    it('within reach too large for the remainder is torn; the sent part keeps its floor', () => {
        // sent 50, reach 950: natural share 5%, floored to MIN_SENT_SHARE
        render(<WeightGauge items={items()} weight={{ always: 40, ondemand: 950, environment: 10 }} />);
        expect(width('weight-sent')).toBeCloseTo(100 * MIN_SENT_SHARE);
        expect(width('weight-reach')).toBeCloseTo(100 * (1 - MIN_SENT_SHARE));
        expect(screen.getByTestId('weight-reach-tear')).toBeInTheDocument();
        expect(screen.getByTestId('weight-reach-label')).toHaveTextContent('Within reach 950 ⌇ not to scale');
    });

    it('segments inside the sent part are shares of what is sent, one per on-hand item', () => {
        render(<WeightGauge items={items()} weight={{ always: 40, ondemand: 950, environment: 10 }} />);
        const sent = within(screen.getByTestId('weight-sent'));
        expect(parseFloat(sent.getByTestId('weight-env').style.width)).toBeCloseTo(20);
        expect(parseFloat(sent.getByTestId('weight-seg-skill:Concise').style.width)).toBeCloseTo(20);
        expect(parseFloat(sent.getByTestId('weight-seg-mcp:jira').style.width)).toBeCloseTo(60);
        // A within-reach item gets no segment of its own anywhere in the gauge.
        expect(screen.queryByTestId('weight-seg-skill:Review')).toBeNull();
    });

    it('the key names the two colours with their on-hand totals', () => {
        render(<WeightGauge items={items()} weight={{ always: 40, ondemand: 0, environment: 10 }} />);
        const key = screen.getByTestId('weight-key');
        expect(key).toHaveTextContent('skills 10');
        expect(key).toHaveTextContent('MCP 30');
        expect(screen.getByTestId('weight-gauge')).toHaveTextContent('Environment10 · fixed');
    });

    it('a kind with nothing on hand is left out of the key', () => {
        render(<WeightGauge items={[{ ...mk('mcp:jira'), tokens: 30 }]}
                            weight={{ always: 30, ondemand: 0, environment: 0 }} />);
        expect(screen.getByTestId('weight-key')).toHaveTextContent('MCP 30');
        expect(screen.getByTestId('weight-key')).not.toHaveTextContent('skills');
    });

    it('nothing sent at all: no tear, no division by zero', () => {
        render(<WeightGauge items={[mk('skill:Review')]} weight={{ always: 0, ondemand: 10, environment: 0 }} />);
        expect(width('weight-sent')).toBeCloseTo(0);
        expect(width('weight-reach')).toBeCloseTo(100);
        expect(screen.queryByTestId('weight-reach-tear')).toBeNull();
    });

    it('seam: BenchPanel hands its ondemand weight to the gauge', () => {
        const model: BenchPanelModel = {
            ready: true, error: null, items: items(), dropped: [],
            weight: { always: 40, ondemand: 950, environment: 10 },
            deltas: { conversation: 0, project: 1, user: 0 },
            lenses: ['project', 'user'], lens: 'project',
            setLens: jest.fn(), place: jest.fn(async () => {}),
        };
        render(<BenchPanel bench={model} />);
        const gauge = within(screen.getByTestId('weight-gauge'));
        expect(gauge.getByTestId('weight-reach-tear')).toBeInTheDocument();
        expect(gauge.getByTestId('weight-reach-label')).toHaveTextContent('Within reach 950');
    });
});
