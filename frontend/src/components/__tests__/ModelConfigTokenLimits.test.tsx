/** @jest-environment jsdom */
import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';

jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ProjectContext', () => ({ useProject: () => ({ currentProject: null }) }));
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => ({ currentConversationId: 'c' }) }));
jest.mock('../../context/ChatContext', () => ({ useChatContext: () => ({ folders: [] }) }));
jest.mock('../../hooks/useResolvedModelPin', () => ({ useResolvedModelPin: () => ({ pin: null, folderId: null }) }));
jest.mock('../../hooks/useResearchMode', () => ({ useResearchMode: () => ({ saved: {}, armed: false }) }));
jest.mock('../UsageCostModal', () => ({ __esModule: true, default: () => null }));
jest.mock('../ResearchSettingsSection', () => ({ ResearchSettingsSection: () => null }));

import { ModelConfigButton } from '../ModelConfigButton';

const settings = {
    temperature: 0.3, top_k: 15, max_input_tokens: 1000000,
    max_output_tokens: 32000, thinking_mode: true,
};
const capabilities = {
    token_limit: 1000000, max_input_tokens: 1000000, max_output_tokens: 32000,
    max_input_tokens_range: { min: 1, max: 1000000, default: 1000000 },
    max_output_tokens_range: { min: 1, max: 128000, default: 32000 },
};
const response = (data: unknown) => ({ ok: true, json: async () => data });

it.each([false, true])('preserves output budget and applies a slider edit: %s', async (edit) => {
    let saved: any = null;
    const originalFetch = global.fetch;
    const media = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        writable: true,
        value: jest.fn(() => ({
            matches: false, addListener: jest.fn(), removeListener: jest.fn(),
            addEventListener: jest.fn(), removeEventListener: jest.fn(),
        })),
    });
    let finish!: (value: unknown) => void;
    const pending = new Promise(resolve => { finish = resolve; });
    const fetcher = jest.fn(async (url: string, init?: RequestInit) => {
        if (url === '/api/model-settings') {
            saved = JSON.parse(String(init?.body));
            return response({});
        }
        if (url.startsWith('/api/model-capabilities')) return pending;
        if (url === '/api/current-model') return response({
            model_id: 'opus5.5', endpoint: 'bedrock', region: 'us-east-1', token_limit: 1000000, settings: saved || settings,
        });
        if (url.startsWith('/api/available-models')) return response([{ id: 'opus5.5', name: 'opus5.5' }]);
        if (url === '/api/endpoints') return response({ endpoints: [] });
        throw new Error(`Unexpected request: ${url}`);
    });
    global.fetch = fetcher as any;
    try {
        render(<ModelConfigButton modelId="opus5.5" />);
        await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/current-model'));
        fireEvent.click(screen.getByTitle(/Model configuration/));
        const dialog = await screen.findByRole('dialog');
        await waitFor(() => expect(fetcher.mock.calls.some(([url]) => url.startsWith('/api/model-capabilities'))).toBe(true));
        expect(within(dialog).getByRole('button', { name: 'Apply', exact: true })).toBeDisabled();
        expect(dialog).not.toHaveTextContent('4,096');
        await act(async () => { finish(response(capabilities)); });
        await waitFor(() => expect(dialog).toHaveTextContent('Current: 1,000,000 tokens'));
        expect(dialog).toHaveTextContent('Current: 32,000');
        expect(dialog).toHaveTextContent('Maximum: 128,000 tokens');
        expect(within(dialog).getByRole('button', { name: 'Apply', exact: true })).toBeEnabled();
        expect(fetcher.mock.calls.some(([url]) => url === '/api/model-settings')).toBe(false);
        const outputItem = within(dialog).getByText('Max Output Tokens').closest('.ant-form-item')!;
        const slider = within(outputItem as HTMLElement).getByRole('slider');
        expect(slider).toHaveAttribute('aria-valuenow', '32000');
        if (edit) {
            fireEvent.keyDown(slider, { key: 'ArrowRight', keyCode: 39 });
            expect(slider).toHaveAttribute('aria-valuenow', '33000');
            expect(outputItem).toHaveTextContent('Current: 33,000');
        }
        fireEvent.click(within(dialog).getByRole('button', { name: 'Apply', exact: true }));
        await waitFor(() => expect(saved?.max_output_tokens).toBe(edit ? 33000 : 32000));
        expect(saved.max_input_tokens).toBe(1000000);
    } finally {
        global.fetch = originalFetch;
        if (media) {
            Object.defineProperty(window, 'matchMedia', media);
        } else {
            Reflect.deleteProperty(window, 'matchMedia');
        }
    }
});
