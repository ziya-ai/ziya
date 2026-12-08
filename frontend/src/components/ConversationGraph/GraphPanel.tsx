import { listenMouseDrag } from '../../utils/mouseDrag';
import React, { useState, useCallback, useRef, useEffect } from 'react';
import { ConversationGraphView } from './GraphView';
import { toLayoutPx } from '../../utils/uiScale';
import './GraphPanel.css';

interface Props {
  projectId: string;
  chatId: string;
  onClose: () => void;
}

export function GraphPanel({ projectId, chatId, onClose }: Props) {
  const [width, setWidth] = useState(500);
  const detachRef = useRef<(() => void) | null>(null);
  useEffect(() => () => { detachRef.current?.(); }, []);

  const onResizeStart = useCallback((e: React.MouseEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    detachRef.current?.();
    const startX = e.clientX;
    const startW = width;

    const move = (ev: MouseEvent) => {
      // Pointer delta is viewport px; width is a layout length (uiScale.ts).
      const newW = Math.max(300, Math.min(800, startW + toLayoutPx(startX - ev.clientX)));
      setWidth(newW);
    };
    const end = () => { detachRef.current = null; };
    detachRef.current = listenMouseDrag(move, end, end);
  }, [width]);

  return (
    <>
      {/* Blur overlay — click to close */}
      <div className="cgp-overlay" onClick={onClose} />

      {/* Panel */}
      <div className="cgp-panel cgp-open" style={{ width }}>
        <div className="cgp-resize" onMouseDown={onResizeStart} />
        <button className="cgp-close-btn" onClick={onClose} title="Close graph panel">✕</button>
        <div className="cgp-inner">
          <ConversationGraphView
            projectId={projectId}
            chatId={chatId}
          />
        </div>
      </div>
    </>
  );
}

export default GraphPanel;
