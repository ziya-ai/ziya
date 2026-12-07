/**
 * FirstRunProjectDialog
 *
 * Shown only when Ziya boots with no usable project: there are no projects
 * at all AND the startup directory has none. Offers two choices:
 *   1. Create a project rooted at the startup directory (one click), or
 *   2. Browse to and select a different directory to root a project in.
 *
 * When the startup directory is too broad to be a good project (`rootKind`:
 * the home directory, the top of a drive, or a parent of the home
 * directory), the dialog leads with choosing the top-level folder of an
 * existing code or data project, offers to create a new project folder for
 * starting from nothing, and still offers the startup directory below a
 * warning. A terminal opens in the home directory, so this is the usual
 * first run.
 *
 * When the startup directory is a subdirectory of a repository
 * (`repositoryRoot`), the one-click choice is a project at the repository
 * root, and the startup directory is the second choice. An existing folder
 * picked in the browser that is inside a repository gets the same offer
 * before the project is created.
 *
 * Both paths call `createProject`, which creates-or-returns the project and
 * auto-switches to it; we then dismiss via `onResolved`.
 */
import React, { useState } from 'react';
import { Alert, Modal, Button, Input, List, Space, Typography, message } from 'antd';
import { FolderAddOutlined, FolderOpenOutlined, PlusOutlined } from '@ant-design/icons';
import { Project, RootAdvice } from '../types/project';
import { getRootAdvice } from '../api/projectApi';

const { Text } = Typography;

interface BrowseEntry {
  name: string;
  path: string;
  is_dir: boolean;
}

interface FirstRunProjectDialogProps {
  /** Absolute startup directory the server was launched in. */
  root: string;
  /** Why `root` is too broad for a project ("home", "filesystem-root",
   *  "above-home"); null or absent when it is fine. */
  rootKind?: string | null;
  /** A new directory to offer in place of a too-broad `root`. */
  suggestedProjectDir?: string | null;
  /** Root of the repository that `root` is a subdirectory of, if it is one. */
  repositoryRoot?: string | null;
  createProject: (
    path: string, name?: string, templateId?: string, createDirectory?: boolean,
  ) => Promise<Project>;
  onResolved: () => void;
}

const BROAD_ROOT_LABEL: Record<string, string> = {
  'home': 'your home directory',
  'filesystem-root': 'the top level of a drive or filesystem',
  'above-home': 'a directory that contains your home directory',
};

/** How a too-broad root is named in a sentence. */
export function broadRootLabel(kind: string): string {
  return BROAD_ROOT_LABEL[kind] ?? 'a very broad directory';
}

/** What rooting a project at a too-broad directory costs.  AST indexing
 *  declines the home directory and filesystem roots (process_codebase in
 *  the server), but not a parent of the home directory. */
export function broadRootConsequence(kind: string): string {
  const indexing = kind === 'above-home'
    ? ''
    : ', and code indexing is switched off for a root this broad';
  return `Everything under it becomes part of the project, so the file tree is slow to scan${indexing}.`;
}

export const EXTERNAL_PATHS_NOTE =
  'A project has one root directory. Folders outside it can be added later '
  + 'with Add Path in the file browser, and their files used as context.';

interface PendingBroadRoot {
  path: string;
  kind: string;
  createDirectory: boolean;
}

interface PendingRepositoryOffer {
  path: string;
  repositoryRoot: string;
}

