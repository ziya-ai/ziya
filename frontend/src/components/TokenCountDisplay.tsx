import React, { useEffect, useState, useCallback, useMemo, useRef, useLayoutEffect, memo } from 'react';
import { Message } from '../utils/types';
import { useFolderContext } from "../context/FolderContext";
import { Tooltip, Spin, message, ProgressProps, Dropdown, Modal } from "antd";
import { debounce } from "lodash";
import { useTheme } from '../context/ThemeContext';
import { ModelSettings } from './ModelConfigModal';
import { useActiveChat } from '../context/ActiveChatContext';
import { useConversationList } from '../context/ConversationListContext';
import { CheckCircleOutlined, CloseCircleOutlined, DashboardOutlined } from '@ant-design/icons';
import { useResolvedModelPin } from '../hooks/useResolvedModelPin';
import { folderTotalTokens, expandCheckedKeysToFiles } from '../utils/contextTokenTotals';
import { dispatchHandoffOpen } from '../utils/handoffOpen';
import { publishPanelStatus } from '../utils/panelStatus';
import { FoldedMapIcon, TokenBreakdownBar, fmtK } from './TokenBreakdownBar';
import { HANDOFF_WARNING_RATIO, foldedSendRatio, handoffAffordance, handoffPressureTier } from '../utils/handoffPressure';
import { getHandoffState } from '../api/handoffApi';
import { elideInlineImages } from '../utils/elideInlineImages';
import { BENCH_CHANGED_EVENT, MCP_STATUS_CHANGED_EVENT } from '../hooks/useBench';
// Global request deduplication cache
const activeRequests = new Map<string, Promise<number>>();

// Muting a turn or deselecting a file shrinks the next request without
// losing anything, so the pressure warning names those first; a hand-off
// is the remedy when the work itself has outgrown the conversation.
const CONTEXT_RELIEF_HINT =
    'To free space here, mute earlier turns that no longer matter, or deselect files you are done with.';

// Post to /api/token-count and return the token_count field, or 0 on error.
// Uses the activeRequests map to dedupe concurrent identical requests.
const postTokenCount = async (
    body: Record<string, unknown>,
    cacheKey: string,
): Promise<number> => {
    if (activeRequests.has(cacheKey)) {
        console.debug('Reusing existing token count request');
        return activeRequests.get(cacheKey)!;
    }
    try {
        const requestPromise = fetch('/api/token-count', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        }).then(async (response) => {
            if (!response.ok) {
                const errorData = await response.json();
                throw new Error(errorData?.detail || 'Token count request failed');
            }
            const data = await response.json();
            const count = data?.token_count;
            if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) {
                throw new Error('Invalid token_count response');
            }
            return count;
        }).catch((error) => {
            console.warn('Error getting token count:', error);
            return 0;
        }).finally(() => activeRequests.delete(cacheKey));
        // Share the handled promise, including cleanup: no detached rejection.
        activeRequests.set(cacheKey, requestPromise);
        return requestPromise;
    } catch (error) {
        activeRequests.delete(cacheKey);
        console.warn('Error getting token count:', error);
        return 0;
    }
};

const getTokenCount = async (text: string): Promise<number> => {
    const cacheKey = `token-count-${text.length}-${text.substring(0, 100)}`;
    return postTokenCount({ text }, cacheKey);
};

// Send full message list (text + image/document metadata) to the backend so
// it can estimate tokens including inline images and document attachments.
// The base64 image `data` field is deliberately stripped — only dimensions
// and size metadata are needed for the estimate.
// `role` is sent because assistant history is not replayed as saved: the
// server rewrites tool blocks and elides inline rendered images before the
// model sees them, and the estimate must count that form.
const getTokenCountForMessages = async (messages: Message[]): Promise<number> => {
    const payloadMessages = messages
        .filter(msg => msg.muted !== true)
        .map(msg => ({
            role: msg.role,
            // Rendered-image <img> tags are display-only and can total tens of
            // MB; the server elides them anyway, so do not upload them (413).
            content: msg.role === 'assistant'
                ? elideInlineImages(msg.content || '') : (msg.content || ''),
            muted: false,
            images: (msg.images || []).map(img => ({
                width: img.width,
                height: img.height,
                size: img.size,
                mediaType: img.mediaType,
            })),
            documents: (msg.documents || []).map(doc => ({
                text: doc.text || '',
                pageImages: (doc.pageImages || []).map(img => ({
                    width: img.width,
                    height: img.height,
                    size: img.size,
                    mediaType: img.mediaType,
                })),
            })),
        }));

    // Cache key: message count + total text length + image/doc counts. Good
    // enough to dedupe concurrent identical calls without hashing payload.
    const totalText = payloadMessages.reduce((n, m) => n + m.content.length, 0);
    const totalImages = payloadMessages.reduce((n, m) => n + m.images.length, 0);
    const totalDocs = payloadMessages.reduce((n, m) => n + m.documents.length, 0);
    const cacheKey = `token-count-msgs-${payloadMessages.length}-${totalText}-${totalImages}-${totalDocs}`;

    return postTokenCount({ messages: payloadMessages }, cacheKey);
};

