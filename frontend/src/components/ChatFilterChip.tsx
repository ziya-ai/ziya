import React from 'react';
import Box from '@mui/material/Box';

/** One active sidebar filter, with its own remove control. */
const ChatFilterChip: React.FC<{
  testId: string;
  isDarkMode: boolean;
  onRemove: () => void;
  children: React.ReactNode;
}> = ({ testId, isDarkMode, onRemove, children }) => (
  <Box
    component="span"
    data-testid={testId}
    sx={{
      display: 'inline-flex', alignItems: 'center', gap: '4px', px: '6px', maxWidth: 190,
      borderRadius: '10px', border: '1px solid #1890ff', lineHeight: '18px',
      color: isDarkMode ? '#ddd' : '#333',
    }}
  >
    <Box component="span" sx={{
      display: 'inline-flex', alignItems: 'center', gap: '3px',
      overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
    }}>
      {children}
    </Box>
    <Box component="span" role="button" aria-label="Remove filter" onClick={onRemove}
      sx={{ cursor: 'pointer', opacity: 0.7 }}>✕</Box>
  </Box>
);

export default ChatFilterChip;