const FirstRunProjectDialog: React.FC<FirstRunProjectDialogProps> = ({
  root,
  rootKind,
  suggestedProjectDir,
  repositoryRoot,
  createProject,
  onResolved,
}) => {
  const [busy, setBusy] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [browsePath, setBrowsePath] = useState(root);
  const [entries, setEntries] = useState<BrowseEntry[]>([]);
  const [newDir, setNewDir] = useState(suggestedProjectDir || '');
  // A picked or typed directory that is too broad, awaiting confirmation.
  const [pendingBroad, setPendingBroad] = useState<PendingBroadRoot | null>(null);
  // A picked directory that is inside a repository, awaiting the choice
  // between it and the repository root.
  const [pendingRepo, setPendingRepo] = useState<PendingRepositoryOffer | null>(null);

  const create = async (path: string, createDirectory = false) => {
    if (busy) return;
    setBusy(true);
    try {
      if (createDirectory) {
        await createProject(path, undefined, undefined, true);
      } else {
        await createProject(path);
      }
      onResolved();
    } catch (e: any) {
      console.error('FirstRunProjectDialog: failed to create project', e);
      message.error(e?.message
        ? `Failed to create project: ${e.message}`
        : 'Failed to create project for that directory.');
    } finally {
      setBusy(false);
    }
  };

  // Create a project at a directory the user picked or typed.  The startup
  // directory's warning is already on screen; any other path is checked
  // first, and a too-broad one is confirmed before anything is created.
  // An existing folder inside a repository is offered the repository root;
  // a new folder is created where the user said.
  const createChecked = async (rawPath: string, createDirectory = false) => {
    const path = rawPath.trim();
    if (!path || busy) return;
    let advice: RootAdvice | null = null;
    setBusy(true);
    try {
      advice = await getRootAdvice(path);
    } catch {
      // A backend without the endpoint gives no advice; create as before.
    } finally {
      setBusy(false);
    }
    const kind = advice?.kind ?? null;
    if (kind) {
      setPendingBroad({ path, kind, createDirectory });
      return;
    }
    const repositoryRoot = advice?.repositoryRoot;
    if (repositoryRoot && !createDirectory) {
      setPendingRepo({ path, repositoryRoot });
      return;
    }
    await create(path, createDirectory);
  };

  const resolveRepositoryOffer = (useRepositoryRoot: boolean) => {
    const pending = pendingRepo;
    if (!pending) return;
    setPendingRepo(null);
    create(useRepositoryRoot ? pending.repositoryRoot : pending.path);
  };

  const browse = async (path: string) => {
    try {
      const res = await fetch(`/api/browse-directory?path=${encodeURIComponent(path)}`);
      if (res.ok) {
        const data = await res.json();
        setBrowsePath(data.current_path);
        setEntries((data.entries || []).filter((e: BrowseEntry) => e.is_dir));
      }
    } catch (e) {
      console.error('FirstRunProjectDialog: browse failed', e);
    }
  };

  const openBrowser = () => {
    setBrowsing(true);
    browse(root);
  };

  return (
    <>
      <Modal
        open={!browsing && !pendingBroad && !pendingRepo}
        title="Welcome to Ziya — choose a project directory"
        closable={false}
        maskClosable={false}
        keyboard={false}
        footer={null}
        width={560}
      >
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Text>
            No projects exist yet. A project roots file context, AST indexing,
            and shell commands at a directory. If you are working on existing
            code or data, root the project at its top-level folder (for code,
            the repository root) so Ziya can see all of it.
          </Text>
          {rootKind ? (
            <>
              <Alert
                type="warning"
                showIcon
                message={`Ziya was started in ${broadRootLabel(rootKind)}`}
                description={
                  <>
                    <Text code>{root}</Text>
                    <div style={{ marginTop: 4 }}>
                      {broadRootConsequence(rootKind)}
                    </div>
                  </>
                }
              />
              <div>
                <Text strong>Working on existing code or data?</Text>
                <div>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    Choose the top-level folder of that project: for code,
                    the repository root.
                  </Text>
                </div>
              </div>
              <Button
                type="primary"
                icon={<FolderOpenOutlined />}
                disabled={busy}
                block
                onClick={openBrowser}
              >
                Choose your project folder…
              </Button>
              <div>
                <Text strong>Starting something new?</Text>
                <Input
                  style={{ marginTop: 4 }}
                  aria-label="New project folder"
                  value={newDir}
                  disabled={busy}
                  onChange={(e) => setNewDir(e.target.value)}
                  onPressEnter={() => createChecked(newDir, true)}
                />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  The folder is created if it does not exist.
                </Text>
              </div>
              <Button
                icon={<FolderAddOutlined />}
                loading={busy}
                disabled={!newDir.trim()}
                block
                onClick={() => createChecked(newDir, true)}
              >
                Create this folder and start
              </Button>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {EXTERNAL_PATHS_NOTE}
              </Text>
              <Button
                type="link"
                danger
                disabled={busy}
                style={{ padding: 0, height: 'auto', whiteSpace: 'normal', textAlign: 'left' }}
                onClick={() => create(root)}
              >
                Use {root} anyway
              </Button>
            </>
          ) : (
            <>
              <div>
                <Text strong>Ziya was started in:</Text>
                <div style={{ marginTop: 4 }}>
                  <Text code>{root}</Text>
                </div>
              </div>
              {repositoryRoot && (
                <>
                  <Alert
                    type="info"
                    showIcon
                    message="This directory is inside a repository"
                    description={
                      <>
                        <Text code>{repositoryRoot}</Text>
                        <div style={{ marginTop: 4 }}>
                          A project at the repository root lets Ziya see all
                          of the code, not only this directory.
                        </div>
                      </>
                    }
                  />
                  <Button
                    type="primary"
                    icon={<PlusOutlined />}
                    loading={busy}
                    block
                    onClick={() => create(repositoryRoot)}
                  >
                    Create a project at the repository root
                  </Button>
                </>
              )}
              <Button
                type={repositoryRoot ? 'default' : 'primary'}
                icon={<PlusOutlined />}
                loading={busy && !repositoryRoot}
                disabled={busy && !!repositoryRoot}
                block
                onClick={() => create(root)}
              >
                Create a project here
              </Button>
              <Button
                icon={<FolderOpenOutlined />}
                disabled={busy}
                block
                onClick={openBrowser}
              >
                Choose a different directory…
              </Button>
            </>
          )}
        </Space>
      </Modal>

      <Modal
        open={browsing && !pendingBroad && !pendingRepo}
        title="Select a project directory"
        onCancel={() => setBrowsing(false)}
        okText="Use this directory"
        okButtonProps={{ loading: busy }}
        onOk={() => createChecked(browsePath)}
        width={560}
      >
        <Space direction="vertical" size="small" style={{ width: '100%' }}>
          <Text type="secondary">
            Open the top-level folder of your project, then choose Use this
            directory.
          </Text>
          <Input.Group compact>
            <Input
              style={{ width: 'calc(100% - 90px)' }}
              value={browsePath}
              onChange={(e) => setBrowsePath(e.target.value)}
              onPressEnter={() => browse(browsePath)}
            />
            <Button style={{ width: 90 }} onClick={() => browse(browsePath)}>
              Go
            </Button>
          </Input.Group>
          <List
            size="small"
            bordered
            style={{ maxHeight: 300, overflowY: 'auto' }}
            dataSource={[{ name: '..', path: `${browsePath}/..`, is_dir: true }, ...entries]}
            renderItem={(item) => (
              <List.Item
                style={{ cursor: 'pointer' }}
                onClick={() => browse(item.path)}
              >
                <FolderOpenOutlined style={{ marginRight: 8 }} />
                {item.name}
              </List.Item>
            )}
          />
        </Space>
      </Modal>

      <Modal
        open={!!pendingBroad}
        title={pendingBroad
          ? `Use ${broadRootLabel(pendingBroad.kind)} as the project root?`
          : ''}
        closable={false}
        maskClosable={false}
        okText="Use it anyway"
        okButtonProps={{ danger: true }}
        cancelText="Go back"
        onCancel={() => setPendingBroad(null)}
        onOk={() => {
          const pending = pendingBroad;
          if (!pending) return;
          setPendingBroad(null);
          create(pending.path, pending.createDirectory);
        }}
        width={560}
      >
        {pendingBroad && (
          <Space direction="vertical" size="small" style={{ width: '100%' }}>
            <Text code>{pendingBroad.path}</Text>
            <Text>{broadRootConsequence(pendingBroad.kind)}</Text>
            <Text type="secondary">{EXTERNAL_PATHS_NOTE}</Text>
          </Space>
        )}
      </Modal>

      <Modal
        open={!!pendingRepo}
        title="This folder is inside a repository"
        closable={false}
        maskClosable={false}
        width={560}
        footer={[
          <Button key="back" onClick={() => setPendingRepo(null)}>
            Go back
          </Button>,
          <Button key="folder" onClick={() => resolveRepositoryOffer(false)}>
            Use this folder
          </Button>,
          <Button key="repository" type="primary" onClick={() => resolveRepositoryOffer(true)}>
            Use the repository root
          </Button>,
        ]}
      >
        {pendingRepo && (
          <Space direction="vertical" size="small" style={{ width: '100%' }}>
            <Text code>{pendingRepo.path}</Text>
            <Text>is a subdirectory of the repository at</Text>
            <Text code>{pendingRepo.repositoryRoot}</Text>
            <Text type="secondary">
              A project at the repository root lets Ziya see all of the code,
              not only this folder.
            </Text>
          </Space>
        )}
      </Modal>
    </>
  );
};

export default FirstRunProjectDialog;