export const TokenCountDisplay = memo(() => {
    const [containerWidth, setContainerWidth] = useState(0);
    const tokenCalculationTimeoutRef = useRef<NodeJS.Timeout | null>(null);
    const { folders, checkedKeys, getFolderTokenCount, accurateTokenCounts } = useFolderContext();
    const { currentMessages, currentConversationId, isStreaming } = useActiveChat();
    // Closures below read the messages through this ref and never name the
    // variable.  Every closure of one render shares one scope, and memoised
    // callbacks kept from older renders chain those scopes together, so a
    // captured message array is held once per link, for the life of the tab.
    const messagesRef = useRef(currentMessages);
    messagesRef.current = currentMessages;
    const { currentFolderId, folders: chatFolders, folderFileSelections } = useConversationList();
    const [totalTokenCount, setTotalTokenCount] = useState(0);
    // Server-side context pressure: the fraction of the limit the provider
    // actually billed on the last turn (design/conversation-handoff.md).
    // Refreshed when a stream ends or the conversation changes.  It can run
    // ahead of the client estimate when a turn's tool results grew the
    // submitted context, so the Hand off affordance gates on max(client, server).
    const [serverPressure, setServerPressure] = useState<number | null>(null);
    // The same turn as SENT, after the tributary fold.  serverPressure counts
    // the conversation as if nothing were folded; this is the smaller prompt
    // the provider received once folding starts.
    const [sentPressure, setSentPressure] = useState<number | null>(null);
    // A living draft also earns the affordance, below the pressure gate.
    const [hasHandoffDraft, setHasHandoffDraft] = useState(false);
    useEffect(() => {
        if (!currentConversationId || isStreaming) return;
        let cancelled = false;
        getHandoffState(currentConversationId)
            .then(s => {
                if (cancelled) return;
                setServerPressure(s.contextPressure ?? null);
                setSentPressure(s.sentPressure ?? null);
                setHasHandoffDraft(!!s.draft);
            })
            .catch(() => { if (!cancelled) { setServerPressure(null); setSentPressure(null); setHasHandoffDraft(false); } });
        return () => { cancelled = true; };
    }, [currentConversationId, isStreaming]);
    useEffect(() => { setServerPressure(null); setSentPressure(null); setHasHandoffDraft(false); }, [currentConversationId]);

    const [chatTokenCount, setChatTokenCount] = useState(0);
    const [isLoading, setIsLoading] = useState(false);
    const { isDarkMode } = useTheme();
    const lastMessageCount = useRef<number>(0);
    const containerRef = useRef<HTMLDivElement>(null);
    const lastMessageContent = useRef<string>('');
    const tokenDetailsRef = useRef<{ [key: string]: number }>({});
    const [modelLimits, setModelLimits] = useState<{
        token_limit: number | null;
        max_input_tokens: number;
        max_output_tokens: number;
    }>({ token_limit: null, max_input_tokens: 200000, max_output_tokens: 1024 });
    const modelCapabilitiesFetchRef = useRef<number>(0);
    // Effective model for the ACTIVE conversation. A conversation / folder /
    // project pin routes sends to a different model than the server default,
    // so the input-token ceiling has to follow the pin.
    const { pin: activeModelPin } = useResolvedModelPin();
    // Mirror of the pin for event handlers, avoiding a stale closure.
    const pinnedModelRef = useRef<string | null>(null);
    const [astEnabled, setAstEnabled] = useState(false);
    const [astTokenCount, setAstTokenCount] = useState<number>(0);
    const [astResolutions, setAstResolutions] = useState<Record<string, any>>({});
    const [astInPrompt, setAstInPrompt] = useState(false);
    const [astResolutionsLoaded, setAstResolutionsLoaded] = useState(false);
    const [currentAstResolution, setCurrentAstResolution] = useState<string>('medium');
    const [astResolutionLoading, setAstResolutionLoading] = useState(false);
    const [mcpEnabled, setMcpEnabled] = useState(false);
    const [mcpTokenCount, setMcpTokenCount] = useState(0);
    const [mcpServerCount, setMcpServerCount] = useState(0);
    // Server-side estimate of what the prompt builder will actually send:
    // files rendered with line-number prefixes, priced at the model's learned
    // ratio, plus MCP + builtin tool overhead. The tree walk above is the
    // instant first paint; this refines it. Files the server could not read
    // are listed rather than counted as zero.
    const [serverEstimate, setServerEstimate] = useState<{
        file_tokens: number; overhead_tokens: number; overhead_source: string;
        unreadable: string[]; model_key: string | null;
        conversation_files: number; conversation_file_tokens: number;
    } | null>(null);
    const estimateSeqRef = useRef(0);
    // Bumped when a placement or server changes: the tools figure moves
    // without the file selection changing.
    const [toolsRevision, setToolsRevision] = useState(0);
    const builtinServerNames = ['time', 'shell'];

    const lastMuteSignatureRef = useRef<string>('');

    // Project-scoped headers so the backend resolves the correct AST enhancer
    const getProjectHeaders = (): Record<string, string> => {
        const path = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
        return path ? { 'X-Project-Root': path } : {};
    };
    const lastTokenCalcRunRef = useRef<number>(0);
    const [cacheHealth, setCacheHealth] = useState<any>(null);
    const [showTelemetryModal, setShowTelemetryModal] = useState(false);
    // Revision counter bumped by astIndexingComplete — triggers AST re-fetch
    const [astRevision, setAstRevision] = useState(0);

    // Track project path so AST/MCP status is re-checked on project switch
    // The projectSwitched event is dispatched by ProjectContext when the
    // user selects a different project.
    const [projectPath, setProjectPath] = useState<string | null>(
        () => (window as any).__ZIYA_CURRENT_PROJECT_PATH__ || null);
    useEffect(() => {
        const handler = () =>
            setProjectPath((window as any).__ZIYA_CURRENT_PROJECT_PATH__ || null);
        window.addEventListener('projectSwitched', handler);
        return () => window.removeEventListener('projectSwitched', handler);
    }, []);

    // Re-fetch AST status when background indexing completes.
    // This fires on both fresh loads (AST finishes after mount) and
    // project switches (AST re-indexes for the new project).
    useEffect(() => {
        const handler = () => setAstRevision(r => r + 1);
        window.addEventListener('astIndexingComplete', handler);
        return () => window.removeEventListener('astIndexingComplete', handler);
    }, []);

    const tokenLimit = modelLimits.max_input_tokens || modelLimits.token_limit || 4096;
    const warningThreshold = useMemo(() => Math.floor(tokenLimit * 0.7), [tokenLimit]);
    const dangerThreshold = useMemo(() => Math.floor(tokenLimit * 0.9), [tokenLimit]);

    // Fetch AST resolutions data
    const fetchAstResolutions = useCallback(async () => {
        try {
            const response = await fetch('/api/ast/resolutions', {
                headers: getProjectHeaders(),
            });
            if (response.ok) {
                const data = await response.json();
                console.log('Fetched AST resolutions:', data.resolutions);
                setAstResolutions(data.resolutions || {});
                setCurrentAstResolution(data.current_resolution || 'medium');
                setAstResolutionsLoaded(true);

                // Update token count with the current resolution's value
                const currentResolutionData = data.resolutions?.[data.current_resolution || 'medium'];
                if (currentResolutionData?.token_count !== undefined) {
                    setAstTokenCount(currentResolutionData.token_count);
                }

                return data;
            }
        } catch (error) {
            console.debug('Could not fetch AST resolutions:', error);
        }
        return null;
    }, []);

    // Check if AST is enabled and fetch initial data
    useEffect(() => {
        let isMounted = true;
        let pollForCompletion: ReturnType<typeof setInterval> | null = null;

        const checkAstEnabled = async () => {
            try {
                const response = await fetch('/api/ast/status', {
                    headers: getProjectHeaders(),
                });
                if (response.ok) {
                    const data = await response.json();
                    if (isMounted) {
                        setAstEnabled(data.enabled === true);

                        // AST tokens only count toward input context when
                        // ZIYA_ENABLE_AST is set (--ast flag), which bakes AST
                        // into the system prompt. Otherwise it's on-demand via tools.
                        setAstInPrompt(data.ast_enabled === true && data.ast_in_prompt === true);
                        if (data.enabled === true) {
                            // Fetch resolution options first to get the correct token count
                            const resolutionData = await fetchAstResolutions();

                            // Only use the status token count if we don't have resolution data
                            if (!resolutionData && data.token_count !== undefined) {
                                setAstTokenCount(data.token_count);
                            }
                        }
                    }

                    // Set up polling if AST is indexing
                    if (isMounted && data.enabled === true && data.is_indexing && !data.is_complete) {
                        pollForCompletion = setInterval(async () => {
                            try {
                                const pollResponse = await fetch('/api/ast/status', {
                                    headers: getProjectHeaders(),
                                });
                                if (pollResponse.ok) {
                                    const pollData = await pollResponse.json();
                                    if (isMounted && pollData.token_count !== undefined) {
                                        setAstTokenCount(pollData.token_count);
                                    }
                                    if (!pollData.is_indexing || pollData.is_complete) {
                                        if (pollForCompletion) clearInterval(pollForCompletion);
                                        pollForCompletion = null;
                                    }
                                }
                            } catch (error) {
                                console.debug('Error polling AST status:', error);
                                if (pollForCompletion) clearInterval(pollForCompletion);
                                pollForCompletion = null;
                            }
                        }, 3000);
                    }
                }
            } catch (error) {
                console.debug('Could not determine AST status:', error);
                if (isMounted) {
                    setAstEnabled(false);
                }
            }
        };

        checkAstEnabled();

        return () => {
            isMounted = false;
            if (pollForCompletion) clearInterval(pollForCompletion);
        };
    }, [fetchAstResolutions, projectPath, astRevision]);

    // Check MCP status and fetch token costs
    useEffect(() => {
        let isMounted = true;

        const checkMcpStatus = async () => {
            try {
                const response = await fetch('/api/mcp/status', { headers: getProjectHeaders() });
                if (response.ok) {
                    const data = await response.json();
                    if (isMounted) {
                        const isEnabled = data.initialized && !data.disabled;
                        setMcpEnabled(isEnabled);

                        if (isEnabled && data.token_costs) {
                            // Count non-builtin servers
                            const nonBuiltinServers = Object.keys(data.servers || {}).filter(
                                name => !builtinServerNames.includes(name)
                            );
                            const hasNonBuiltinServers = nonBuiltinServers.length > 0;

                            // Only show MCP tokens if there are non-builtin servers
                            if (hasNonBuiltinServers) {
                                setMcpTokenCount((data.token_costs.breakdown?.sent_total ?? data.token_costs.enabled_tool_tokens) || 0);
                                setMcpServerCount(nonBuiltinServers.length);
                            } else {
                                setMcpTokenCount(0);
                                setMcpServerCount(0);
                            }
                        }
                    }
                }
            } catch (error) {
                console.debug('Could not fetch MCP status:', error);
            }
        };

        checkMcpStatus();

        return () => {
            isMounted = false;
        };
    }, []);

    // Re-fetch MCP token count when servers are toggled
    useEffect(() => {
        const handleMCPStatusChange = async () => {
            try {
                const response = await fetch('/api/mcp/status', { headers: getProjectHeaders() });
                if (response.ok) {
                    const data = await response.json();
                    const isEnabled = data.initialized && !data.disabled;
                    setMcpEnabled(isEnabled);

                    if (isEnabled && data.token_costs) {
                        const nonBuiltinServers = Object.keys(data.servers || {}).filter(
                            name => !builtinServerNames.includes(name)
                        );
                        if (nonBuiltinServers.length > 0) {
                            setMcpTokenCount((data.token_costs.breakdown?.sent_total ?? data.token_costs.enabled_tool_tokens) || 0);
                            setMcpServerCount(nonBuiltinServers.length);
                        } else {
                            setMcpTokenCount(0);
                            setMcpServerCount(0);
                        }
                    }
                }
            } catch (error) {
                console.debug('Could not refresh MCP status:', error);
            }
        };

        window.addEventListener('mcpStatusChanged', handleMCPStatusChange);
        return () => window.removeEventListener('mcpStatusChanged', handleMCPStatusChange);
    }, []);

    useEffect(() => {
        const bump = () => setToolsRevision(r => r + 1);
        window.addEventListener(MCP_STATUS_CHANGED_EVENT, bump);
        window.addEventListener(BENCH_CHANGED_EVENT, bump);
        return () => {
            window.removeEventListener(MCP_STATUS_CHANGED_EVENT, bump);
            window.removeEventListener(BENCH_CHANGED_EVENT, bump);
        };
    }, []);

    const handleAstResolutionChange = useCallback(async (newResolution: string) => {
        setAstResolutionLoading(true);
        console.log('AST resolution change requested:', newResolution);
        try {
            // Update the token count immediately with the estimated value for instant feedback
            if (astResolutions[newResolution]) {
                setAstTokenCount(astResolutions[newResolution].token_count);
                setCurrentAstResolution(newResolution);
            }

            // Call the API to change resolution and trigger re-indexing
            const response = await fetch('/api/ast/change-resolution', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    ...getProjectHeaders(),
                },
                body: JSON.stringify({ resolution: newResolution }),
            });

            if (response.ok) {
                message.success(`AST resolution changed to ${newResolution}. Re-indexing in progress.`);
            } else {
                throw new Error('Failed to change AST resolution');
            }
        } catch (error) {
            message.error('Failed to change AST resolution');
            // Revert the UI changes on error
            if (astResolutions[currentAstResolution]) {
                setAstTokenCount(astResolutions[currentAstResolution].token_count);
            }
        } finally {
            setAstResolutionLoading(false);
        }
    }, [astResolutions, currentAstResolution]);
    // Create menu items for AST resolution dropdown
    const astMenuItems = useMemo(() => {
        console.log('Creating AST resolution menu, resolutions loaded:', astResolutionsLoaded, 'resolutions:', astResolutions);
        if (Object.keys(astResolutions).length === 0) return [];

        return Object.entries(astResolutions).map(([key, data]: [string, any]) => ({
            key,
            label: (
                <span style={{ display: 'flex', justifyContent: 'space-between', minWidth: 120 }}>
                    <span style={{ textTransform: 'capitalize' }}>{key}</span>
                    <span style={{ color: '#666', fontSize: '11px' }}>
                        {Math.round(data.token_count / 1000)}k
                    </span>
                </span>
            ),
        }));
    }, [astResolutions, astResolutionsLoaded]);

    // Fetch cache health periodically
    const fetchCacheHealth = useCallback(async () => {
        try {
            const response = await fetch('/api/telemetry/cache-health');
            const data = await response.json();
            setCacheHealth(data);

            // Show warning if cache is broken
            if (data.health_summary && !data.health_summary.cache_working) {
                console.warn('🚨 CACHE HEALTH: Cache is not working properly');
            }
        } catch (error) {
            console.debug('Error fetching cache health:', error);
        }
    }, []);

    const handleMenuClick = ({ key }: { key: string }) => {
        console.log('Menu item clicked:', key);
        handleAstResolutionChange(key);
    };

    // Monitor container width for responsive layout
    useLayoutEffect(() => {
        if (!containerRef.current) return;

        const updateWidth = () => {
            if (containerRef.current) {
                setContainerWidth(containerRef.current.offsetWidth);
            }
        };

        // Initial measurement
        updateWidth();

        // Set up resize observer
        const resizeObserver = new ResizeObserver(updateWidth);
        resizeObserver.observe(containerRef.current);

        return () => {
            if (containerRef.current) {
                resizeObserver.unobserve(containerRef.current);
            }
            resizeObserver.disconnect();
        };
    }, []);

    // Model limits for the EFFECTIVE model of the active conversation.
    // Re-runs whenever the pin changes — including switching to a new
    // conversation, where the pin resolves to null and the ceiling must
    // fall back to the server default model.
    useEffect(() => {
        const abortController = new AbortController();
        const isMounted = { current: true };
        const pinnedModel = activeModelPin?.model ?? null;
        pinnedModelRef.current = pinnedModel;

        const fetchModelCapabilities = async () => {
            try {
                // A pinned model's ceiling comes from its own capabilities;
                // unpinned follows the server's current model + settings.
                const url = pinnedModel
                    ? '/api/model-capabilities?model=' + encodeURIComponent(pinnedModel)
                    : '/api/current-model';
                const response = await fetch(url, { signal: abortController.signal });

                if (!response.ok) {
                    throw new Error('Failed to fetch current model settings');
                }

                // Only update state if component is still mounted
                if (!isMounted.current) return;

                const data = await response.json();
                if (data?.error) throw new Error(data.error);
                // /api/model-capabilities returns the capability block
                // directly; /api/current-model nests it beside settings.
                const capabilities = pinnedModel ? data : (data.capabilities || {});
                const settings = pinnedModel ? {} : (data.settings || {});

                setModelLimits({
                    token_limit: capabilities?.token_limit || 4096,
                    max_input_tokens: settings?.max_input_tokens || capabilities?.max_input_tokens || capabilities?.token_limit || 4096,
                    max_output_tokens: settings?.max_output_tokens || capabilities?.max_output_tokens || 1024
                });

                console.debug('Model limits updated:', { pinnedModel, capabilities, settings });
            } catch (error) {
                if (error instanceof Error && error.name === 'AbortError') {
                    console.debug('Model capabilities fetch aborted');
                    return;
                }
                console.error('Failed to load model capabilities:', error);
            }
        };

        fetchModelCapabilities();

        return () => {
            isMounted.current = false;
            abortController.abort();
        };
    }, [activeModelPin?.model]);

    interface ModelSettingsEventDetail {
        settings?: ModelSettings;
        capabilities?: {
            token_limit: number;
            max_input_tokens: number;
            max_output_tokens: number;
        };
    }

    // Listen for model settings changes
    useEffect(() => {
        const handleModelSettingsChange = async (event: CustomEvent) => {
            // A pinned model's ceiling is owned by the pin effect above; a
            // global settings save must not overwrite it.
            if (pinnedModelRef.current) return;
            // CRITICAL FIX: Prevent redundant fetches when switching conversations
            const now = Date.now();
            if (now - modelCapabilitiesFetchRef.current < 2000) {
                return;
            }
            modelCapabilitiesFetchRef.current = now;
            // Debounce to prevent duplicate calls
            if (Date.now() - lastTokenCalcRunRef.current < 1000) return;
            lastTokenCalcRunRef.current = Date.now();

            try {
                const detail = event.detail;

                // Check if we have direct settings/capabilities structure
                if (detail?.settings && detail?.capabilities) {
                    const { settings, capabilities } = detail;
                    const tokenLimit = capabilities.token_limit || settings.max_input_tokens || 4096;
                    setModelLimits({
                        token_limit: tokenLimit,
                        max_input_tokens: settings.max_input_tokens || tokenLimit,
                        max_output_tokens: settings.max_output_tokens || capabilities.max_output_tokens
                    });
                    return;
                }

                // Check if we have capabilities directly on the detail (from model change)
                if (detail?.capabilities || detail?.token_limit || detail?.max_input_tokens) {
                    const tokenLimit = detail.capabilities?.token_limit || detail.token_limit || detail.max_input_tokens || 4096;
                    setModelLimits({
                        token_limit: tokenLimit,
                        max_input_tokens: detail.max_input_tokens || tokenLimit,
                        max_output_tokens: detail.max_output_tokens || detail.capabilities?.max_output_tokens
                    });
                    return;
                }

                // Fallback: fetch fresh data from API
                const response = await fetch('/api/current-model');
                if (!response.ok) throw new Error(`Failed to fetch model settings: ${response.status}`);
                const data = await response.json();

                const tokenLimit = data.capabilities?.token_limit || data.settings?.max_input_tokens || 4096;
                setModelLimits({
                    token_limit: tokenLimit,
                    max_input_tokens: data.settings.max_input_tokens || tokenLimit,
                    max_output_tokens: data.settings.max_output_tokens
                });
            } catch (error) {
                console.error('Error updating token limits:', error);
            }
        };

        window.addEventListener('modelSettingsChanged', handleModelSettingsChange as unknown as EventListener);

        return () => {
            window.removeEventListener('modelSettingsChanged', handleModelSettingsChange as unknown as EventListener);
        };
    }, [modelLimits]);

    const astCountsInTotal = astInPrompt && astEnabled;
    // Prefer the server's figures when present: the tree walk can't see files
    // under ignored directories or the prefix overhead, and mcpTokenCount omits
    // builtin tools and uses an uncalibrated tokenizer.
    const fileTokens = serverEstimate ? serverEstimate.file_tokens : totalTokenCount;
    const toolTokens = serverEstimate ? serverEstimate.overhead_tokens : (mcpEnabled && mcpServerCount > 0 ? mcpTokenCount : 0);
    const combinedTokenCount = fileTokens + chatTokenCount + (astCountsInTotal ? astTokenCount : 0) + toolTokens;
    // Budget zone: drives the bar outline and the total row's colour.  The
    // legend figures stay in the text colour — three green numbers over a
    // grey legend read as an alert when nothing was wrong.
    // The zone consults the higher of the client estimate and the server's
    // record of the last send's actual size, the same rule the Hand-off
    // affordance uses: a mis-calibrated estimate once painted the bar 20%
    // green while the provider was rejecting the send as too long.  The
    // figure SHOWN stays the estimate (it is what responds to muting); when
    // the server figure is what drove the zone, the tooltip says so.
    const pressureTier = handoffPressureTier(combinedTokenCount, tokenLimit, serverPressure);
    const budgetTier: 'ok' | 'warning' | 'danger' =
        pressureTier === 'none' ? 'ok' : pressureTier;
    const clientRatio = tokenLimit > 0 ? combinedTokenCount / tokenLimit : 0;
    const serverAboveEstimate = typeof serverPressure === 'number'
        && serverPressure > clientRatio * 1.15 && serverPressure >= HANDOFF_WARNING_RATIO;
    const zoneNote = serverAboveEstimate
        ? ` — the last send used about ${Math.round(serverPressure * 100)}% of the context; this estimate is lower than what was actually sent`
        : '';
    // Folded send: the bar measures the whole conversation (it is what
    // muting changes); when older tool output is folded the prompt sent is
    // smaller, and the bar hatches the part that was not sent.
    const foldedSent = foldedSendRatio(serverPressure, sentPressure);
    const foldNote = foldedSent !== null
        ? ` — older tool output is folded behind handles, so the last prompt sent was about ${Math.round(foldedSent * 100)}% of the context`
        : '';

    // The collapsed-panel strip (CollapsedPanelStrip) shows this breakdown
    // while the footer is unmounted; publish the figures as computed here so
    // the two surfaces cannot disagree.
    const cacheWorking: boolean | null = cacheHealth ? !!cacheHealth.health_summary?.cache_working : null;
    useEffect(() => {
        publishPanelStatus({ tokens: {
            files: fileTokens, chat: chatTokenCount, ast: astCountsInTotal ? astTokenCount : 0,
            tools: toolTokens, total: combinedTokenCount, limit: tokenLimit, cacheWorking,
            warning: budgetTier === 'warning', danger: budgetTier === 'danger',
            sentRatio: foldedSent,
        } });
    }, [fileTokens, chatTokenCount, astCountsInTotal, astTokenCount, toolTokens, combinedTokenCount, tokenLimit, cacheWorking, budgetTier, foldedSent]);

    const performTokenCalculation = useCallback(() => {
        // Pure helper so the rule is unit-tested; see utils/contextTokenTotals.ts
        // for why a path absent from the tree must still consult the server's
        // accurate count before being credited zero.
        const calculateFolderTotal = (path: string, folderData: any): number =>
            folderTotalTokens(path, folderData, accurateTokenCounts);

        console.log('Token calculation triggered');
        if (!folders) return;

        if (folders && checkedKeys.length > 0) {
            // Check if we're in a folder with folder-specific file selections
            const currentFolder = currentFolderId ? chatFolders.find(f => f.id === currentFolderId) : null;

            let total = 0;

            // Use a more efficient calculation approach
            const checkedSet = new Set(checkedKeys.map(String));
            const details: { [key: string]: number } = {};
            let accurateFileCount = 0;

            // Helper to check if a path's parent is already checked (to avoid double-counting)
            const hasCheckedParent = (path: string): boolean => {
                const parts = path.split('/');
                for (let i = parts.length - 1; i > 0; i--) {
                    const parentPath = parts.slice(0, i).join('/');
                    if (checkedSet.has(parentPath)) {
                        return true;
                    }
                }
                return false;
            };

            // Use getFolderTokenCount for each checked path
            checkedKeys.forEach(key => {
                const path = String(key);
                if (!folders) {
                    tokenDetailsRef.current = {};
                    return;
                }

                // Skip this path if its parent is already checked
                if (hasCheckedParent(path)) {
                    return;
                }

                // Use recursive calculation that matches file explorer logic
                let tokens = calculateFolderTotal(path, folders);

                // Skip tool-backed files (marked as -1) from total count
                if (tokens === -1) {
                    details[path] = -1; // Mark but don't add to total
                } else if (tokens > 0) {
                    details[path] = tokens;
                    total += tokens;
                }
            });
            // Only log token details when debugging specific issues
            // console.debug('Token count details:', details);

            tokenDetailsRef.current = details;
            setTotalTokenCount(total);

            // Log accuracy info
            if (accurateFileCount > 0 && accurateFileCount % 5 === 0) {
                console.log(`Using accurate token counts for ${accurateFileCount} files`);
            }
        } else {
            // No folders or no checked keys - reset to zero
            tokenDetailsRef.current = {};
            setTotalTokenCount(0);
        }
    }, [checkedKeys, folders, getFolderTokenCount, currentFolderId, chatFolders, folderFileSelections, accurateTokenCounts]);

    const tokenCalculationEffect = useCallback(() => {
        // Clear any existing timeout
        if (tokenCalculationTimeoutRef.current) {
            clearTimeout(tokenCalculationTimeoutRef.current);
        }

        // Schedule calculation for later - don't block UI
        tokenCalculationTimeoutRef.current = setTimeout(() => {
            performTokenCalculation();
        }, 500); // Shorter delay but still batched
    }, [performTokenCalculation]);

    useEffect(() => {
        tokenCalculationEffect();
    }, [tokenCalculationEffect]);

    // Fetch the server estimate, debounced, whenever the selection, tree,
    // effective model, or tool placement changes. It runs with no files
    // selected too: the tools figure does not depend on the selection.
    // Stale responses are dropped by sequence number.
    useEffect(() => {
        const seq = ++estimateSeqRef.current;
        const timer = setTimeout(async () => {
            try {
                const files = expandCheckedKeysToFiles((checkedKeys || []).map(String), folders as any);
                const body: Record<string, unknown> = { files };
                if (activeModelPin?.model) body.model = activeModelPin.model;
                if (currentConversationId) body.conversation_id = currentConversationId;
                const response = await fetch('/api/context-estimate', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', ...getProjectHeaders() },
                    body: JSON.stringify(body),
                });
                if (!response.ok) throw new Error(`context-estimate ${response.status}`);
                const data = await response.json();
                if (seq !== estimateSeqRef.current) return;
                setServerEstimate({
                    file_tokens: data.file_tokens ?? 0,
                    overhead_tokens: data.overhead_tokens ?? 0,
                    overhead_source: data.overhead_source ?? '',
                    unreadable: Array.isArray(data.unreadable) ? data.unreadable : [],
                    model_key: data.model_key ?? null,
                    conversation_files: Array.isArray(data.conversation_files) ? data.conversation_files.length : 0,
                    conversation_file_tokens: data.conversation_file_tokens ?? 0,
                });
            } catch (error) {
                // Leave whatever estimate we had; the tree walk remains the floor.
                console.debug('context-estimate unavailable:', error);
            }
        }, 800);
        return () => clearTimeout(timer);
    }, [checkedKeys, folders, activeModelPin?.model, currentConversationId, toolsRevision, isStreaming]);

    // Legend figures are plain bold; the budget zone is shown by the bar's
    // outline and the total row, not by colouring every number.
    const numStyle = { fontWeight: 'bold' };

    const currentConversationRef = useRef<string>('');
    const previousMessagesRef = useRef<string>('');
    const hasMessagesChanged = useCallback((messages: Message[]) => {
        // Include mute state in change detection to catch mute/unmute actions
        const activeMessages = messages.filter(msg => msg.muted !== true);
        const muteStates = messages.map(msg => msg.muted || false).join(',');
        const messagesContent = activeMessages.length > 0 ? activeMessages.map(msg => msg.content).join('\n') : '';
        const messageSignature = `${messages.length}:${activeMessages.length}:${muteStates}:${messagesContent}`;

        // Reset the previous signature when conversation changes
        if (currentConversationId !== currentConversationRef.current) {
            currentConversationRef.current = currentConversationId;
        }

        if (messageSignature !== previousMessagesRef.current) {
            previousMessagesRef.current = messageSignature;
            console.debug('Messages changed:', { length: messages.length, content: messagesContent.slice(0, 100) });
            return true;
        }
        return false;
    }, [previousMessagesRef, currentConversationId]);

    const updateChatTokens = useCallback(async () => {
        const messages = messagesRef.current;
        if (!messages || messages.length === 0) {
            setChatTokenCount(0);
            lastMessageCount.current = 0;
            lastMessageContent.current = '';
            previousMessagesRef.current = '';
            console.debug('Skipping token count update - no messages');
            setIsLoading(false);
            return;
        }

        setIsLoading(true);
        try {
            // Only count tokens for non-muted messages
            const activeMessages = messages.filter(msg => msg.muted !== true);
            console.debug('Token count calculation:', { totalMessages: messages.length, activeMessages: activeMessages.length });
            const tokens = await getTokenCountForMessages(messages);
            setChatTokenCount(tokens);
            lastMessageCount.current = messages.length;
            // Track a lightweight signature for change detection; images/docs
            // counted server-side so we don't need full text fidelity here.
            lastMessageContent.current = activeMessages.map(m => m.content).join('\n');
        } catch (error) {
            console.error('Failed to get token count:', error);
            setChatTokenCount(0);
        } finally {
            setIsLoading(false);
        }
    }, [currentMessages]);

    // update chat tokens only when messages or conversation change
    useEffect(() => {
        const messages = messagesRef.current;
        // Only log in development mode and not for routine checks
        if (process.env.NODE_ENV === 'development' &&
            (messages.length > 0 || hasMessagesChanged(messages))) {
            console.debug('Conversation or messages changed:', {
                conversationId: currentConversationId
            });
        }

        if (!currentConversationId || messages.length === 0) {
            // Silently reset token count without logging
            setChatTokenCount(0);

            lastMessageCount.current = 0;
            lastMessageContent.current = '';
            previousMessagesRef.current = '';
            return;
        }

        // Only update tokens if we have messages
        if (hasMessagesChanged(messages)) {
            console.debug('Updating chat tokens for conversation:', currentConversationId);
            // Debounce token updates to avoid blocking UI during conversation switch
            const timeoutId = setTimeout(() => {
                updateChatTokens();
            }, 1500);

            return () => clearTimeout(timeoutId);
        }
    }, [currentMessages, updateChatTokens, currentConversationId, hasMessagesChanged, isStreaming]);

    // Listen for mute changes with updated messages
    useEffect(() => {
        const handleMuteChange = (event: CustomEvent) => {
            if (event.detail?.conversationId === currentConversationId && event.detail?.updatedMessages) {
                console.log('Token counter: Received updated messages from mute event');
                // Calculate tokens directly from the updated messages
                const updatedMessages = event.detail.updatedMessages;
                getTokenCountForMessages(updatedMessages).then(tokens => setChatTokenCount(tokens));
            }
        };

        window.addEventListener('messagesMutedChanged', handleMuteChange as unknown as EventListener);
        return () => window.removeEventListener('messagesMutedChanged', handleMuteChange as unknown as EventListener);
    }, [currentConversationId]);
    // Listen for conversation updates (including mute changes)
    useEffect(() => {
        const handleConversationUpdate = () => {
            if (messagesRef.current && messagesRef.current.length > 0) {
                updateChatTokens();
            }
        };

        window.addEventListener('conversationsUpdated', handleConversationUpdate);
        return () => window.removeEventListener('conversationsUpdated', handleConversationUpdate);
    }, [currentMessages, updateChatTokens]);

    // Instead of listening to events, just recalculate whenever messages change
    // This ensures we always use the current muted state
    useEffect(() => {
        const messages = messagesRef.current;
        if (messages && messages.length > 0) {
            // Per-message id:muted pairs. The interpolations were once rewritten
            // by the inline-math preprocessor into a constant string, which made
            // this effect fire exactly once and never again on mute changes.
            const currentSignature = messages.map(m => `${m.id}:${m.muted || false}`).join('|');
            if (currentSignature !== lastMuteSignatureRef.current) {
                lastMuteSignatureRef.current = currentSignature;
                updateChatTokens();
            }
        }
    }, [currentMessages, updateChatTokens]);

    const getProgressStatus = (count: number): ProgressProps['status'] => {
        if (count >= dangerThreshold) return 'exception';
        if (count >= warningThreshold) return 'normal';
        return 'success';
    };

    // Determine if we should show the detailed total format
    const showDetailedTotal = containerWidth > 350;

    // Helper to get file token display with accuracy indicator
    const getFileTokenDisplay = () => {
        const accurateCount = Object.keys(accurateTokenCounts).length;

        // Check if we have any tool-backed files (marked as -1)
        const hasToolBackedFiles = Object.values(tokenDetailsRef.current).some(count => count === -1);

        const selectedFiles = checkedKeys.filter(key => {
            const keyStr = String(key);
            return keyStr.includes('.') && !keyStr.endsWith('/') &&
                keyStr.split('/').pop()?.includes('.');
        }).length;

        const isFullyAccurate = selectedFiles > 0 && accurateCount === selectedFiles;
        const hasAnyAccurate = accurateCount > 0;

        if (serverEstimate) {
            // Server figure is the prompt-rendered count; mark it distinctly.
            return `${fileTokens.toLocaleString()}${hasToolBackedFiles ? '(*)' : ''}✓`;
        }
        return `${fileTokens.toLocaleString()}${hasToolBackedFiles ? '(*)' : ''}${isFullyAccurate ? '✓' : (hasAnyAccurate ? '~' : '')}`;
    };

    // Build breakdown items (Files, MCP, AST, Chat)
    const breakdownItems: React.ReactElement[] = [];

    // Always show Files
    const unreadable = serverEstimate?.unreadable ?? [];
    breakdownItems.push(
        <Tooltip key="files" title={serverEstimate
            ? `Tokens from selected files as the prompt will render them (line prefixes included, ${serverEstimate.model_key || 'current model'} ratio)`
                + (serverEstimate.conversation_files > 0 ? `\n${serverEstimate.conversation_files} file(s) kept on this conversation, not checked here: ${serverEstimate.conversation_file_tokens.toLocaleString()} tokens` : '')
                + (unreadable.length ? `\n${unreadable.length} selected path(s) could not be read and are not counted: ${unreadable.slice(0, 5).join(', ')}${unreadable.length > 5 ? '…' : ''}` : '')
            : 'Tokens from selected files (tree estimate)'}>
            <span style={{ fontSize: '10px' }}>
                <i className="sw files" />files <span style={numStyle}>{getFileTokenDisplay()}</span>
                {unreadable.length > 0 && <span style={{ color: '#faad14', marginLeft: 3 }}>⚠{unreadable.length}</span>}
            </span>
        </Tooltip>
    );

    // Tools: server overhead (MCP + builtin, calibrated) when available,
    // else the legacy MCP-only figure.
    if (toolTokens > 0) {
        breakdownItems.push(
            <Tooltip key="mcp" title={serverEstimate
                ? `Tool schema + fixed system overhead (${serverEstimate.overhead_source.startsWith('learned_baseline') ? 'learned from billed usage' : 'estimated from schema size'})`
                : `MCP tool tokens from ${mcpServerCount} server${mcpServerCount !== 1 ? 's' : ''}`}>
                <span style={{ fontSize: '10px' }}>
                    <i className="sw tools" />{serverEstimate ? 'tools' : 'mcp'} <span style={numStyle}>{toolTokens.toLocaleString()}</span>
                </span>
            </Tooltip>
        );
    }

    // Chat before AST: the legend is evenly justified and wraps from the
    // trailing item on a narrow panel, so AST is the one to drop first.
    breakdownItems.push(
        <Tooltip key="chat" title="Tokens from chat history">
            <span style={{ fontSize: '10px' }}>
                <i className="sw chat" />chat <span style={numStyle}>{chatTokenCount.toLocaleString()}</span>
            </span>
        </Tooltip>
    );

    // Add AST if enabled
    if (astCountsInTotal && astTokenCount > 0) {
        const astComponent = astResolutionsLoaded ? (
            <Dropdown
                menu={{ items: astMenuItems, onClick: handleMenuClick }}
                trigger={['click']}
                disabled={astResolutionLoading}
            >
                <span style={{
                    fontSize: '10px',
                    cursor: 'pointer',
                    userSelect: 'none',
                    opacity: astResolutionLoading ? 0.6 : 1,
                    padding: '2px 4px',
                    borderRadius: '2px',
                    border: '1px solid transparent',
                    display: 'inline-block'
                }}
                    onMouseEnter={(e) => {
                        e.currentTarget.style.backgroundColor = 'rgba(0,0,0,0.05)';
                        e.currentTarget.style.borderColor = '#d9d9d9';
                    }}
                    onMouseLeave={(e) => {
                        e.currentTarget.style.backgroundColor = 'transparent';
                        e.currentTarget.style.borderColor = 'transparent';
                    }}
                >
                    <i className="sw ast" />ast <span style={numStyle}>{astTokenCount.toLocaleString()}</span>
                </span>
            </Dropdown>
        ) : (
            <span style={{ fontSize: '10px', opacity: 0.6 }}>
                <i className="sw ast" />ast <span style={numStyle}>
                    {astTokenCount.toLocaleString()}
                </span>
                {astResolutionLoading && <span style={{ marginLeft: '4px' }}>⟳</span>}
            </span>
        );

        breakdownItems.push(
            <Tooltip key="ast" title="AST tokens - click to change resolution">
                {astComponent}
            </Tooltip>
        );
    }

    // Only refresh cache health when modal is open
    useEffect(() => {
        if (!showTelemetryModal) return;

        // Fetch immediately when modal opens
        fetchCacheHealth();

        // Then refresh every 10 seconds while modal is open
        const interval = setInterval(fetchCacheHealth, 10000);

        return () => clearInterval(interval);
    }, [fetchCacheHealth, showTelemetryModal]);

    // Cache health indicator
    const cacheHealthIndicator = cacheHealth && (
        <Tooltip title={
            cacheHealth.health_summary?.cache_working ?
                `Cache Working: ${cacheHealth.global_stats?.overall_cache_efficiency?.toFixed(1)}% efficiency` :
                `⚠️ Cache Issues Detected (${cacheHealth.health_summary?.issues_detected} conversations)`
        }>
            {cacheHealth.health_summary?.cache_working ? (
                <CheckCircleOutlined style={{ marginLeft: '8px', color: '#52c41a', cursor: 'pointer' }}
                    onClick={() => setShowTelemetryModal(true)} />
            ) : (
                <CloseCircleOutlined style={{
                    marginLeft: '8px',
                    color: '#ff4d4f',
                    cursor: 'pointer',
                    animation: 'pulse 2s infinite'
                }}
                    onClick={() => setShowTelemetryModal(true)} />
            )}
        </Tooltip>
    );

    const tokenDisplay = useMemo(() => (
        <div ref={containerRef} className="token-summary" style={{
            backgroundColor: 'inherit',
            padding: '6px 2px 2px',
            transition: 'all 0.3s ease',
            boxSizing: 'border-box',
            position: 'relative'
        }}>
            {isLoading && (
                <div style={{
                    position: 'absolute',
                    top: 0,
                    left: 0,
                    right: 0,
                    bottom: 0,
                    background: 'rgba(0, 0, 0, 0.1)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    zIndex: 1,
                    transition: 'all 0.3s ease'
                }}>
                    <Spin size="small" />
                </div>
            )}
            <div style={{
                display: 'flex',
                flexDirection: 'column',
                gap: '5px',
                opacity: isLoading ? 0.5 : 1,
                transition: 'opacity 0.3s ease'
            }}>
                {/* design/visual-refresh.md: the budget bar is stacked by what is
                    spending it, and the legend carries the matching swatches.  The
                    same TokenBreakdownBar renders in the collapsed strip. */}
                <Tooltip title={`${combinedTokenCount.toLocaleString()} of ${tokenLimit.toLocaleString()} maximum input tokens used${zoneNote}${foldNote}`} mouseEnterDelay={0.5}>
                    <div>
                        <TokenBreakdownBar
                            breakdown={{ files: fileTokens, chat: chatTokenCount, tools: toolTokens,
                                ast: astCountsInTotal ? astTokenCount : 0, limit: tokenLimit }}
                            warning={budgetTier === 'warning'} danger={budgetTier === 'danger'}
                            sentRatio={foldedSent} />
                    </div>
                </Tooltip>
                <div className="ziya-tok-legend">
                    {breakdownItems}
                </div>
                <div className={`ziya-tok-total ${budgetTier}`} data-testid="token-total-row">
                    <Tooltip title={`${combinedTokenCount.toLocaleString()} of ${tokenLimit.toLocaleString()} tokens${zoneNote}${foldNote}`}>
                        <span><b>{fmtK(combinedTokenCount)}</b> / {fmtK(tokenLimit)}</span>
                    </Tooltip>
                    <span className="pct">{tokenLimit > 0 ? Math.round((combinedTokenCount / tokenLimit) * 100) : 0}%
                        {foldedSent !== null && (
                            <span className="sent" data-testid="token-sent-note" title={foldNote.replace(/^ — /, '')}> · <FoldedMapIcon /> {Math.round(foldedSent * 100)}%</span>
                        )}
                    </span>
                </div>
            </div>
        </div>
    ), [isLoading, combinedTokenCount, breakdownItems, tokenLimit, fileTokens, chatTokenCount, toolTokens,
        astCountsInTotal, astTokenCount, budgetTier, zoneNote, foldedSent, foldNote]);

    return (
        <>
            <div className="token-display-container">
                <div className="token-display" style={{ padding: '0 8px' }}>
                    {tokenDisplay}

                    {/* Add cache health and telemetry controls */}
                    <div style={{
                        display: 'flex',
                        justifyContent: 'flex-end',
                        alignItems: 'center',
                        padding: '4px 8px',
                        gap: '8px'
                    }}>
                        {/* Handoff affordance (design/conversation-handoff.md): an
                            offer once context passes the warning threshold, never
                            automatic.  Opens the same drawer as the sidebar row's
                            "Hand off…" — the one surface a user at 90% actually sees.
                            Gated on the higher of the client estimate and the provider's
                            billed figure for the last turn: the estimate sat at 52%
                            while the provider reported 79% after that turn's tool results. */}
                        {currentConversationId && (() => {
                            const aff = handoffAffordance(
                                handoffPressureTier(combinedTokenCount, tokenLimit, serverPressure),
                                hasHandoffDraft);
                            if (aff === 'none') return null;
                            const color = aff === 'danger' ? '#ff4d4f' : '#1890ff';
                            return (
                            <Tooltip title={aff === 'danger'
                                ? `Context is nearly full. ${CONTEXT_RELIEF_HINT} Or hand off to a fresh conversation — the original stays intact and searchable.`
                                : aff === 'warning'
                                    ? `Context is getting large. ${CONTEXT_RELIEF_HINT} Or review or start a handoff draft.`
                                    : 'A handoff draft is ready. Review it or hand off to a fresh conversation.'}>
                                <span
                                    role="button"
                                    data-testid="handoff-affordance"
                                    onClick={() => dispatchHandoffOpen(currentConversationId)}
                                    style={{
                                        cursor: 'pointer', fontSize: 12, lineHeight: '18px', padding: '0 8px',
                                        borderRadius: 6, whiteSpace: 'nowrap',
                                        border: `1px solid ${color}`,
                                        color,
                                    }}
                                >
                                    ⇢ Hand off…
                                </span>
                            </Tooltip>
                            );
                        })()}
                        {cacheHealthIndicator}

                        <Tooltip title="Open Telemetry Dashboard">
                            <DashboardOutlined
                                style={{ cursor: 'pointer', color: '#1890ff', fontSize: '14px' }}
                                onClick={() => setShowTelemetryModal(true)}
                            />
                        </Tooltip>
                    </div>
                </div>

                {/* Telemetry Modal */}
                <Modal
                    title="Cache & Throttling Telemetry"
                    open={showTelemetryModal}
                    onCancel={() => setShowTelemetryModal(false)}
                    width={1200}
                    footer={null}
                    styles={{
                        body: {
                            maxHeight: '70vh',
                            overflow: 'auto',
                            backgroundColor: isDarkMode ? '#141414' : '#ffffff'
                        }
                    }}
                >
                    {cacheHealth && (
                        <div>
                            {/* Health Alert */}
                            {!cacheHealth.health_summary?.cache_working && (
                                <div style={{
                                    backgroundColor: '#fff1f0',
                                    border: '1px solid #ffa39e',
                                    borderRadius: '4px',
                                    padding: '12px',
                                    marginBottom: '16px'
                                }}>
                                    <div style={{ fontWeight: 'bold', color: '#cf1322', marginBottom: '8px' }}>
                                        🚨 Cache Issues Detected
                                    </div>
                                    <div style={{ fontSize: '13px', color: '#434343' }}>
                                        {cacheHealth.health_summary.issues_detected} conversation(s) with cache problems.
                                        Caching may be disabled or broken, leading to increased throttling.
                                    </div>
                                </div>
                            )}

                            {/* Global Stats Grid */}
                            <div style={{
                                display: 'grid',
                                gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
                                gap: '16px',
                                marginBottom: '24px'
                            }}>
                                <div style={{
                                    padding: '16px',
                                    backgroundColor: isDarkMode ? '#1f1f1f' : '#fafafa',
                                    borderRadius: '4px'
                                }}>
                                    <div style={{ fontSize: '12px', color: '#8c8c8c' }}>Cache Efficiency</div>
                                    <div style={{
                                        fontSize: '24px',
                                        fontWeight: 'bold',
                                        color: cacheHealth.global_stats?.overall_cache_efficiency > 50 ? '#52c41a' : '#ff4d4f'
                                    }}>
                                        {cacheHealth.global_stats?.overall_cache_efficiency?.toFixed(1)}%
                                    </div>
                                </div>

                                <div style={{
                                    padding: '16px',
                                    backgroundColor: isDarkMode ? '#1f1f1f' : '#fafafa',
                                    borderRadius: '4px'
                                }}>
                                    <div style={{ fontSize: '12px', color: '#8c8c8c' }}>Cost Savings</div>
                                    <div style={{ fontSize: '24px', fontWeight: 'bold', color: '#52c41a' }}>
                                        {cacheHealth.global_stats?.estimated_cost_savings_pct?.toFixed(1)}%
                                    </div>
                                    <div style={{ fontSize: '11px', color: '#8c8c8c', marginTop: '4px' }}>
                                        {cacheHealth.global_stats?.total_cached_tokens?.toLocaleString()} tokens cached
                                    </div>
                                </div>

                                <div style={{
                                    padding: '16px',
                                    backgroundColor: isDarkMode ? '#1f1f1f' : '#fafafa',
                                    borderRadius: '4px'
                                }}>
                                    <div style={{ fontSize: '12px', color: '#8c8c8c' }}>Throttle Events</div>
                                    <div style={{
                                        fontSize: '24px',
                                        fontWeight: 'bold',
                                        color: cacheHealth.health_summary?.throttle_pressure === 'high' ? '#ff4d4f' :
                                            cacheHealth.health_summary?.throttle_pressure === 'medium' ? '#faad14' : '#52c41a'
                                    }}>
                                        {cacheHealth.global_stats?.total_throttle_events}
                                    </div>
                                    <div style={{ fontSize: '11px', color: '#8c8c8c', marginTop: '4px' }}>
                                        Pressure: {cacheHealth.health_summary?.throttle_pressure?.toUpperCase()}
                                    </div>
                                </div>
                            </div>

                            {/* Recent Conversations Table */}
                            <div style={{ marginTop: '24px' }}>
                                <h3>Recent Conversations</h3>
                                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '12px' }}>
                                    <thead>
                                        <tr style={{ borderBottom: '2px solid #d9d9d9' }}>
                                            <th style={{ padding: '8px', textAlign: 'left' }}>ID</th>
                                            <th style={{ padding: '8px', textAlign: 'right' }}>Iterations</th>
                                            <th style={{ padding: '8px', textAlign: 'right' }}>Fresh</th>
                                            <th style={{ padding: '8px', textAlign: 'right' }}>Cached</th>
                                            <th style={{ padding: '8px', textAlign: 'center' }}>Efficiency</th>
                                            <th style={{ padding: '8px', textAlign: 'center' }}>Throttles</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {cacheHealth.conversations?.slice(0, 10).map((conv: any) => (
                                            <tr key={conv.conversation_id} style={{
                                                borderBottom: '1px solid #f0f0f0',
                                                backgroundColor: conv.has_cache_issue ? 'rgba(255, 77, 79, 0.05)' : 'transparent'
                                            }}>
                                                <td style={{ padding: '8px' }}>
                                                    <code style={{ fontSize: '10px' }}>
                                                        {conv.conversation_id.substring(0, 12)}...
                                                    </code>
                                                </td>
                                                <td style={{ padding: '8px', textAlign: 'right' }}>{conv.iteration_count}</td>
                                                <td style={{ padding: '8px', textAlign: 'right' }}>
                                                    {conv.fresh_tokens.toLocaleString()}
                                                </td>
                                                <td style={{ padding: '8px', textAlign: 'right', color: conv.cached_tokens > 0 ? '#52c41a' : '#ff4d4f' }}>
                                                    {conv.cached_tokens.toLocaleString()}
                                                    {conv.has_cache_issue && (
                                                        <span style={{ marginLeft: '4px' }}>⚠️</span>
                                                    )}
                                                </td>
                                                <td style={{ padding: '8px', textAlign: 'center' }}>
                                                    <span style={{
                                                        color: conv.cache_efficiency > 50 ? '#52c41a' :
                                                            conv.cache_efficiency > 20 ? '#faad14' : '#ff4d4f'
                                                    }}>
                                                        {conv.cache_efficiency.toFixed(1)}%
                                                    </span>
                                                </td>
                                                <td style={{ padding: '8px', textAlign: 'center' }}>
                                                    <span style={{
                                                        color: conv.throttle_count === 0 ? '#52c41a' :
                                                            conv.throttle_count < 3 ? '#faad14' : '#ff4d4f'
                                                    }}>
                                                        {conv.throttle_count > 0 ? `${conv.throttle_count}x` : '✓'}
                                                    </span>
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    )}
                </Modal>

                <style>{`
                @keyframes pulse {
                    0%, 100% { opacity: 1; }
                    50% { opacity: 0.5; }
                }
            `}</style>
            </div>
        </>
    );
});
