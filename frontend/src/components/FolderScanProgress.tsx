import React, { useState } from 'react';
import { Progress, Spin, Typography, Button } from 'antd';
import { LoadingOutlined, StopOutlined } from '@ant-design/icons';
import { useFolderContext } from '../context/FolderContext';
import { useTheme } from '../context/ThemeContext';

const { Text } = Typography;

interface FolderScanProgressProps {
  onCancel?: () => void;
}

export const FolderScanProgress: React.FC<FolderScanProgressProps> = ({ onCancel }) => {
  const { isScanning, scanProgress, scanError } = useFolderContext();
  const { isDarkMode } = useTheme();
  // The error text that was dismissed.  A different error shows again.
  const [dismissed, setDismissed] = useState<string | null>(null);

  if (!isScanning && !scanError) {
    return null;
  }

  if (scanError) {
    if (dismissed === scanError) return null;
    // One line: this strip sits above the tabs, so it is on screen in Chats
    // and Skills too, where a failed file scan matters little.  It was a
    // three-part block about 250px tall with no way to close it.
    const linkStyle: React.CSSProperties = {
      border: 'none', background: 'none', padding: 0, cursor: 'pointer',
      color: 'inherit', fontSize: 12, flexShrink: 0,
    };
    return (
      <div role="alert" data-testid="folder-scan-error" style={{
        display: 'flex', alignItems: 'center', gap: 8,
        padding: '4px 12px', fontSize: 12, lineHeight: '20px',
        borderBottom: `1px solid ${isDarkMode ? '#303030' : '#e8e8e8'}`,
        backgroundColor: isDarkMode ? '#2a1215' : '#fff2f0',
        color: isDarkMode ? '#ff7875' : '#cf1322',
      }}>
        <span
          title={`${scanError}\nFiles already loaded can still be used.`}
          style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
        >
          ⚠ Folder scan failed: {scanError}
        </span>
        <button type="button" data-testid="folder-scan-retry"
          style={{ ...linkStyle, textDecoration: 'underline' }}
          onClick={() => window.dispatchEvent(new Event('refreshFolders'))}>
          Retry
        </button>
        <button type="button" data-testid="folder-scan-dismiss" aria-label="Dismiss"
          title="Dismiss" style={linkStyle}
          onClick={() => setDismissed(scanError)}>
          ×
        </button>
      </div>
    );
  }

  const formatTime = (seconds: number): string => {
    if (seconds < 60) return `${seconds}s`;
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}m ${secs}s`;
  };

  const getProgressColor = (elapsed: number): string => {
    if (elapsed < 15) return '#52c41a'; // Green
    if (elapsed < 30) return '#faad14'; // Orange
    return '#ff4d4f'; // Red
  };

  return (
    <div style={{ 
      padding: '12px', 
      borderBottom: `1px solid ${isDarkMode ? '#303030' : '#e8e8e8'}`,
      backgroundColor: isDarkMode ? '#1f1f1f' : '#fff'
    }}>
      <div style={{ 
        display: 'flex', 
        alignItems: 'center', 
        justifyContent: 'space-between',
        marginBottom: '8px'
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          <Spin 
            indicator={<LoadingOutlined style={{ fontSize: 14 }} spin />} 
            size="small" 
          />
          <Text strong style={{ fontSize: '12px' }}>
            Scanning Folder Structure
          </Text>
        </div>
        {onCancel && (
          <Button 
            size="small" 
            type="text" 
            icon={<StopOutlined />}
            onClick={onCancel}
            style={{ 
              color: '#ff4d4f',
              fontSize: '11px',
              height: '24px',
              padding: '0 8px'
            }}
          >
            Cancel
          </Button>
        )}
      </div>
      
      {scanProgress && (
        <>
          <div style={{ 
            display: 'flex', 
            justifyContent: 'space-between', 
            fontSize: '11px',
            color: isDarkMode ? '#888' : '#666',
            marginBottom: '4px'
          }}>
            <span>{scanProgress.directories} directories</span>
            <span>{scanProgress.files} files</span>
            <span style={{ color: getProgressColor(scanProgress.elapsed) }}>
              {formatTime(scanProgress.elapsed)}
            </span>
          </div>
          
          <Progress
            percent={Math.min(100, (scanProgress.elapsed / 45) * 100)}
            size="small"
            status={scanProgress.elapsed > 30 ? 'exception' : 'active'}
            showInfo={false}
            strokeColor={getProgressColor(scanProgress.elapsed)}
          />
        </>
      )}
    </div>
  );
};
