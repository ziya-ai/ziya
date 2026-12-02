/**
 * "Remove N auto-added": clears the files that are in context because the
 * system put them there, from this tab's selection and from the
 * conversation's record (utils/autoAddedContext.ts).
 *
 * "Remove all N files": clears the whole selection, auto-added files
 * included, after a confirmation.  Offered only when something checked is
 * not auto-added.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Tooltip from '@mui/material/Tooltip';
import { Modal, message } from 'antd';
import { useFolderContext } from '../context/FolderContext';
import { useActiveChat } from '../context/ActiveChatContext';
import { useProject } from '../context/ProjectContext';
import { useTheme } from '../context/ThemeContext';
import {
  AUTO_CONTEXT_CHANGED, AutoContextFile, allContextFiles, autoAddedSummary,
  clearAutoContext, fetchAutoContext, userSelectedKeys,
} from '../utils/autoAddedContext';
import { expandCheckedKeysToFiles } from '../utils/contextTokenTotals';

/** The auto-added files of the conversation on screen: tab list and record. */
function useAutoAddedContext() {
  const {
    autoAddedFiles, accurateTokenCounts, folders, getFolderTokenCount,
  } = useFolderContext();
  const { currentConversationId: conversationId } = useActiveChat();
  const { currentProject } = useProject();
  const projectId = currentProject?.id;
  const [serverFiles, setServerFiles] = useState<AutoContextFile[]>([]);

  // The conversation record's list: on conversation change, and whenever
  // the backend reports a file it added.
  useEffect(() => {
    let stale = false;
    const load = async () => {
      if (!projectId || !conversationId) { setServerFiles([]); return; }
      const view = await fetchAutoContext(projectId, conversationId);
      if (!stale) setServerFiles(view.files);
    };
    void load();
    const onSync = () => { void load(); };
    window.addEventListener('syncContextFromBackend', onSync);
    window.addEventListener(AUTO_CONTEXT_CHANGED, onSync);
    return () => {
      stale = true;
      window.removeEventListener('syncContextFromBackend', onSync);
      window.removeEventListener(AUTO_CONTEXT_CHANGED, onSync);
    };
  }, [projectId, conversationId]);

  const tabTokens = useCallback((p: string) => {
    const accurate = accurateTokenCounts[p];
    if (accurate && accurate.count > 0) return accurate.count;
    return folders ? Math.max(0, getFolderTokenCount(p, folders)) : 0;
  }, [accurateTokenCounts, folders, getFolderTokenCount]);

  const summary = useMemo(
    () => autoAddedSummary(autoAddedFiles, serverFiles, tabTokens),
    [autoAddedFiles, serverFiles, tabTokens],
  );

  return { summary, serverFiles, setServerFiles, projectId, conversationId };
}

