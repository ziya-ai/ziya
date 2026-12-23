/**
 * A show_document block for a PDF or a whole HTML file: the document in a
 * frame, under the same caption strip as a text block (MarkdownRenderer's
 * DocumentBlock).  What each frame loads and why is in utils/documentViewer.ts.
 *
 * The frame has a fixed height the user can drag taller, and a pop-out for
 * reading at window size.  The file is read when the block is shown, so it is
 * the file as it is on disk now; an HTML file that changed since it was shown
 * says so (the caption carries its SHA-256).
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Button, Modal, Tooltip, message } from 'antd';
import { DownloadOutlined, ExpandOutlined, ExportOutlined } from '@ant-design/icons';
import { FileDragIcon } from './FileDragChip';
import {
    changedSinceShown, downloadDocument, fetchWholeDocument, type CaptionFields,
} from '../utils/documentDownload';
import {
    HTML_VIEWER_SANDBOX, buildViewerSrcDoc, pdfViewUrl, viewerNonce, type ViewerKind,
} from '../utils/documentViewer';

interface DocumentViewerProps {
    kind: ViewerKind;
    /** Caption fields; `path` is present (viewerKind checked it). */
    fields: CaptionFields;
    /** The line under the caption: saved instead when the file cannot be read. */
    body: string;
    isDarkMode: boolean;
}

function baseName(path: string): string {
    return path.replace(/\\/g, '/').split('/').filter(Boolean).pop() || path;
}

export const DocumentViewer: React.FC<DocumentViewerProps> = ({ kind, fields, body, isDarkMode }) => {
    const path = fields.path as string;
    const shownSha = fields.sha256;
    const name = baseName(path);
    const [page, setPage] = useState<{ srcDoc: string; changed: boolean } | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [popped, setPopped] = useState(false);
    const [downloading, setDownloading] = useState(false);
    const pdfUrl = useMemo(
        () => (kind === 'pdf' ? pdfViewUrl(path, (window as any).__ZIYA_CURRENT_PROJECT_PATH__) : null),
        [kind, path]);

    useEffect(() => {
        if (kind !== 'html') return undefined;
        let live = true;
        setPage(null);
        setError(null);
        fetchWholeDocument(path).then(doc => {
            if (!live) return;
            setPage({
                srcDoc: buildViewerSrcDoc(doc.text, viewerNonce()),
                changed: changedSinceShown(doc, { sha256: shownSha }),
            });
        }).catch(e => {
            if (live) setError(e instanceof Error ? e.message : String(e));
        });
        return () => { live = false; };
    }, [kind, path, shownSha]);

    const onDownload = async () => {
        if (pdfUrl) {
            // The route answers "inline"; the download attribute saves it.
            const a = document.createElement('a');
            a.href = pdfUrl;
            a.download = name;
            document.body.appendChild(a);
            try { a.click(); } finally { document.body.removeChild(a); }
            return;
        }
        setDownloading(true);
        try {
            const r = await downloadDocument(body, fields);
            if (r.kind === 'changed') {
                message.info('The file changed since it was shown; downloaded its current contents.');
            } else if (r.kind === 'shown') {
                message.warning(`Could not read ${path}${r.reason ? ` (${r.reason})` : ''}.`);
            }
        } finally {
            setDownloading(false);
        }
    };

    const border = isDarkMode ? '#30363d' : '#d0d7de';
    const frameStyle: React.CSSProperties = {
        width: '100%', height: '100%', border: 'none', display: 'block',
        // A page that sets no background assumes white.
        background: '#ffffff',
    };
    const frame = (where: 'inline' | 'popout') => {
        if (pdfUrl) {
            // Not sandboxed: Chromium does not start its PDF viewer in a sandboxed frame.
            return <iframe title={name} src={pdfUrl} style={frameStyle}
                data-testid={`document-viewer-frame-${where}`} />;
        }
        if (error) {
            return (
                <div data-testid="document-viewer-error" style={{ padding: 12, fontSize: 13 }}>
                    Could not read {path}: {error}
                </div>
            );
        }
        if (!page) return <div style={{ padding: 12, fontSize: 13, opacity: 0.7 }}>Loading {name}…</div>;
        return <iframe title={name} srcDoc={page.srcDoc} sandbox={HTML_VIEWER_SANDBOX} style={frameStyle}
            data-testid={`document-viewer-frame-${where}`} />;
    };

    const meta = [
        kind === 'pdf' ? 'PDF' : 'HTML page',
        fields.pages ? `${Number(fields.pages).toLocaleString()} pages` : '',
        fields.bytes ? `${Number(fields.bytes).toLocaleString()} bytes` : '',
        fields.sha256 ? `sha256 ${fields.sha256.slice(0, 12)}` : '',
    ].filter(Boolean).join(' · ');

    return (
        <div className="show-document show-document-viewer" data-testid="show-document"
            data-viewer={kind} style={{ border: `1px solid ${border}`, borderRadius: 6, margin: '8px 0' }}>
            <div style={{
                padding: '4px 10px', fontSize: 12, opacity: 0.85, borderBottom: `1px solid ${border}`,
                display: 'flex', alignItems: 'center', gap: 4,
            }}>
                <span style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                    <FileDragIcon path={path} />
                    <strong>{path}</strong>{meta ? ` — ${meta}` : ''}
                </span>
                <span style={{ marginLeft: 'auto', flexShrink: 0, display: 'flex', gap: 2 }}>
                    {pdfUrl && (
                        <Tooltip title="Open in a new tab">
                            <Button type="text" size="small" icon={<ExportOutlined />}
                                aria-label="Open in a new tab" data-testid="document-viewer-newtab"
                                href={pdfUrl} target="_blank" rel="noopener noreferrer" />
                        </Tooltip>
                    )}
                    <Tooltip title="Open in a larger viewer">
                        <Button type="text" size="small" icon={<ExpandOutlined />}
                            aria-label="Open in a larger viewer" data-testid="document-viewer-popout"
                            onClick={() => setPopped(true)} />
                    </Tooltip>
                    <Tooltip title="Download the file as it is on disk now">
                        <Button type="text" size="small" icon={<DownloadOutlined />}
                            aria-label="Download file" data-testid="show-document-download"
                            loading={downloading} onClick={() => { void onDownload(); }} />
                    </Tooltip>
                </span>
            </div>
            {page?.changed && (
                <div data-testid="show-document-changed" style={{ padding: '4px 12px', fontSize: 12, color: '#d48806' }}>
                    ⚠ This file has changed since it was shown; this is its current contents.
                </div>
            )}
            <div style={{
                height: 'min(75vh, 900px)', minHeight: 160, resize: 'vertical', overflow: 'hidden',
                borderRadius: '0 0 6px 6px',
            }}>
                {frame('inline')}
            </div>
            <Modal open={popped} onCancel={() => setPopped(false)} footer={null} title={path}
                width="96vw" style={{ top: 16 }} destroyOnHidden>
                <div style={{ height: 'calc(100vh - 140px)' }}>{popped ? frame('popout') : null}</div>
            </Modal>
        </div>
    );
};
