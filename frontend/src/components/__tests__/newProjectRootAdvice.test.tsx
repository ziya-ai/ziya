/**
 * @jest-environment jsdom
 *
 * Manage Projects > New Project gives the same advice about a project root
 * as the first-run dialog.
 *
 * The form used to post whatever path was typed or browsed to, so the home
 * directory (or a drive root) could be made a project root there with no
 * warning, and a subdirectory of a repository with no mention of the
 * repository root.  It now asks the server about the path
 * (GET /projects/root-advice): a too-broad path shows a warning and is
 * created only by "Create anyway", and a directory inside a repository
 * offers the repository root.
 *
 * The modal is mounted for real (antd included) with its three contexts
 * stubbed, and everything is observed at the network: what the form asks
 * the server and what it posts.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';

const mockSwitchProject = jest.fn(async (_id: string) => {});
const mockRefreshProjects = jest.fn(async () => {});
jest.mock('../../context/ProjectContext', () => ({
  useProject: () => ({
    currentProject: null,
    projects: [],
    switchProject: mockSwitchProject,
    updateProject: async () => {},
    deleteProject: async () => {},
    mergeProjects: async () => {},
    refreshProjects: mockRefreshProjects,
  }),
}));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => ({ startNewChat: async () => {} }) }));

import ProjectManagerModal from '../ProjectManagerModal';
import { EXTERNAL_PATHS_NOTE } from '../FirstRunProjectDialog';

const HOME = '/home/sam';
const PROJECT_DIR = '/home/sam/work/proj';
const REPO = '/home/sam/work/repo';
const IN_REPO = '/home/sam/work/repo/src';

const NAME_FIELD = 'e.g. My Idea, Research Notes, Side Project';
const PATH_FIELD = '/path/to/directory (optional)';

let posts: any[];
let adviceRequests: string[];
let adviceAvailable: boolean;
const ADVICE: Record<string, { kind: string | null; repositoryRoot: string | null }> = {
  [HOME]: { kind: 'home', repositoryRoot: null },
  '/': { kind: 'filesystem-root', repositoryRoot: null },
  [IN_REPO]: { kind: null, repositoryRoot: REPO },
};

beforeAll(() => {
  if (!window.matchMedia) {
    (window as any).matchMedia = (query: string) => ({
      matches: false, media: query, onchange: null,
      addListener: () => {}, removeListener: () => {},
      addEventListener: () => {}, removeEventListener: () => {},
      dispatchEvent: () => false,
    });
  }
});

beforeEach(() => {
  posts = [];
  adviceRequests = [];
  adviceAvailable = true;
  mockSwitchProject.mockClear();
  mockRefreshProjects.mockClear();
  jest.spyOn(console, 'error').mockImplementation(() => {});
  (global as any).fetch = jest.fn(async (url: string, init?: RequestInit) => {
    const u = String(url);
    const reply = (data: any, ok = true) => ({ ok, status: ok ? 200 : 404, json: async () => data });
    if (u.includes('/projects/root-advice')) {
      const path = decodeURIComponent(u.split('path=')[1]);
      adviceRequests.push(path);
      if (!adviceAvailable) return reply({ detail: 'Project not found' }, false);
      const known = ADVICE[path] ?? { kind: null, repositoryRoot: null };
      return reply({ path, exists: true, ...known });
    }
    if (u.includes('/projects/templates/detect')) {
      return reply({ templateId: 'general', marker: null, detected: false });
    }
    if (u.endsWith('/projects/templates')) {
      return reply({
        templates: [{ id: 'general', name: 'General', description: '', detectMarkers: [], settings: {} }],
        defaultTemplateId: null,
      });
    }
    if (u.endsWith('/projects') && init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      posts.push(body);
      return reply({ id: 'new-project', name: body.name, path: body.path ?? '', settings: {} });
    }
    return reply({});
  });
});

afterEach(() => {
  jest.restoreAllMocks();
});

function openForm(name = 'Mine') {
  const onClose = jest.fn();
  render(<ProjectManagerModal visible onClose={onClose} />);
  fireEvent.click(screen.getByText('Create New Project'));
  fireEvent.change(screen.getByPlaceholderText(NAME_FIELD), { target: { value: name } });
  return { onClose };
}

function typePath(path: string) {
  fireEvent.change(screen.getByPlaceholderText(PATH_FIELD), { target: { value: path } });
}

describe('New Project form: a too-broad root', () => {
  it('warns about the home directory and creates it only through "Create anyway"', async () => {
    const { onClose } = openForm();
    typePath(HOME);

    // The warning arrives on its own, without pressing Create.
    expect(await screen.findByText('This path is your home directory')).toBeInTheDocument();
    expect(screen.getByText(/the file tree is slow to scan, and code indexing is switched off/)).toBeInTheDocument();
    expect(screen.getByText(new RegExp(EXTERNAL_PATHS_NOTE.slice(0, 40)))).toBeInTheDocument();
    expect(screen.queryByText('Create')).not.toBeInTheDocument();
    expect(posts).toEqual([]);

    // The choice is still the user's.
    fireEvent.click(screen.getByText('Create anyway'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(posts).toEqual([{ path: HOME, name: 'Mine' }]);
    expect(mockSwitchProject).toHaveBeenCalledWith('new-project');
  });

  it('pressing Create before the check has answered shows the warning instead of creating', async () => {
    const { onClose } = openForm();
    typePath(HOME);
    // Straight away: the debounced check has not been sent yet.
    expect(adviceRequests).toEqual([]);
    fireEvent.click(screen.getByText('Create'));

    expect(await screen.findByText('This path is your home directory')).toBeInTheDocument();
    expect(adviceRequests[0]).toBe(HOME);
    expect(posts).toEqual([]);
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(await screen.findByText('Create anyway'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(posts).toEqual([{ path: HOME, name: 'Mine' }]);
  });

  it('names a drive or filesystem root', async () => {
    openForm();
    typePath('/');
    expect(await screen.findByText('This path is the top level of a drive or filesystem')).toBeInTheDocument();
    expect(posts).toEqual([]);
  });

  it('drops the warning when the path is changed to an ordinary directory', async () => {
    openForm();
    typePath(HOME);
    expect(await screen.findByText('This path is your home directory')).toBeInTheDocument();
    typePath(PROJECT_DIR);
    // The old answer is not shown against the new path, even before the
    // server has been asked about it.
    expect(screen.queryByText('This path is your home directory')).not.toBeInTheDocument();
    expect(screen.getByText('Create')).toBeInTheDocument();
    expect(screen.queryByText('Create anyway')).not.toBeInTheDocument();
  });
});

describe('New Project form: an ordinary root', () => {
  it('is created at once, with no warning', async () => {
    const { onClose } = openForm();
    typePath(PROJECT_DIR);
    fireEvent.click(screen.getByText('Create'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(adviceRequests).toContain(PROJECT_DIR);
    expect(posts).toEqual([{ path: PROJECT_DIR, name: 'Mine' }]);
    expect(screen.queryByText(/^This path is/)).not.toBeInTheDocument();
  });

  it('with no path asks the server nothing about a root', async () => {
    const { onClose } = openForm('Scratch');
    fireEvent.click(screen.getByText('Create'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(adviceRequests).toEqual([]);
    expect(posts).toEqual([{ name: 'Scratch' }]);
  });

  it('is created when the server has no advice endpoint', async () => {
    adviceAvailable = false;
    const { onClose } = openForm();
    typePath(HOME);
    fireEvent.click(screen.getByText('Create'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(adviceRequests).toContain(HOME);
    expect(posts).toEqual([{ path: HOME, name: 'Mine' }]);
  });
});

describe('New Project form: a directory inside a repository', () => {
  it('offers the repository root, and uses it when asked', async () => {
    const { onClose } = openForm();
    typePath(IN_REPO);
    expect(await screen.findByText('This directory is inside a repository')).toBeInTheDocument();
    expect(screen.getByText(REPO)).toBeInTheDocument();
    // Advice, not a gate: the button is the ordinary one.
    expect(screen.getByText('Create')).toBeInTheDocument();

    fireEvent.click(screen.getByText('Use the repository root'));
    expect(screen.getByPlaceholderText(PATH_FIELD)).toHaveValue(REPO);
    expect(screen.queryByText('This directory is inside a repository')).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('Create'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(posts).toEqual([{ path: REPO, name: 'Mine' }]);
  });

  it('still creates the project at the subdirectory when that is what was typed', async () => {
    const { onClose } = openForm();
    typePath(IN_REPO);
    expect(await screen.findByText('This directory is inside a repository')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Create'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(posts).toEqual([{ path: IN_REPO, name: 'Mine' }]);
  });
});
