/** @jest-environment jsdom
 *
 * Seam: the startup context the server sends reaches the first-run dialog,
 * and the dialog's "create this folder" reaches the server.
 *
 * ProjectContext sits between the two.  It used to hand the dialog only the
 * startup directory, and `createProject` had no way to ask for the directory
 * to be created, so a dialog that offered a new project folder would have
 * produced a project whose directory does not exist.
 */
import React from 'react';
import { act, render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';

jest.mock('antd', () => ({ message: { error: () => {} } }));
jest.mock('uuid', () => ({ v4: () => 'uuid' }));
jest.mock('../../utils/db', () => ({ db: {} }));
jest.mock('../../hooks/useBench', () => ({ announceBenchChanged: () => {} }));
jest.mock('../../api/conversationSyncApi', () => ({}));
jest.mock('../../api/folderSyncApi', () => ({}));
jest.mock('../../utils/instanceIdentity', () => ({ scopedNameSync: (s: string) => s, setServerInstanceId: () => {} }));
jest.mock('../../utils/tabState', () => ({ getTabState: () => null, setTabState: () => {} }));
// Stand-in dialog: shows what it was given and creates the offered folder.
jest.mock('../../components/FirstRunProjectDialog', () => (props: any) => (
  <div data-testid="first-run">
    <span data-testid="root">{props.root}</span>
    <span data-testid="root-kind">{String(props.rootKind)}</span>
    <span data-testid="suggested">{String(props.suggestedProjectDir)}</span>
    <span data-testid="repo-root">{String(props.repositoryRoot)}</span>
    <button onClick={async () => {
      await props.createProject(props.suggestedProjectDir, undefined, undefined, true);
      props.onResolved();
    }}>create-folder</button>
    <button onClick={async () => {
      await props.createProject(props.root);
      props.onResolved();
    }}>use-root</button>
  </div>
));
import { ProjectProvider, useProject } from '../ProjectContext';

const HOME = '/home/sam';
const SUGGESTED = '/home/sam/ziya-projects/my-project';

function Current() {
  const p = useProject();
  return <span data-testid="current">{p.isLoadingProject ? 'loading' : (p.currentProject?.path ?? 'none')}</span>;
}
const flush = async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); };

let posts: any[];
let startup: any;
beforeEach(() => {
  localStorage.clear(); sessionStorage.clear();
  posts = [];
  startup = {
    root: HOME, explicit: false, hasAnyProjects: false, rootProject: null,
    instanceId: '', rootKind: 'home', suggestedProjectDir: SUGGESTED,
  };
  jest.spyOn(console, 'log').mockImplementation(() => {});
  jest.spyOn(console, 'warn').mockImplementation(() => {});
  jest.spyOn(console, 'error').mockImplementation(() => {});
  global.fetch = jest.fn((url: string, init?: RequestInit) => {
    let data: any = [];
    if (url.endsWith('/projects/startup')) {
      data = startup;
    } else if (url.endsWith('/projects') && init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      posts.push(body);
      data = { id: 'created', name: 'created', path: body.path, settings: {} };
    } else if (url.endsWith('/projects/created')) {
      data = { id: 'created', name: 'created', path: posts[posts.length - 1]?.path, settings: {} };
    }
    return Promise.resolve({ ok: true, json: async () => data });
  }) as any;
});
afterEach(() => { jest.restoreAllMocks(); });

it('passes the too-broad startup root and the suggested folder to the dialog', async () => {
  render(<ProjectProvider><Current /></ProjectProvider>);
  await act(flush);
  expect(screen.getByTestId('root')).toHaveTextContent(HOME);
  expect(screen.getByTestId('root-kind')).toHaveTextContent('home');
  expect(screen.getByTestId('suggested')).toHaveTextContent(SUGGESTED);
  // Nothing was created on the way to the dialog.
  expect(posts).toEqual([]);
  expect(screen.getByTestId('current')).toHaveTextContent('none');
});

it('asks the server to create the folder, then opens the project in it', async () => {
  render(<ProjectProvider><Current /></ProjectProvider>);
  await act(flush);
  fireEvent.click(screen.getByText('create-folder'));
  await act(flush);
  expect(posts).toEqual([{ path: SUGGESTED, createDirectory: true }]);
  expect(screen.getByTestId('current')).toHaveTextContent(SUGGESTED);
  expect(screen.queryByTestId('first-run')).not.toBeInTheDocument();
});

it('does not ask for a directory to be created when the root itself is used', async () => {
  render(<ProjectProvider><Current /></ProjectProvider>);
  await act(flush);
  fireEvent.click(screen.getByText('use-root'));
  await act(flush);
  expect(posts).toEqual([{ path: HOME }]);
  expect(screen.getByTestId('current')).toHaveTextContent(HOME);
});

it('an ordinary startup directory reaches the dialog with no kind', async () => {
  startup = { ...startup, root: '/home/sam/work/proj', rootKind: null, suggestedProjectDir: null };
  render(<ProjectProvider><Current /></ProjectProvider>);
  await act(flush);
  expect(screen.getByTestId('root')).toHaveTextContent('/home/sam/work/proj');
  expect(screen.getByTestId('root-kind')).toHaveTextContent('null');
});

it('a start inside a repository reaches the dialog with the repository root', async () => {
  startup = {
    ...startup, root: '/home/sam/work/repo/src', rootKind: null,
    suggestedProjectDir: null, repositoryRoot: '/home/sam/work/repo',
  };
  render(<ProjectProvider><Current /></ProjectProvider>);
  await act(flush);
  expect(screen.getByTestId('root')).toHaveTextContent('/home/sam/work/repo/src');
  expect(screen.getByTestId('repo-root')).toHaveTextContent('/home/sam/work/repo');
});
