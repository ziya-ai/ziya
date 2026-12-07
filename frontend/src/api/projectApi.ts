/**
 * Project API client
 */
import { api, apiRequest } from './index';
import { SINGLE_TIMEOUT_MS, SyncTimeoutError } from './timedFetch';
import { Project, ProjectCreate, ProjectUpdate, ProjectListItem, RootAdvice, StartupInfo } from '../types/project';

// Template endpoints live in their own client module because they are not
// project-scoped (they read/write ~/.ziya/templates.json).
export * as templates from './projectTemplateApi';

export async function listProjects(): Promise<ProjectListItem[]> {
  return api.get<ProjectListItem[]>('/projects');
}

export async function getCurrentProject(): Promise<Project> {
  return api.get<Project>('/projects/current');
}

export async function getLastAccessedProject(): Promise<Project> {
  return api.get<Project>('/projects/last-accessed');
}

export async function getStartupInfo(): Promise<StartupInfo> {
  // The first request of a tab.  One that is never answered (a connection
  // left half-open by sleep or a network change) kept the tab on its
  // loading state for as long as the socket stayed open.  It is abandoned
  // at the deadline and asked again, so the tab loads as soon as any
  // attempt is answered and never holds more than one connection for it.
  // Every other failure is the caller's to handle, as before.
  for (;;) {
    try {
      return await apiRequest<StartupInfo>('/projects/startup', {}, {
        timeoutMs: SINGLE_TIMEOUT_MS, label: 'Load startup info',
      });
    } catch (e) {
      if (!(e instanceof SyncTimeoutError)) throw e;
    }
  }
}

export async function getProject(id: string): Promise<Project> {
  return apiRequest<Project>(`/projects/${id}`, {}, {
    timeoutMs: SINGLE_TIMEOUT_MS, label: 'Load project',
  });
}

export async function createProject(data: ProjectCreate): Promise<Project> {
  return api.post<Project>('/projects', data);
}

/** Whether a directory is too broad to be a good project root: the home
 *  directory, a filesystem root, or a parent of the home directory. */
export async function getRootAdvice(path: string): Promise<RootAdvice> {
  return api.get<RootAdvice>(`/projects/root-advice?path=${encodeURIComponent(path)}`);
}

export async function updateProject(id: string, data: ProjectUpdate): Promise<Project> {
  return api.put<Project>(`/projects/${id}`, data);
}

export async function deleteProject(id: string): Promise<void> {
  await api.delete(`/projects/${id}`);
}
