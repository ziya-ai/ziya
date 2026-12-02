/**
 * @jest-environment jsdom
 *
 * PeerPostNotice: the supervisor's outage notice carries an action, shown as
 * a "Check and resume" button that posts to the resume-outage route and
 * shows the server's answer (design/spawn-supervisor.md, "Outages").
 */
import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';

import PeerPostNotice from '../PeerPostNotice';

const base = {
    fromChatId: 'root-1', fromTitle: 'Ziya supervisor', link: 'ziya://chat/root-1',
    mode: 'context' as const, text: 'The credentials have expired.',
};
const withAction = { ...base, action: { kind: 'resume_outage' as const, rootId: 'root-1' } };

function answer(body: any, ok = true, status = 200) {
    (global as any).fetch = jest.fn().mockResolvedValue({ ok, status, json: async () => body });
}

afterEach(() => { delete (global as any).fetch; });

describe('PeerPostNotice', () => {
    test('a notice without an action has no button', () => {
        render(<PeerPostNotice post={base} onNavigate={() => undefined} />);
        expect(screen.getByTestId('peer-post')).toHaveTextContent('The credentials have expired.');
        expect(screen.queryByTestId('peer-post-resume-outage')).toBeNull();
    });

    test('the button posts to the tree and shows that the conversations were restarted', async () => {
        answer({ verified: true, resumed: ['a', 'b'], waiting: 0, message: 'Credentials verified. 2 restarted.' });
        render(<PeerPostNotice post={withAction} onNavigate={() => undefined} />);
        fireEvent.click(screen.getByRole('button', { name: /check and resume/i }));
        const result = await screen.findByTestId('peer-post-resume-result');
        expect(result).toHaveTextContent('Credentials verified. 2 restarted.');
        expect(result).toHaveAttribute('data-ok', 'true');
        expect((global as any).fetch).toHaveBeenCalledWith(
            '/api/v1/chats/root-1/supervisor/resume-outage', { method: 'POST' });
    });

    test('still expired: the answer is shown as a refusal', async () => {
        answer({ verified: false, resumed: [], waiting: 2, message: 'The credentials are still not valid.' });
        render(<PeerPostNotice post={withAction} onNavigate={() => undefined} />);
        fireEvent.click(screen.getByRole('button', { name: /check and resume/i }));
        const result = await screen.findByTestId('peer-post-resume-result');
        expect(result).toHaveTextContent('still not valid');
        expect(result).toHaveAttribute('data-ok', 'false');
    });

    test('a tree that has closed: the reason the server gives is shown', async () => {
        answer({ detail: 'That conversation is not in a supervised tree.' }, false, 404);
        render(<PeerPostNotice post={withAction} onNavigate={() => undefined} />);
        fireEvent.click(screen.getByRole('button', { name: /check and resume/i }));
        await waitFor(() => expect(screen.getByTestId('peer-post-resume-result'))
            .toHaveTextContent('not in a supervised tree'));
    });
});
