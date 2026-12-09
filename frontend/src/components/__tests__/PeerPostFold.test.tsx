/**
 * @jest-environment jsdom
 *
 * Folded display of posts from other conversations (PeerPostFold.tsx) and
 * its wiring into the transcript (Conversation.tsx).
 *
 * Request of 2026-12-08: reports from child conversations were shown in
 * full, one after another, and read as user turns.  A run now shows one
 * line; opening it lists the posts, and each post opens on its own.
 *
 * The wiring tests are source-anchored: Conversation needs the whole
 * provider tree to mount.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';

import { PeerPostGroupHeader, PeerPostRow } from '../PeerPostFold';
import { peerPostRuns } from '../../utils/peerPostRuns';

const post = {
    fromChatId: 'c1', fromTitle: 'Test repair: composer', link: 'ziya://chat/c1',
    mode: 'context' as const, text: '# Report\n\nFive suites. BODY-MARKER',
};

describe('PeerPostRow', () => {
    it('is one line until opened: kind, source and first line, no body', () => {
        render(<PeerPostRow post={post} kind="report" onNavigate={() => undefined}
                            actions={<button>mute</button>} />);
        const row = screen.getByTestId('peer-post-row');
        expect(row).toHaveAttribute('data-open', 'false');
        expect(screen.getByTestId('peer-post-kind')).toHaveTextContent('report');
        expect(screen.getByText('Test repair: composer')).toBeInTheDocument();
        expect(screen.getByTestId('peer-post-preview')).toHaveTextContent('Report');
        expect(screen.queryByTestId('peer-post-body')).toBeNull();
        expect(row).not.toHaveTextContent('BODY-MARKER');
        expect(screen.queryByText('mute')).toBeNull();
    });

    it('opens to the text, through renderBody, with the message actions', () => {
        const renderBody = jest.fn((t: string) => <div data-testid="md">{t.toUpperCase()}</div>);
        render(<PeerPostRow post={post} kind="update" onNavigate={() => undefined}
                            actions={<button>mute</button>} renderBody={renderBody} />);
        fireEvent.click(screen.getByRole('button', { expanded: false }));
        expect(screen.getByTestId('peer-post-row')).toHaveAttribute('data-open', 'true');
        expect(renderBody).toHaveBeenCalledWith(post.text);
        expect(screen.getByTestId('md')).toHaveTextContent('FIVE SUITES. BODY-MARKER');
        expect(screen.getByText('mute')).toBeInTheDocument();
        expect(screen.queryByTestId('peer-post-preview')).toBeNull();
        // and closes again
        fireEvent.click(screen.getByRole('button', { expanded: true }));
        expect(screen.queryByTestId('peer-post-body')).toBeNull();
    });

    it('shows the plain text when no renderer is given', () => {
        render(<PeerPostRow post={post} kind="post" onNavigate={() => undefined} />);
        fireEvent.click(screen.getByRole('button', { expanded: false }));
        expect(screen.getByTestId('peer-post-body')).toHaveTextContent('BODY-MARKER');
    });

    it('the source link navigates and does not open the post', () => {
        const onNavigate = jest.fn();
        render(<PeerPostRow post={post} kind="report" onNavigate={onNavigate} />);
        fireEvent.click(screen.getByText('Test repair: composer'));
        expect(onNavigate).toHaveBeenCalledWith('c1');
        expect(screen.getByTestId('peer-post-row')).toHaveAttribute('data-open', 'false');
    });

    it('marks a submitted post and a muted one', () => {
        render(<PeerPostRow post={{ ...post, mode: 'submit' }} kind="post" muted
                            onNavigate={() => undefined} />);
        expect(screen.getByTestId('peer-post-kind')).toHaveTextContent('post · submitted');
        expect(screen.getByTestId('peer-post-row')).toHaveTextContent('(muted)');
    });
});

describe('PeerPostGroupHeader', () => {
    const msg = (id: string, from: string, text: string) => ({
        id, role: 'peer', content: text, timestamp: 0,
        peerPost: { ...post, fromChatId: from, text },
    } as any);
    const run = peerPostRuns(
        [msg('a', 'c1', 'x'.repeat(1500)), msg('b', 'c2', 'y'), msg('c', 'c1', 'z')],
        'self', () => 'child').runAt[0]!;

    it('says how many posts from how many conversations, and toggles', () => {
        const onToggle = jest.fn();
        const { rerender } = render(<PeerPostGroupHeader run={run} open={false} onToggle={onToggle} />);
        const head = screen.getByTestId('peer-post-group');
        expect(head).toHaveTextContent('3 posts from 2 child conversations');
        expect(head).toHaveTextContent('2 reports · 1 update · 1.5k chars');
        expect(head).toHaveAttribute('aria-expanded', 'false');
        fireEvent.click(head);
        fireEvent.keyDown(head, { key: 'Enter' });
        expect(onToggle).toHaveBeenCalledTimes(2);
        rerender(<PeerPostGroupHeader run={run} open onToggle={onToggle} />);
        expect(screen.getByTestId('peer-post-group')).toHaveAttribute('aria-expanded', 'true');
    });
});

describe('Conversation wiring', () => {
    const SRC = fs.readFileSync(path.join(__dirname, '..', 'Conversation.tsx'), 'utf8');
    const loop = SRC.slice(SRC.indexOf('{displayMessages?.map((msg, index) => {'));

    it('computes runs over the whole conversation, with spawn roles', () => {
        expect(SRC).toMatch(/const peerRuns = useMemo\(\(\) => \{/);
        expect(SRC).toMatch(/peerPostRuns\(currentMessages, currentConversationId,/);
        expect(SRC).toMatch(/id === parentId \? 'parent' : spawner\(id\) \? 'child' : 'peer'/);
    });

    it('puts the group line above the first displayed member of a run of two or more', () => {
        expect(loop).toMatch(/const peerGrouped = !!peerRun && peerRun\.indices\.length > 1;/);
        expect(loop).toMatch(/const prevShown = index > 0 \? actualIndex \+ \(isTopToBottom \? -1 : 1\) : -1;/);
        expect(loop).toMatch(/peerLeader && peerRun && \(\s*<PeerPostGroupHeader run=\{peerRun\} open=\{!peerFolded\}/);
        expect(loop).toMatch(/onToggle=\{\(\) => togglePeerRun\(peerRun\.key\)\}/);
    });

    it('hides the members of a folded run but keeps their message elements', () => {
        expect(loop).toMatch(/const peerFolded = peerGrouped && !expandedPeerRuns\.has\(peerRun!\.key\);/);
        expect(loop).toMatch(/style=\{peerFolded \? \{ display: 'none' \}/);
        expect(loop).toMatch(/peerFolded \? null : \(\s*<PeerPostRow/);
    });

    it('renders a foldable post as a row, before the notice branch', () => {
        const row = loop.indexOf("msg.role === 'peer' && msg.peerPost && peerRun ? (");
        const notice = loop.indexOf('<PeerPostNotice');
        expect(row).toBeGreaterThan(-1);
        expect(notice).toBeGreaterThan(row);
        const branch = loop.slice(row, notice);
        expect(branch).toMatch(/kind=\{peerRuns\.kindAt\[actualIndex\] \|\| 'post'\}/);
        expect(branch).toMatch(/<MessageActions message=\{msg\} actualIndex=\{actualIndex\}/);
        expect(branch).toMatch(/<LazyMarkdownRenderer markdown=\{text\}/);
        expect(branch).toMatch(/isRawMode \? <RawMarkdownView content=\{text\} \/>/);
    });

    it('does not apply the muted collapse to a folded post, which would blank its row', () => {
        expect(loop).toMatch(/const mutedCollapsed = !peerRun && !!msg\.muted/);
    });
});
