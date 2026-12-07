/**
 * Base API client utilities
 */

import { timedFetchJson } from './timedFetch';

const API_BASE = '/api/v1';

/**
 * Get headers that scope the request to the current project.
 * The server's ProjectContextMiddleware reads X-Project-Root
 * and sets a per-request ContextVar so concurrent requests from
 * different browser tabs (different projects) are isolated.
 */
function getProjectHeaders(): Record<string, string> {
  const path = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
  return path ? { 'X-Project-Root': path } : {};
}

export async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
  deadline?: { timeoutMs: number; label: string },
): Promise<T> {
  const init: RequestInit = {
    headers: {
      'Content-Type': 'application/json',
      ...getProjectHeaders(),
      ...options.headers,
    },
    ...options,
  };
  const readResponse = async (response: Response): Promise<T> => {
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `API error: ${response.status}`);
    }
    return response.json();
  };
  return deadline
    ? timedFetchJson<T>(`${API_BASE}${path}`, init, deadline.timeoutMs, deadline.label, readResponse)
    : readResponse(await fetch(`${API_BASE}${path}`, init));
}

export const api = {
  get: <T>(path: string) => apiRequest<T>(path),
  post: <T>(path: string, body: unknown) => apiRequest<T>(path, { method: 'POST', body: JSON.stringify(body) }),
  put: <T>(path: string, body: unknown) => apiRequest<T>(path, { method: 'PUT', body: JSON.stringify(body) }),
  delete: <T>(path: string) => apiRequest<T>(path, { method: 'DELETE' }),
};
