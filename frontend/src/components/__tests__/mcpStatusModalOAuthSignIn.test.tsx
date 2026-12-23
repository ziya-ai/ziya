/**
 * @jest-environment jsdom
 *
 * A remote server waiting on an OAuth sign-in shows its startup_failure in
 * the Logs tab with a Sign in button.  Clicking it starts the sign-in
 * (POST /api/mcp/oauth/sign-in) and sends the pre-opened tab to the
 * authorization URL the backend returned.  Before this the GUI rendered
 * only preflight_failure, so every startup_failure was invisible.
 */
import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

jest.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}));
jest.mock('../MCPRegistryModal', () => () => null);
jest.mock('../MarkdownRenderer', () => () => null);

import MCPStatusModal from '../MCPStatusModal';

const SERVER = 'oauth-server';
const AUTH_URL = 'https://auth.example.com/authorize?state=abc';

function installFetchMock(calls: Array<[string, any]>) {
  (global as any).fetch = jest.fn(async (url: string, init?: any) => {
    calls.push([url, init]);
    const ok = (json: any) => ({ ok: true, json: async () => json });
    if (url === '/api/mcp/status') {
      return ok({
        initialized: true,
        servers: { [SERVER]: { name: SERVER, connected: false, resources: 0, tools: 0, prompts: 0, capabilities: {} } },
        server_configs: { [SERVER]: { enabled: true, url: 'https://mcp.example.com/mcp' } },
        server_sources: {},
      });
    }
    if (url === '/api/mcp/builtin-tools/status') return ok({ categories: {} });
    if (url === '/api/mcp/permissions') return ok({ servers: {}, defaults: { server: 'enabled', tool: 'enabled' } });
    if (url === '/api/mcp/oauth/sign-in') return ok({ status: 'redirect', authorization_url: AUTH_URL });
    if (url.startsWith(`/api/mcp/servers/${SERVER}/details`)) {
      return ok({
        tools: [], resources: [], prompts: [], logs: [], startup_stage: 'spawn',
        startup_failure: {
          code: 'oauth_sign_in_required', summary: `Sign in to ${SERVER}`,
          detail: "'oauth-server' has no OAuth token yet", hint: 'Click Sign in',
        },
      });
    }
    return ok({});
  });
}

describe('MCPStatusModal: OAuth sign-in', () => {
  beforeAll(() => {
    (window as any).matchMedia = (window as any).matchMedia || (() => ({
      matches: false, addListener: () => {}, removeListener: () => {},
      addEventListener: () => {}, removeEventListener: () => {},
    }));
  });

  it('shows the sign-in failure and opens the authorization URL', async () => {
    const calls: Array<[string, any]> = [];
    installFetchMock(calls);
    const tab: any = { location: { href: '' }, close: jest.fn(), opener: 'x' };
    (window as any).open = jest.fn(() => tab);

    const { unmount } = render(<MCPStatusModal visible onClose={() => {}} />);
    fireEvent.click(await screen.findByText(SERVER));
    // No click on "Logs": a server that failed to start opens on that tab.
    // Reported 2026-12-18: under the default Tools tab the user saw an empty
    // list and no Sign in button.

    expect(await screen.findByText(`Sign in to ${SERVER}`)).toBeTruthy();
    const button = await screen.findByTestId('mcp-oauth-sign-in');
    fireEvent.click(button);

    await waitFor(() => expect(tab.location.href).toBe(AUTH_URL));
    expect(tab.opener).toBeNull();
    const signIn = calls.find(([u]) => u === '/api/mcp/oauth/sign-in');
    expect(signIn).toBeDefined();
    expect(JSON.parse(signIn![1].body)).toEqual({ server_name: SERVER });
    unmount();
  });
});
