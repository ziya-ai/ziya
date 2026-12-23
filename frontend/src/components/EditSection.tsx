import React, { useState, useRef, useEffect } from "react";
import { useActiveChat } from '../context/ActiveChatContext';
import { useConversationList } from '../context/ConversationListContext';
import { Message, ImageAttachment, DocumentAttachment } from "../utils/types";
import { useFolderContext } from "../context/FolderContext";
import { useProject } from "../context/ProjectContext";
import { Button, Tooltip, Input, Space, message, Image as AntImage } from "antd";
import { modelCapabilitiesService } from '../services/modelCapabilitiesService';
import { useSendPayload } from '../hooks/useSendPayload';
import { messageLocator, ownerProjectId, rewindMessages, patchMessage } from '../api/conversationSyncApi';
import { DocumentChip } from './FileChip';
import { persistAttachments } from '../utils/attachmentStore';
import { contentWithDocuments } from '../utils/messageBody';
import { readUnknownFileAsText } from '../utils/textSniff';
import {
    EditOutlined, CheckOutlined, CloseOutlined, SaveOutlined,
    PictureOutlined, PaperClipOutlined, DeleteOutlined
} from "@ant-design/icons";

interface EditSectionProps {
    index: number;
    isInline?: boolean;
}

export const EditSection: React.FC<EditSectionProps> = ({ index, isInline = false }) => {
    const {
        currentMessages,
        currentConversationId,
        addMessageToConversation,
        setIsStreaming,
        streamingConversations,
        addStreamingConversation,
        editingMessageIndex,
        setStreamedContentMap,
        setEditingMessageIndex,
        removeStreamingConversation,
        replaceMessages,
    } = useActiveChat();
    const { setConversations, conversations } = useConversationList();
    // Project that owns this conversation's server record (a global chat
    // lives in its home project, not the one being viewed).
    const ownerPid = () => ownerProjectId(
        conversations.find(c => c.id === currentConversationId));

    const { send } = useSendPayload();
    const [attachedImages, setAttachedImages] = useState<ImageAttachment[]>([]);
    const [attachedDocuments, setAttachedDocuments] = useState<DocumentAttachment[]>([]);
    const [editedMessage, setEditedMessage] = useState('');
    const [supportsVision, setSupportsVision] = useState(false);
    const fileInputRef = useRef<HTMLInputElement>(null);
    const textareaRef = useRef<HTMLTextAreaElement>(null);

    const { TextArea } = Input;
    const isEditing = editingMessageIndex === index;

    // Focus the textarea when editing starts
    useEffect(() => {
        if (isEditing && textareaRef.current) {
            setTimeout(() => {
                if (textareaRef.current) {
                    textareaRef.current.focus();
                }
            }, 100);
        }
    }, [isEditing]);

    // Check vision support on mount
    // Re-check whenever the model changes.  The service drops its cached
    // answer on 'modelChanged' itself; invalidating here made every human
    // message of a conversation send its own request when the conversation
    // opened (109 for a 216-message conversation).
    useEffect(() => {
        const checkVision = () => {
            modelCapabilitiesService.getCapabilities()
                .then(cap => setSupportsVision(cap.supports_vision || false))
                .catch(() => setSupportsVision(false));
        };
        checkVision();

        const onModelChanged = () => checkVision();
        window.addEventListener('modelChanged', onModelChanged);
        return () => window.removeEventListener('modelChanged', onModelChanged);
    }, []);

    // Seed the draft (text + images) when an edit SESSION starts: editing
    // flips on, or the target index / conversation changes under a mounted
    // editor.  Deliberately NOT on every currentMessages identity change:
    // ChatContext's syncWithServer runs every 30s and replaces the active
    // conversation's message array (same content, new reference).  With
    // currentMessages driving this effect, every tick re-ran it and
    // overwrote the in-progress edit with the stored content, so an edit
    // that took longer than the interval could never be completed.
    const editSessionRef = useRef<string | null>(null);
    useEffect(() => {
        if (!isEditing) {
            editSessionRef.current = null;
            return;
        }
        const sessionKey = `${currentConversationId}:${index}`;
        if (editSessionRef.current === sessionKey) return;
        editSessionRef.current = sessionKey;
        const msg = currentMessages[index];
        setAttachedImages(msg?.images || []);
        setAttachedDocuments(msg?.documents || []);
        setEditedMessage(msg?.content || '');
    }, [isEditing, index, currentConversationId, currentMessages]);

    // Process image files (from file input or drag-drop)
    const processImageFiles = async (files: FileList | File[] | null) => {
        if (!files || files.length === 0) return;

        const maxSize = 5 * 1024 * 1024; // 5MB limit
        const maxImages = 5;

        if (attachedImages.length + files.length > maxImages) {
            message.warning(`Maximum ${maxImages} images per message`);
            return;
        }

        for (let i = 0; i < files.length; i++) {
            const file = files[i];

            if (!file.type.startsWith('image/')) {
                message.error(`${file.name} is not an image file`);
                continue;
            }

            if (file.size > maxSize) {
                message.error(`${file.name} is too large (max 5MB)`);
                continue;
            }

            try {
                const reader = new FileReader();
                const imageData = await new Promise<string>((resolve, reject) => {
                    reader.onload = () => resolve(reader.result as string);
                    reader.onerror = reject;
                    reader.readAsDataURL(file);
                });

                const isSvg = file.type === 'image/svg+xml';

                // SVGs are always rasterized to PNG (LLM vision APIs only
                // accept raster formats).  Raster images are resized when
                // the long edge exceeds the model's processing limit.
                const resized = await new Promise<string>((resolve) => {
                    const resImg = new Image();
                    resImg.onload = () => {
                        const MAX_EDGE = 1568;
                        // SVGs may report 0×0 when they lack explicit dimensions
                        const w = resImg.width || (isSvg ? 1024 : 0);
                        const h = resImg.height || (isSvg ? 1024 : 0);
                        if (!isSvg && w <= MAX_EDGE && h <= MAX_EDGE) {
                            resolve(imageData);
                            return;
                        }
                        const scale = Math.max(w, h) > MAX_EDGE
                            ? MAX_EDGE / Math.max(w, h)
                            : 1;
                        const canvas = document.createElement('canvas');
                        canvas.width = Math.round(w * scale);
                        canvas.height = Math.round(h * scale);
                        const ctx = canvas.getContext('2d')!;
                        ctx.drawImage(resImg, 0, 0, canvas.width, canvas.height);
                        const outputType = file.type === 'image/jpeg' ? 'image/jpeg' : 'image/png';
                        const quality = file.type === 'image/jpeg' ? 0.85 : undefined;
                        resolve(canvas.toDataURL(outputType, quality));
                    };
                    resImg.onerror = () => resolve(imageData);
                    resImg.src = imageData;
                });

                const matches = resized.match(/^data:(.+);base64,(.+)$/);
                if (!matches) {
                    throw new Error('Invalid image data format');
                }

                const [, mediaType, data] = matches;

                const img = new Image();
                await new Promise((resolve, reject) => {
                    img.onload = resolve;
                    img.onerror = reject;
                    img.src = resized;
                });

                const attachment: ImageAttachment = {
                    data,
                    mediaType: mediaType as ImageAttachment['mediaType'],
                    filename: file.name,
                    size: file.size,
                    width: img.width,
                    height: img.height
                };

                setAttachedImages(prev => [...prev, attachment]);
                message.success(`Added ${file.name}`);
            } catch (error) {
                console.error('Error reading image:', error);
                message.error(`Failed to load ${file.name}`);
            }
        }

        if (fileInputRef.current) {
            fileInputRef.current.value = '';
        }
    };

    // Files picked with the paperclip go where a drop would send them.
    const handleImageSelect = async (event: React.ChangeEvent<HTMLInputElement>) => {
        const input = event.target;
        await ingestFiles(input.files);
        input.value = '';
    };

    // Handle drag and drop
    const handleDragOver = (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
    };

    const handleDrop = async (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        await ingestFiles(e.dataTransfer.files);
    };

    const addDocument = (filename: string, text: string) => {
        const type = filename.split('.').pop()?.toLowerCase() || 'txt';
        // Only keys the chip; uuid is not used here because it ships as ESM.
        const id = `doc-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
        setAttachedDocuments(prev => [...prev, { id, filename, text, type, chars: text.length }]);
    };

    // Route files the way the composer does: images to the image list, text
    // and extracted documents to document chips.  Drop and the paperclip both
    // come here, so the button accepts what a drop accepts.
    const ingestFiles = async (files: FileList | null) => {
        if (!files || files.length === 0) return;

        // gz/bz2/xz: a name like logs.tar.gz ends in the compression suffix;
        // the server refuses one that does not hold a tar.
        const docExts = new Set(['pdf','doc','docx','xls','xlsx','ppt','pptx','zip',
            'tar','tgz','tbz','tbz2','txz','gz','bz2','xz']);
        const textExts = new Set([
            'js', 'jsx', 'ts', 'tsx', 'py', 'rb', 'rs', 'go', 'java', 'kt', 'swift', 'c', 'cpp',
            'h', 'hpp', 'cs', 'php', 'scala', 'sh', 'bash', 'zsh', 'sql', 'html', 'htm', 'css',
            'scss', 'less', 'xml', 'json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf', 'md',
            'mdx', 'txt', 'log', 'gradle', 'groovy', 'lua', 'r', 'dart', 'ex', 'exs', 'erl',
            'hs', 'ml', 'clj', 'vim', 'tf', 'hcl', 'proto', 'graphql', 'vue', 'svelte',
            'makefile', 'dockerfile', 'bat', 'ps1', 'fish', 'rtf', 'ipynb', 'diff', 'patch',
            'drawio', 'plist', 'csv', 'tsv',
        ]);
        const textKnownFiles = new Set([
            'Makefile', 'Dockerfile', 'Gemfile', 'Rakefile', '.gitignore', '.gitattributes',
            '.env', '.npmrc', '.prettierrc', '.eslintrc', '.editorconfig', '.dockerignore',
        ]);
        const MAX_TEXT_SIZE = 5 * 1024 * 1024; // 5 MB

        const isTextFile = (file: File): boolean => {
            if (file.type.startsWith('text/')) return true;
            if (file.type === 'application/json' || file.type === 'application/xml') return true;
            if (file.type === 'application/javascript' || file.type === 'application/typescript') return true;
            if (file.type === 'application/rtf' || file.type === 'text/rtf') return true;
            const ext = file.name.split('.').pop()?.toLowerCase() || '';
            if (textExts.has(ext)) return true;
            return textKnownFiles.has(file.name);
        };

        const imageFiles: File[] = [];
        const textFiles: File[] = [];
        const documentFiles: File[] = [];
        const unknownFiles: File[] = [];
        const unsupported: string[] = [];

        for (const file of Array.from(files)) {
            const ext = file.name.split('.').pop()?.toLowerCase() || '';
            if (file.type.startsWith('image/')) imageFiles.push(file);
            else if (isTextFile(file)) textFiles.push(file);
            else if (docExts.has(ext)) documentFiles.push(file);
            else unknownFiles.push(file);
        }

        if (imageFiles.length > 0) {
            if (!supportsVision) {
                message.warning('Current model does not support image attachments');
            } else {
                await processImageFiles(imageFiles);
            }
        }

        for (const file of textFiles) {
            if (file.size > MAX_TEXT_SIZE) {
                message.warning(`${file.name} is too large (${(file.size / 1024 / 1024).toFixed(1)} MB, limit 5 MB)`);
                continue;
            }
            try {
                const content = await file.text();
                addDocument(file.name, content);
            } catch {
                message.error(`Failed to read ${file.name}`);
            }
        }

        // Last resort for a name no rule above recognised (no extension, or
        // an extension on no list): attach it when its content is text only.
        for (const file of unknownFiles) {
            try {
                const verdict = await readUnknownFileAsText(file, MAX_TEXT_SIZE);
                if (verdict.kind === 'text') {
                    addDocument(file.name, verdict.text);
                } else if (verdict.kind === 'too_large') {
                    message.warning(`${file.name} is too large (${(file.size / 1024 / 1024).toFixed(1)} MB, limit 5 MB)`);
                } else {
                    unsupported.push(file.name);
                }
            } catch {
                // Unreadable: a folder that reports a size, a file that has gone.
                unsupported.push(file.name);
            }
        }

        if (unsupported.length > 0) {
            message.warning(`Unsupported file type${unsupported.length > 1 ? 's' : ''}: ${unsupported.join(', ')}`);
        }

        for (const file of documentFiles) {
            try {
                const formData = new FormData();
                formData.append('file', file);
                const resp = await fetch('/api/extract-document', { method: 'POST', body: formData });
                if (!resp.ok) {
                    const err = await resp.json().catch(() => ({}));
                    message.error(err.message || `Failed to extract text from ${file.name}`);
                    continue;
                }
                const result = await resp.json();

                if (result.text) {
                    addDocument(result.filename, result.text);
                    message.success(`Extracted text from ${file.name}`);
                } else if (result.images && result.images.length > 0) {
                    if (!supportsVision) {
                        message.warning(
                            `${file.name} appears to be a scanned document. ` +
                            `Switch to a vision-capable model to analyze its ${result.images.length} page(s).`
                        );
                    } else {
                        const newImgs = result.images.map((img: any) => ({
                            data: img.data,
                            mediaType: img.mediaType as ImageAttachment['mediaType'],
                            filename: `${result.filename} p${img.page}`,
                            width: img.width,
                            height: img.height,
                        }));
                        setAttachedImages(prev => [...prev, ...newImgs]);
                        message.success(`Extracted ${newImgs.length} page image(s) from ${file.name}`);
                    }
                } else {
                    message.warning(`No content could be extracted from ${file.name}`);
                }
            } catch {
                message.error(`Failed to process ${file.name}`);
            }
        }
    };

    const removeImage = (imgIndex: number) => {
        setAttachedImages(prev => prev.filter((_, i) => i !== imgIndex));
    };

    const removeDocument = (docIndex: number) => {
        setAttachedDocuments(prev => prev.filter((_, i) => i !== docIndex));
    };

    // Not tied to vision: images are only one of the kinds the picker takes.
    const triggerFileInput = () => {
        fileInputRef.current?.click();
    };

    const handleEdit = () => {
        setEditingMessageIndex(index);
    };

    // An empty human message is not drawn, so saving one would hide the turn.
    const isEmptyEdit = () =>
        !editedMessage.trim() && attachedImages.length === 0 && attachedDocuments.length === 0;
    const warnEmpty = () => message.warning(
        'Nothing would be left in this message. Cancel, then mute or delete it instead.');

    const handleSave = async () => {
        if (isEmptyEdit()) { warnEmpty(); return; }
        const images = attachedImages.length > 0 ? attachedImages : null;
        // Locator and ids captured before the local rewrite below.
        const locator = messageLocator(currentMessages, index);
        const pid = ownerPid();
        const convId = currentConversationId;
        // Newly added documents get a path; saved ones come back unchanged.
        // Awaited only when there are documents, so a text edit still
        // applies at once.
        const documents = attachedDocuments.length > 0
            ? await persistAttachments(convId, attachedDocuments)
            : [];
        // Local first, so the edit appears at once and is not gated on the
        // network.  State AND IndexedDB: a state-only edit let IDB restore
        // the old text.  Documents are not a core field: bulk-sync carries
        // them to the server from this copy.
        replaceMessages(currentConversationId, msgs => msgs.map((msg, i) =>
            i === index
                ? {
                    ...msg,
                    content: editedMessage,
                    images: attachedImages.length > 0 ? attachedImages : undefined,
                    documents: documents.length > 0 ? documents : undefined,
                    _timestamp: Date.now(),  // Update timestamp to mark as modified
                }
                : msg
        ));
        setEditingMessageIndex(null);
        // In-place edit goes to the server explicitly: bulk-sync merges by id
        // and never changes an existing message's content.  Awaited so a
        // failure is reported instead of swallowed — a fire-and-forget PATCH
        // that failed left the server on the old text, which then showed up
        // in other browsers, chat_read, exports and any later full fetch.
        // 404 = chat not on the server yet; bulk-sync carries the edit up.
        const res = await patchMessage(pid, convId, locator, { content: editedMessage, images });
        if (!res.ok && res.status !== 404) {
            message.warning(
                'Edit saved here but not on the server; it may revert in another '
                + 'browser or after a reload. Try saving again.',
            );
        }
    };

    const handleCancel = () => {
        setEditingMessageIndex(null);
        setEditedMessage(currentMessages[index].content);
    };

    const handleSubmit = async () => {
        if (isEmptyEdit()) { warnEmpty(); return; }
        setEditingMessageIndex(null);
        setAttachedImages([]);
        setAttachedDocuments([]);
        // Captured before any local truncation below.
        const locator = messageLocator(currentMessages, index);
        const pid = ownerPid();
        const images = attachedImages.length > 0 ? attachedImages : null;
        const documents = attachedDocuments.length > 0
            ? await persistAttachments(currentConversationId, attachedDocuments)
            : [];

        // Clear any existing streamed content
        setStreamedContentMap(new Map());

        // Create truncated message array up to and including edited message
        const truncatedMessages = currentMessages.slice(0, index + 1);

        // Update the edited message
        truncatedMessages[index] = {
            ...truncatedMessages[index],
            content: editedMessage,
            images: attachedImages.length > 0 ? attachedImages : undefined,
            documents: documents.length > 0 ? documents : undefined,
            _timestamp: Date.now(),
            // Add a marker to indicate this message was edited and truncated
            _edited: true,
            _truncatedAfter: true
        };

        // Set conversation to just the truncated messages, persisted so IDB
        // cannot restore the pre-edit tail.
        replaceMessages(currentConversationId, () => truncatedMessages);

        addStreamingConversation(currentConversationId);
        try {
            // Server-side truncate + edit BEFORE the new answer can sync:
            // bulk-sync only adds messages, so without this the edit never
            // reaches disk, and a rewind landing after the answer would
            // remove the answer too.  404 = chat not synced yet; nothing to do.
            const rw = await rewindMessages(pid, currentConversationId, locator,
                { text: editedMessage, images });
            if (!rw.ok && rw.status !== 404) {
                console.warn('Edit: server rewind failed; the server record keeps the pre-edit history', rw.status);
            }
            const result = await send({
                messages: truncatedMessages,
                // The documents and the text, as the composer sends them;
                // a documents-only turn would otherwise send ''.
                question: contentWithDocuments(truncatedMessages[index]),
            });
            // sendPayload already adds the response to the conversation.
            void result;
        } catch (error) {
            console.error('Error sending message:', error);
            removeStreamingConversation(currentConversationId);
        } finally {
            setIsStreaming(false);
        }
    };

    return (
        <div>
            {/* If this is the inline version and we're editing this message, don't render anything */}
            {isInline && isEditing && (
                null
            )}

            {/* If we're editing and this is NOT the inline version, show full edit interface */}
            {isEditing && !isInline && (
                <div style={{ width: '100%' }}>
                    {/* Header row with sender and buttons */}
                    <div style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        marginBottom: '8px',
                        width: '100%'
                    }}>
                        <div className="message-sender">You:</div>
                        <Space>
                            <Tooltip title="Attach files (images, text, documents)">
                                <Button icon={<PaperClipOutlined />} onClick={triggerFileInput} size="small" />
                            </Tooltip>
                            <Tooltip title="Cancel editing">
                                <Button icon={<CloseOutlined />} onClick={handleCancel} size="small">
                                    Cancel
                                </Button>
                            </Tooltip>
                            <Tooltip title="Save changes to context">
                                <Button icon={<SaveOutlined />} onClick={handleSave} size="small">
                                    Save
                                </Button>
                            </Tooltip>
                            <Tooltip title="Send to model, remove newer responses">
                                <Button icon={<CheckOutlined />} onClick={handleSubmit} size="small" type="primary">
                                    Submit
                                </Button>
                            </Tooltip>
                        </Space>
                    </div>

                    {/* Attached documents, removable */}
                    {attachedDocuments.length > 0 && (
                        <div style={{
                            marginBottom: '8px',
                            display: 'flex',
                            gap: '6px',
                            flexWrap: 'wrap'
                        }}>
                            {attachedDocuments.map((doc, docIdx) => (
                                <DocumentChip key={doc.id || docIdx} doc={doc} onRemove={() => removeDocument(docIdx)} />
                            ))}
                        </div>
                    )}

                    {/* Display attached images */}
                    {attachedImages.length > 0 && (
                        <div style={{
                            marginBottom: '12px',
                            display: 'flex',
                            gap: '8px',
                            flexWrap: 'wrap'
                        }}>
                            {attachedImages.map((img, imgIndex) => (
                                <div key={imgIndex} style={{
                                    position: 'relative',
                                    display: 'inline-block'
                                }}>
                                    <AntImage
                                        src={`data:${img.mediaType};base64,${img.data}`}
                                        alt={img.filename || 'Attached image'}
                                        width={120}
                                        height={120}
                                        style={{
                                            objectFit: 'cover',
                                            borderRadius: '4px',
                                            border: '1px solid #d9d9d9'
                                        }}
                                        preview={{ mask: <PictureOutlined /> }}
                                    />
                                    <Button
                                        type="primary"
                                        danger
                                        size="small"
                                        icon={<DeleteOutlined />}
                                        onClick={() => removeImage(imgIndex)}
                                        style={{
                                            position: 'absolute',
                                            top: 4,
                                            right: 4,
                                            minWidth: '24px',
                                            height: '24px',
                                            padding: '0 4px'
                                        }}
                                    />
                                </div>
                            ))}
                        </div>
                    )}

                    {/* Full-width textarea */}
                    <TextArea
                        ref={textareaRef}
                        autoFocus
                        style={{
                            width: '100%',
                            minHeight: '100px',
                            resize: 'vertical'
                        }}
                        value={editedMessage}
                        onChange={(e) => setEditedMessage(e.target.value)}
                        autoSize={{
                            minRows: 3,
                            maxRows: 20
                        }}
                        placeholder="Edit your message..."
                        onDragOver={handleDragOver}
                        onDrop={handleDrop}
                    />

                    {/* Hidden file input for image selection */}
                    <input
                        ref={fileInputRef}
                        type="file"
                        multiple
                        style={{ display: 'none' }}
                        onChange={handleImageSelect}
                    />
                </div>
            )}

            {/* Show edit button if not editing and this is inline, OR if not editing and not inline */}
            {!isEditing && (isInline || !isEditing) && (
                <Tooltip title="Edit">
                    <Button icon={<EditOutlined />} onClick={handleEdit} />
                </Tooltip>
            )}
        </div>
    );
};

