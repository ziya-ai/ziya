/**
 * @jest-environment jsdom
 *
 * First run from the home directory.
 *
 * A terminal opens in the home directory, so a first `ziya` has $HOME as its
 * startup directory.  The first-run dialog used to offer "Create a project
 * here" as its one-click choice whatever that directory was, which rooted
 * the project at the whole home directory.
 *
 * When the server reports the startup directory as too broad (`rootKind`),
 * the dialog leads with choosing the top-level folder of an existing code
 * or data project, offers a new project folder for starting from nothing,
 * and keeps the startup directory available below a warning.  In every
 * case it says to root a project at the top-level folder of the code or
 * data being worked on.  A directory picked in the browser or
 * typed by hand is checked with the server, and a too-broad one is
 * confirmed before any project is created.  An existing folder picked in
 * the browser that is a subdirectory of a repository gets the offer of the
 * repository root, as the startup directory does.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';

const mockGetRootAdvice = jest.fn();
jest.mock('../../api/projectApi', () => ({
  getRootAdvice: (...args: any[]) => mockGetRootAdvice(...args),
}));

import FirstRunProjectDialog, { EXTERNAL_PATHS_NOTE } from '../FirstRunProjectDialog';

const HOME = '/home/sam';
const SUGGESTED = '/home/sam/ziya-projects/my-project';
const PROJECT_DIR = '/home/sam/work/proj';

beforeAll(() => {
  // antd's List reads breakpoints through matchMedia, which jsdom lacks.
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
  mockGetRootAdvice.mockReset();
  mockGetRootAdvice.mockImplementation(async (path: string) => ({ path, kind: null, exists: true }));
  jest.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  jest.restoreAllMocks();
});

function setup(props: Partial<React.ComponentProps<typeof FirstRunProjectDialog>> = {}) {
  const createProject = jest.fn(async (path: string) => ({ id: 'p', name: 'p', path } as any));
  const onResolved = jest.fn();
  render(
    <FirstRunProjectDialog
      root={HOME}
      rootKind="home"
      suggestedProjectDir={SUGGESTED}
      createProject={createProject}
      onResolved={onResolved}
      {...props}
    />,
  );
  return { createProject, onResolved };
}

describe('startup directory is the home directory', () => {
  it('warns, and offers a new project folder instead of "Create a project here"', () => {
    setup();
    expect(screen.getByText('Ziya was started in your home directory')).toBeInTheDocument();
    expect(screen.getByText(/the file tree is slow to scan, and code indexing is switched off/)).toBeInTheDocument();
    expect(screen.getByText(EXTERNAL_PATHS_NOTE)).toBeInTheDocument();
    expect(screen.getByLabelText('New project folder')).toHaveValue(SUGGESTED);
    expect(screen.getByText('Create this folder and start')).toBeInTheDocument();
    // Existing code or data is the encouraged choice, rooted at its
    // top-level folder; the new folder is for starting from nothing.
    expect(screen.getByText(/root the project at its top-level folder/)).toBeInTheDocument();
    expect(screen.getByText('Working on existing code or data?')).toBeInTheDocument();
    expect(screen.getByText('Starting something new?')).toBeInTheDocument();
    expect(screen.getByText('Choose your project folder…').closest('button')).toHaveClass('ant-btn-primary');
    expect(screen.getByText('Create this folder and start').closest('button')).not.toHaveClass('ant-btn-primary');
    // The old one-click choice is not offered for a home-directory root.
    expect(screen.queryByText('Create a project here')).not.toBeInTheDocument();
  });

  it('creates the suggested folder and the project in it', async () => {
    const { createProject, onResolved } = setup();
    fireEvent.click(screen.getByText('Create this folder and start'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(mockGetRootAdvice).toHaveBeenCalledWith(SUGGESTED);
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(SUGGESTED, undefined, undefined, true);
  });

  it('uses the folder path as edited', async () => {
    const { createProject, onResolved } = setup();
    fireEvent.change(screen.getByLabelText('New project folder'), {
      target: { value: '  /home/sam/code/first  ' },
    });
    fireEvent.click(screen.getByText('Create this folder and start'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith('/home/sam/code/first', undefined, undefined, true);
  });

  it('still lets the user root the project at the home directory', async () => {
    const { createProject, onResolved } = setup();
    fireEvent.click(screen.getByText(`Use ${HOME} anyway`));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    // The warning is already on screen: no second confirmation, no
    // directory creation.
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(HOME);
    expect(screen.queryByText(/as the project root\?/)).not.toBeInTheDocument();
  });

  it('confirms before creating when the typed folder is itself too broad', async () => {
    mockGetRootAdvice.mockImplementation(async (path: string) => ({ path, kind: 'home', exists: true }));
    const { createProject, onResolved } = setup();
    fireEvent.change(screen.getByLabelText('New project folder'), { target: { value: HOME } });
    fireEvent.click(screen.getByText('Create this folder and start'));

    expect(await screen.findByText('Use your home directory as the project root?')).toBeInTheDocument();
    expect(createProject).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText('Use it anyway'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith(HOME, undefined, undefined, true);
  });

  it('names a parent of the home directory without claiming indexing is off', () => {
    setup({ root: '/home', rootKind: 'above-home' });
    expect(screen.getByText('Ziya was started in a directory that contains your home directory')).toBeInTheDocument();
    expect(screen.getByText(/the file tree is slow to scan\./)).toBeInTheDocument();
    expect(screen.queryByText(/code indexing is switched off/)).not.toBeInTheDocument();
  });
});

describe('startup directory is an ordinary project directory', () => {
  it('keeps the one-click "Create a project here" and shows no warning', async () => {
    const { createProject, onResolved } = setup({
      root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null,
    });
    expect(screen.queryByText(/Ziya was started in your home directory/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText('New project folder')).not.toBeInTheDocument();
    // The advice about where to root a project is given here too.
    expect(screen.getByText(/root the project at its top-level folder/)).toBeInTheDocument();
    fireEvent.click(screen.getByText('Create a project here'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith(PROJECT_DIR);
    // The startup directory needs no server check.
    expect(mockGetRootAdvice).not.toHaveBeenCalled();
  });

  it('behaves the same when an older server sends no rootKind', () => {
    setup({ root: HOME, rootKind: undefined, suggestedProjectDir: undefined });
    expect(screen.getByText('Create a project here')).toBeInTheDocument();
    expect(screen.queryByText('Create a project at the repository root')).not.toBeInTheDocument();
  });
});

describe('startup directory is inside a repository', () => {
  const REPO = '/home/sam/work/repo';
  const SUBDIR = '/home/sam/work/repo/src/pkg';
  const inRepo = { root: SUBDIR, rootKind: null, suggestedProjectDir: null, repositoryRoot: REPO };

  it('offers the repository root as the one-click choice and keeps "here" available', () => {
    setup(inRepo);
    expect(screen.getByText('This directory is inside a repository')).toBeInTheDocument();
    expect(screen.getByText(REPO)).toBeInTheDocument();
    expect(screen.getByText('Create a project at the repository root').closest('button')).toHaveClass('ant-btn-primary');
    expect(screen.getByText('Create a project here').closest('button')).not.toHaveClass('ant-btn-primary');
  });

  it('roots the project at the repository root', async () => {
    const { createProject, onResolved } = setup(inRepo);
    fireEvent.click(screen.getByText('Create a project at the repository root'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(REPO);
    // The server chose it; it is not sent back for a second opinion.
    expect(mockGetRootAdvice).not.toHaveBeenCalled();
  });

  it('still roots the project at the startup directory when asked', async () => {
    const { createProject, onResolved } = setup(inRepo);
    fireEvent.click(screen.getByText('Create a project here'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith(SUBDIR);
  });

  it('says nothing about a repository when the start is not inside one', () => {
    setup({ root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null, repositoryRoot: null });
    expect(screen.queryByText('This directory is inside a repository')).not.toBeInTheDocument();
    expect(screen.queryByText('Create a project at the repository root')).not.toBeInTheDocument();
    expect(screen.getByText('Create a project here').closest('button')).toHaveClass('ant-btn-primary');
  });
});

describe('a directory picked in the browser', () => {
  beforeEach(() => {
    (global as any).fetch = jest.fn(async () => ({
      ok: true,
      json: async () => ({
        current_path: HOME,
        entries: [{ name: 'work', path: '/home/sam/work', is_dir: true }],
      }),
    }));
  });

  async function pickBrowsedDirectory() {
    fireEvent.click(screen.getByText('Choose a different directory…'));
    // The browser has loaded and is showing the home directory.
    expect(await screen.findByDisplayValue(HOME)).toBeInTheDocument();
    fireEvent.click(screen.getByText('Use this directory'));
  }

  it('is confirmed before a project is rooted at the home directory', async () => {
    mockGetRootAdvice.mockImplementation(async (path: string) => ({ path, kind: 'home', exists: true }));
    const { createProject, onResolved } = setup({
      root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null,
    });
    await pickBrowsedDirectory();

    expect(await screen.findByText('Use your home directory as the project root?')).toBeInTheDocument();
    expect(mockGetRootAdvice).toHaveBeenCalledWith(HOME);
    expect(createProject).not.toHaveBeenCalled();

    // Declining creates nothing.
    fireEvent.click(screen.getByText('Go back'));
    await waitFor(() => expect(mockGetRootAdvice).toHaveBeenCalledTimes(1));
    expect(createProject).not.toHaveBeenCalled();
    expect(onResolved).not.toHaveBeenCalled();

    // Accepting creates the project at the home directory, without
    // asking the server to create a directory.
    fireEvent.click(screen.getByText('Use this directory'));
    await waitFor(() => expect(mockGetRootAdvice).toHaveBeenCalledTimes(2));
    fireEvent.click(await screen.findByText('Use it anyway'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(HOME);
  });

  it('is created without a confirmation when it is not too broad', async () => {
    const { createProject, onResolved } = setup({
      root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null,
    });
    await pickBrowsedDirectory();
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(mockGetRootAdvice).toHaveBeenCalledWith(HOME);
    expect(createProject).toHaveBeenCalledWith(HOME);
    expect(screen.queryByText(/as the project root\?/)).not.toBeInTheDocument();
  });

  it('is created when the server has no advice endpoint', async () => {
    mockGetRootAdvice.mockRejectedValue(new Error('Project not found'));
    const { createProject, onResolved } = setup({
      root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null,
    });
    await pickBrowsedDirectory();
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith(HOME);
  });

  it('from a home-directory start, roots the project at the folder opened in the browser', async () => {
    (global as any).fetch = jest.fn(async (url: string) => {
      const path = decodeURIComponent(String(url).split('path=')[1]);
      return {
        ok: true,
        json: async () => ({
          current_path: path,
          entries: path === HOME ? [{ name: 'work', path: '/home/sam/work', is_dir: true }] : [],
        }),
      };
    });
    const { createProject, onResolved } = setup();
    fireEvent.click(screen.getByText('Choose your project folder…'));
    // The browser says which folder to open.
    expect(await screen.findByText(/Open the top-level folder of your project/)).toBeInTheDocument();
    fireEvent.click(await screen.findByText('work'));
    expect(await screen.findByDisplayValue('/home/sam/work')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Use this directory'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    // An existing folder: used as it is, nothing created.
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith('/home/sam/work');
  });
});

describe('a directory picked in the browser that is inside a repository', () => {
  const REPO = '/home/sam/work/repo';
  const PICKED = '/home/sam/work/repo/src';

  beforeEach(() => {
    (global as any).fetch = jest.fn(async () => ({
      ok: true,
      json: async () => ({ current_path: PICKED, entries: [] }),
    }));
    mockGetRootAdvice.mockImplementation(async (path: string) => ({
      path, kind: null, exists: true, repositoryRoot: REPO,
    }));
  });

  async function pick() {
    fireEvent.click(screen.getByText('Choose a different directory…'));
    expect(await screen.findByDisplayValue(PICKED)).toBeInTheDocument();
    fireEvent.click(screen.getByText('Use this directory'));
  }

  const ordinaryStart = { root: PROJECT_DIR, rootKind: null, suggestedProjectDir: null };

  it('offers the repository root before anything is created, and uses it when chosen', async () => {
    const { createProject, onResolved } = setup(ordinaryStart);
    await pick();
    expect(await screen.findByText('This folder is inside a repository')).toBeInTheDocument();
    expect(screen.getByText(REPO)).toBeInTheDocument();
    expect(mockGetRootAdvice).toHaveBeenCalledWith(PICKED);
    expect(createProject).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText('Use the repository root'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(REPO);
  });

  it('roots the project at the picked folder when that is chosen', async () => {
    const { createProject, onResolved } = setup(ordinaryStart);
    await pick();
    fireEvent.click(await screen.findByText('Use this folder'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledTimes(1);
    expect(createProject).toHaveBeenCalledWith(PICKED);
  });

  it('going back creates nothing', async () => {
    const { createProject, onResolved } = setup(ordinaryStart);
    await pick();
    fireEvent.click(await screen.findByText('Go back'));
    // The browser is usable again: picking once more asks the server again.
    fireEvent.click(screen.getByText('Use this directory'));
    await waitFor(() => expect(mockGetRootAdvice).toHaveBeenCalledTimes(2));
    expect(createProject).not.toHaveBeenCalled();
    expect(onResolved).not.toHaveBeenCalled();
  });

  it('a new folder typed inside a repository is created where it was typed', async () => {
    const { createProject, onResolved } = setup();
    fireEvent.change(screen.getByLabelText('New project folder'), {
      target: { value: '/home/sam/work/repo/experiment' },
    });
    fireEvent.click(screen.getByText('Create this folder and start'));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(createProject).toHaveBeenCalledWith('/home/sam/work/repo/experiment', undefined, undefined, true);
    expect(screen.queryByText('This folder is inside a repository')).not.toBeInTheDocument();
  });
});
