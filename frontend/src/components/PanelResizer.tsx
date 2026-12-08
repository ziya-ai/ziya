import { listenMouseDrag } from '../utils/mouseDrag';
import React, { useState, useEffect, useRef, useCallback } from 'react';
import { useTheme } from '../context/ThemeContext';
import { layoutViewportWidth, toLayoutPx } from '../utils/uiScale';

interface PanelResizerProps {
  onResize: (newWidth: number) => void;
  isPanelCollapsed: boolean;
}

const PanelResizer: React.FC<PanelResizerProps> = ({ onResize, isPanelCollapsed }) => {
  const { isDarkMode } = useTheme();
  const [isDragging, setIsDragging] = useState(false);
  const resizerRef = useRef<HTMLDivElement>(null);
  const lastUpdateTime = useRef<number>(0);
  const animationFrameId = useRef<number | null>(null);

  const handleMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    setIsDragging(true);
  };

  // Throttled resize function using requestAnimationFrame
  const throttledResize = useCallback((newWidth: number) => {
    if (animationFrameId.current) {
      cancelAnimationFrame(animationFrameId.current);
    }

    animationFrameId.current = requestAnimationFrame(() => {
      const now = performance.now();
      // Throttle to ~60fps (16ms between updates)
      if (now - lastUpdateTime.current >= 16) {
        onResize(newWidth);
        lastUpdateTime.current = now;
      }
      animationFrameId.current = null;
    });
  }, [onResize]);

  useEffect(() => {
    if (!isDragging || isPanelCollapsed) { setIsDragging(false); return; }
    const prevCursor = document.body.style.cursor;
    const prevSelect = document.body.style.userSelect;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    const handleMouseMove = (e: MouseEvent) => {
      if (!isDragging) return;

      // Validate and sanitize the width value
      const validateWidth = (width: number): number => {
        // Minimum width
        const minWidth = 200;
        // Maximum width (80% of window or 600px, whichever is larger)
        const maxWidth = Math.max(600, layoutViewportWidth() * 0.8);
        // Ensure width is positive and within constraints
        return Math.max(minWidth, Math.min(maxWidth, Math.abs(width)));
      };

      // clientX is unzoomed viewport px; the panel width is a layout length,
      // so convert through the UI zoom (uiScale.ts) or the panel lags the cursor.
      const newWidth = validateWidth(toLayoutPx(e.clientX));

      throttledResize(newWidth);
    };

    const handleMouseUp = () => {
      setIsDragging(false);
      if (animationFrameId.current !== null) cancelAnimationFrame(animationFrameId.current);
      animationFrameId.current = null;
      document.body.style.cursor = prevCursor;
      document.body.style.userSelect = prevSelect;
    };

    const detach = listenMouseDrag(handleMouseMove, handleMouseUp, handleMouseUp);
    return () => {
      detach();
      document.body.style.cursor = prevCursor;
      document.body.style.userSelect = prevSelect;
      // Clean up any pending animation frame
      if (animationFrameId.current) {
        cancelAnimationFrame(animationFrameId.current);
        animationFrameId.current = null;
      }
    };
  }, [isDragging, isPanelCollapsed, throttledResize]);

  if (isPanelCollapsed) return null;

  return (
    <div
      ref={resizerRef}
      className={`panel-resizer ${isDragging ? 'dragging' : ''}`}
      onMouseDown={handleMouseDown}
      style={{
        position: 'fixed',
        left: 'var(--folder-panel-width)',
        top: 'var(--header-height)',
        bottom: 0,
        width: '8px',
        marginLeft: '-4px', // Center the handle on the border
        cursor: 'col-resize',
        zIndex: 100,
        backgroundColor: isDragging ? (isDarkMode ? 'rgba(255,255,255,0.2)' : 'rgba(0,0,0,0.2)') : 'transparent',
        pointerEvents: isPanelCollapsed ? 'none' : 'auto',
        transition: isDragging ? 'none' : 'background-color 0.2s, left 0.5s ease-in-out'
      }}
    />
  );
};

export default PanelResizer;