export const AutoAddedFilesButton: React.FC = () => {
  const { removeAutoAddedFiles, setCheckedKeys } = useFolderContext();
  const { isDarkMode } = useTheme();
  const {
    summary, serverFiles, setServerFiles, projectId, conversationId,
  } = useAutoAddedContext();

  const onClick = async () => {
    const { paths, tokens } = summary;
    removeAutoAddedFiles();
    const listed = new Set(serverFiles.map(f => f.path));
    let failed = false;
    if (listed.size > 0) {
      // Checked here but absent from the tab's own list (added before the
      // tab recorded such files, or in another tab).
      setCheckedKeys(prev => prev.filter(k => !listed.has(String(k))));
      if (projectId && conversationId) {
        try {
          await clearAutoContext(projectId, conversationId);
          setServerFiles([]);
          window.dispatchEvent(new Event(AUTO_CONTEXT_CHANGED));
        } catch (e) {
          console.warn('auto-context clear failed', e);
          failed = true;
        }
      }
    }
    if (failed) {
      message.error('Removed the files from this tab, but the conversation still holds them and will keep sending them.');
    } else if (paths.length > 0) {
      message.success(
        `Removed ${paths.length} auto-added file${paths.length !== 1 ? 's' : ''}, ` +
        `recovered ~${tokens.toLocaleString()} tokens`
      );
    }
  };

  if (summary.paths.length === 0) return null;

  return (
    <Tooltip
      title={
        <div>
          <div style={{ fontWeight: 600, marginBottom: 4 }}>Auto-added files:</div>
          {summary.paths.map(f => {
            const parts = f.split('/');
            return <div key={f} style={{ fontSize: 11 }}>• {parts[parts.length - 1]}</div>;
          })}
        </div>
      }
      arrow
    >
      <Button
        variant="outlined"
        size="small"
        onClick={() => { void onClick(); }}
        sx={{
          fontSize: '0.75rem',
          textTransform: 'none',
          borderColor: isDarkMode ? '#177ddc' : '#1890ff',
          color: isDarkMode ? '#177ddc' : '#1890ff',
          '&:hover': {
            borderColor: isDarkMode ? '#3c9ae8' : '#40a9ff',
            backgroundColor: isDarkMode ? 'rgba(23,125,220,0.1)' : 'rgba(24,144,255,0.06)',
          },
        }}
      >
        <span className="auto-added-badge" style={{
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
          width: 16, height: 16, borderRadius: '50%',
          backgroundColor: isDarkMode ? '#177ddc' : '#1890ff',
          color: '#fff', fontSize: 10, fontWeight: 700, marginRight: 6,
        }}>A</span>
        Remove {summary.paths.length} auto-added (~{summary.tokens.toLocaleString()} tok)
      </Button>
    </Tooltip>
  );
};

export const RemoveAllFilesButton: React.FC = () => {
  const {
    checkedKeys, folders, removeAutoAddedFiles, setCheckedKeys,
  } = useFolderContext();
  const { summary, serverFiles, projectId, conversationId } = useAutoAddedContext();

  const userKeys = useMemo(
    () => userSelectedKeys(checkedKeys, summary.paths),
    [checkedKeys, summary.paths],
  );

  // What leaves context: a checked folder counts as its files.
  const files = useMemo(
    () => allContextFiles(
      expandCheckedKeysToFiles(checkedKeys.map(String), folders as any),
      summary.paths,
    ),
    [checkedKeys, folders, summary.paths],
  );
  const count = files.length;
  const noun = `file${count !== 1 ? 's' : ''}`;

  const onRemoveAll = async () => {
    const removed = count;
    // The tab's auto-added list first, then the whole selection.
    removeAutoAddedFiles();
    setCheckedKeys([]);
    let failed = false;
    if (serverFiles.length > 0 && projectId && conversationId) {
      try {
        await clearAutoContext(projectId, conversationId);
      } catch (e) {
        console.warn('auto-context clear failed', e);
        failed = true;
      }
      window.dispatchEvent(new Event(AUTO_CONTEXT_CHANGED));
    }
    if (failed) {
      message.error('Removed the files from this tab, but the conversation still holds its auto-added files and will keep sending them.');
    } else {
      message.success(`Removed ${removed} file${removed !== 1 ? 's' : ''} from context`);
    }
  };

  const confirmRemoveAll = () => {
    const auto = summary.paths.length;
    Modal.confirm({
      title: `Remove all ${count} ${noun} from context?`,
      content: auto > 0
        ? `This unchecks every file and folder, including ${auto} auto-added. The files themselves are not changed.`
        : 'This unchecks every file and folder. The files themselves are not changed.',
      okText: 'Remove',
      okButtonProps: { danger: true },
      onOk: () => onRemoveAll(),
    });
  };

  if (userKeys.length === 0) return null;

  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', py: 1 }}>
      <Button
        variant="text"
        color="error"
        size="small"
        onClick={confirmRemoveAll}
        sx={{ fontSize: '0.75rem', textTransform: 'none' }}
      >
        Remove all {count} {noun}
      </Button>
    </Box>
  );
};
