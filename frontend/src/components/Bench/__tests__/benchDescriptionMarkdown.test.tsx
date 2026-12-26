/**
 * @jest-environment jsdom
 *
 * The drawer's description is handed to the chat's markdown renderer, not
 * printed as text.  The renderer itself is mocked (it needs the app's
 * providers and `marked`, which jest cannot load); what is asserted is the
 * seam: the description reaches it, with Apply off, and the drawer survives
 * a renderer that throws by showing the plain text.
 */
let mockBoom = false;
jest.mock('../../MarkdownRenderer', () => {
    const React = require('react');
    return {
        __esModule: true,
        default: ({ markdown, enableCodeApply }: { markdown: string; enableCodeApply: boolean }) => {
            if (mockBoom) throw new Error('renderer failed');
            return React.createElement('div', { 'data-testid': 'md', 'data-apply': String(enableCodeApply) }, markdown);
        },
    };
});

import React from 'react';
import { render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { CapabilityDetail } from '../CapabilityDetail';
import { mk } from '../benchTestUtils';

const TEXT = 'Reads **Jira**.\n\n- search\n- transition';
const jira = mk('mcp:jira', { provenance: 'user' });
const withText = async () => ({ key: 'mcp:jira', kind: 'mcp' as const, name: 'jira', description: TEXT,
                                connected: true, tools: ['mcp_a'] });
const noText = async () => ({ key: 'mcp:jira', kind: 'mcp' as const, name: 'jira', description: '',
                              connected: true, tools: ['mcp_a'] });

beforeEach(() => { mockBoom = false; });

it('an MCP server description goes through the markdown renderer, with Apply off', async () => {
    render(<CapabilityDetail item={jira} detail={withText} onClose={() => {}} />);
    const md = await screen.findByTestId('md');
    expect(md.textContent).toBe(TEXT);                               // the whole text, unaltered
    expect(md).toHaveAttribute('data-apply', 'false');
    expect(within(screen.getByTestId('detail-description')).getByTestId('md')).toBe(md);
});

it('a renderer that throws leaves the plain text and the rest of the drawer', async () => {
    mockBoom = true;
    const err = jest.spyOn(console, 'error').mockImplementation(() => {});
    try {
        render(<CapabilityDetail item={jira} detail={withText} onClose={() => {}} />);
        await screen.findByTestId('detail-tools');
        // Wait for the lazy renderer to have been tried (and to have thrown).
        await new Promise(r => setTimeout(r, 50));
        expect(screen.queryByTestId('md')).toBeNull();
        expect(screen.getByTestId('detail-description').textContent).toBe(TEXT);
        expect(screen.getByTestId('detail-tools')).toBeInTheDocument();
    } finally {
        err.mockRestore();
    }
});

it('no description, no description block', async () => {
    render(<CapabilityDetail item={jira} detail={noText} onClose={() => {}} />);
    await screen.findByTestId('detail-tools');
    expect(screen.queryByTestId('detail-description')).toBeNull();
    expect(screen.queryByTestId('md')).toBeNull();
});
