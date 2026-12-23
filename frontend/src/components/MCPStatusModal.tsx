import React, { useState, useEffect } from 'react';
import { Modal, Tag, Space, Button, Spin, Alert, Descriptions, Switch, message, Collapse, Select, Tabs, List, Empty, Tooltip, Statistic, Card, Row, Col, Divider, Typography } from 'antd';
import { useTheme } from '../context/ThemeContext';
import MCPRegistryModal from './MCPRegistryModal';
import MarkdownRenderer from './MarkdownRenderer';
import { summarizeServiceDescription } from '../utils/mcpDescriptionSummary';
import { copyJsonToClipboard, handlePlainTextCopy } from '../utils/plainTextCopy';
import { portableServerStanza } from '../utils/mcpStanza';
import { McpTokenHeading, McpTokenBreakdown, serverTokenLabel } from './McpTokenHeading';
import {
    CheckCircleOutlined,
    CloseCircleOutlined,
    ReloadOutlined,
    ToolOutlined,
    DatabaseOutlined,
    FileTextOutlined,
    CloudServerOutlined,
    CloudOutlined,
    ExperimentOutlined,
    WarningOutlined,
    SettingOutlined,
    CopyOutlined,
} from '@ant-design/icons';

const { Panel } = Collapse;
const { Option } = Select;
const { TabPane } = Tabs;
const { Text } = Typography;

/** Where a configured MCP server came from; mirrors MCPManager.get_server_sources(). */
export interface ServerSource {
    kind: 'builtin' | 'plugin' | 'config_file' | 'registry' | 'runtime' | string;
    provider?: string;
    service_id?: string;
    file?: string;
    overridden_in?: string;
    foreign_keys?: string[];
}

export function describeServerSource(src: ServerSource): string {
    switch (src.kind) {
        case 'registry':
            return `Installed from registry${src.provider ? `: ${src.provider}` : ''}`
                + (src.service_id ? ` (service ${src.service_id})` : '');
        case 'config_file':
            return 'Declared in an MCP config file (added by hand or by another tool)';
        case 'plugin':
            return `Contributed by plugin${src.provider ? `: ${src.provider}` : ''}`;
        case 'builtin':
            return src.overridden_in ? 'Built-in, with overrides from a config file' : 'Built-in';
        default:
            return 'Added at runtime (not read from a config file)';
    }
}

interface MCPStatusModalProps {
    visible: boolean;
    onClose: () => void;
    onOpenShellConfig?: () => void;
    /** Pre-expand this server's panel (opened from a Bench card back). */
    focusServer?: string;
    /** The open conversation: the token heading counts what IT sends. */
    conversationId?: string | null;
    /** Sent as X-Project-Root so the server resolves this project's bench. */
    projectPath?: string | null;
}

interface MCPServer {
    name: string;
    connected: boolean;
    resources: number;
    tools: number;
    prompts: number;
    capabilities: any;
    builtin?: boolean;
    enabled?: boolean;
    quarantined?: boolean;
    is_ondemand?: boolean;
    tool_details?: Array<{
        name: string;
        tool_name: string;
        triggers: string[];
        trigger_desc: string;
    }>;
    available_tools?: Array<{
        name: string;
        tool_name: string;
        triggers: string[];
        dependencies_met: boolean;
        missing_dependencies: string[];
        is_active: boolean;
    }>;
}

interface BuiltinToolCategory {
    name: string;
    description: string;
    enabled: boolean;
    dependencies_available: boolean;
    available_tools: string[];
    requires_dependencies?: string[];
}

interface MCPStatus {
    initialized: boolean;
    servers: Record<string, MCPServer>;
    total_servers: number;
    connected_servers: number;
    config_path?: string;
    config_exists?: boolean;
    config_search_paths?: string[];
    config_error?: string;
    config_findings?: ConfigFinding[];
    server_configs?: Record<string, { 
        enabled: boolean;
        description?: string;
        service_id?: string;
        [key: string]: any;
    }>;
    server_sources?: Record<string, ServerSource>;
    token_costs?: {
        servers: Record<string, number>;
        total_tool_tokens: number;
        enabled_tool_tokens: number;
        server_details?: Record<string, {
            total_tools: number;
            enabled_tools: number;
            enabled_tokens: number;
            tool_tokens?: Record<string, number>;
        }>;
        instructions: {
            total_instruction_tokens: number;
            enabled_models: number;
            total_models: number;
            per_model_cost: number;
        };
        breakdown?: McpTokenBreakdown;
    };
}

interface MCPTool {
    name: string;
    description: string;
    inputSchema: any;
}

interface MCPResource {
    uri: string;
    name: string;
    description?: string;
}

interface MCPPrompt {
    name: string;
    description: string;
    arguments: any[];
}

// Structured reason a server never started, from the backend preflight check.
// Present only on failure; null on a healthy server.
interface PreflightFailure {
    code: string;
    summary: string;
    detail: string;
    searched: string[];
    hint: string;
}

// A single problem with one entry in mcp_config.json. Advisory: 'warning'
// entries were handled and still work, 'error' entries do not load at all.
interface ConfigFinding {
    server: string;
    code: string;
    severity: 'error' | 'warning';
    summary: string;
    detail: string;
    line?: number | null;
    suggestion?: string | null;
}

interface ServerDetails {
    tools: MCPTool[];
    resources: MCPResource[];
    prompts: MCPPrompt[];
    logs?: string[];
    startup_stage?: string | null;
    preflight_failure?: PreflightFailure | null;
    startup_failure?: { code: string; summary: string; detail: string; hint?: string | null } | null;
}

type PermissionLevel = 'enabled' | 'disabled' | 'ask';

interface MCPPermissions {
    defaults: {
        server: PermissionLevel;
        tool: PermissionLevel;
    };
    servers: Record<string, {
        permission?: PermissionLevel;
        tools?: Record<string, {
            permission: PermissionLevel;
        }>;
    }>;
}

const MCPStatusModal: React.FC<MCPStatusModalProps> = ({ visible, onClose, onOpenShellConfig, focusServer, conversationId, projectPath }) => {
    const [status, setStatus] = useState<MCPStatus | null>(null);
    const { isDarkMode } = useTheme();
    const [builtinTools, setBuiltinTools] = useState<Record<string, BuiltinToolCategory>>({});
    const [loading, setLoading] = useState(false);
    const [showRegistry, setShowRegistry] = useState(false);
    const [toggling, setToggling] = useState<Record<string, boolean>>({});
    const [reauthorizing, setReauthorizing] = useState<Record<string, boolean>>({});
    const [signingIn, setSigningIn] = useState<Record<string, boolean>>({});
    const [permissions, setPermissions] = useState<MCPPermissions | null>(null);
    const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
    const [serverDetails, setServerDetails] = useState<Record<string, ServerDetails>>({});
    const [detailsLoading, setDetailsLoading] = useState<Record<string, boolean>>({});
    const [onDemandToolsExpanded, setOnDemandToolsExpanded] = useState(false);

    useEffect(() => {
        if (visible) {
            fetchMCPStatus();
            fetchPermissions(); // Load permissions on modal open

            // Listen for MCP status changes from other components
            const handleMCPStatusChange = () => {
                fetchPermissions();
                // Every dispatcher awaits its backend call (install, toggle,
                // reinitialize) before firing this event, and the manager
                // registers a server synchronously with its restart, so the
                // status endpoint is already current — no settle delay needed.
                fetchMCPStatus(true);
            };

            window.addEventListener('mcpStatusChanged', handleMCPStatusChange);
            return () => {
                window.removeEventListener('mcpStatusChanged', handleMCPStatusChange);
            };
        }
    }, [visible, conversationId, projectPath]);

    const fetchMCPStatus = async (silent: boolean = false) => {
        if (!silent) setLoading(true);
        try {
            const query = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
            const response = await fetch(
                '/api/mcp/status' + query,
                projectPath ? { headers: { 'X-Project-Root': projectPath } } : undefined,
            );
            if (response.ok) {
                const data = await response.json();
                console.log('MCP Status received:', data);
                console.log('Servers:', data.servers);
                console.log('Server configs:', data.server_configs);
                setStatus(data);
            } else {
                console.error('MCP status fetch failed:', response.status, response.statusText);
            }
            
            // Fetch builtin tools status
            const builtinResponse = await fetch('/api/mcp/builtin-tools/status');
            if (builtinResponse.ok) {
                const builtinData = await builtinResponse.json();
                setBuiltinTools(builtinData.categories || {});
            } else {
                console.error('Failed to fetch builtin tools status');
            }
        } catch (error) {
            console.error('Failed to fetch MCP status:', error);
        } finally {
            if (!silent) setLoading(false);
        }
    };

    const fetchPermissions = async () => {
        try {
            const response = await fetch('/api/mcp/permissions');
            if (response.ok) {
                const data = await response.json();
                setPermissions(data);
            }
        } catch (error) {
            console.error('Failed to fetch MCP permissions:', error);
        }
    };

    const reinitializeMCP = async () => {
        setLoading(true);
        try {
            const response = await fetch('/api/mcp/initialize', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
            });
            if (response.ok) {
                // Drop cached per-server details: fetchServerDetails() returns
                // early when a cache entry exists, so without this a re-run
                // after installing a missing command would keep showing the
                // old failure and read as "the retry did nothing".
                setServerDetails({});
                await fetchMCPStatus();
                window.dispatchEvent(new Event('mcpStatusChanged'));
            }
        } catch (error) {
            console.error('Failed to reinitialize MCP:', error);
        } finally {
            setLoading(false);
        }
    };

    // OAuth sign-in for a remote server.  The tab is opened before the
    // request so the browser treats it as user-initiated, then pointed at
    // the authorization URL; Ziya's /api/mcp/oauth/callback receives the
    // return and reconnects the server, which this polls for.
    const signInServer = async (serverName: string) => {
        setSigningIn(prev => ({ ...prev, [serverName]: true }));
        const tab = window.open('', '_blank');
        if (tab) tab.opener = null;
        const refresh = async () => {
            setServerDetails({});
            await fetchMCPStatus();
            window.dispatchEvent(new Event('mcpStatusChanged'));
        };
        try {
            const response = await fetch('/api/mcp/oauth/sign-in', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_name: serverName }),
            });
            const data = await response.json();
            if (data.status === 'redirect' && data.authorization_url) {
                if (tab) tab.location.href = data.authorization_url;
                else window.open(data.authorization_url, '_blank', 'noopener');
                message.info(`Approve access for ${serverName} in the new tab.`);
                const deadline = Date.now() + 5 * 60 * 1000;
                while (Date.now() < deadline) {
                    await new Promise(r => setTimeout(r, 2000));
                    const d = await fetch(`/api/mcp/servers/${encodeURIComponent(serverName)}/details`);
                    if (!d.ok) continue;
                    const det = await d.json();
                    if (det.startup_stage === 'ready') {
                        message.success(`Signed in to ${serverName}`);
                        break;
                    }
                    if (det.startup_failure && det.startup_failure.code !== 'oauth_sign_in_required') break;
                }
                await refresh();
            } else if (data.status === 'connected') {
                tab?.close();
                message.success(`${serverName} is signed in`);
                await refresh();
            } else {
                tab?.close();
                message.error(data.message || data.detail || 'Sign-in failed');
            }
        } catch (error) {
            tab?.close();
            console.error('OAuth sign-in failed:', error);
            message.error('Sign-in failed');
        } finally {
            setSigningIn(prev => ({ ...prev, [serverName]: false }));
        }
    };

    // Lift a rug-pull quarantine: accept the server's current tool
    // definitions as the new approved baseline. The backend re-scans the
    // new descriptions for injection content and refuses if any still
    // trip the scan, so this is a trust decision the user makes explicitly
    // — not an automatic recovery.
    //
    // Two-phase: a first (non-forced) attempt surfaces the backend's
    // blocking/advisory reasons in a modal; if the user confirms, a second
    // forced attempt overrides the blocking injection-pattern matches.
    const reauthorizeServer = async (serverName: string, force = false) => {
        setReauthorizing(prev => ({ ...prev, [serverName]: true }));
        try {
            const response = await fetch('/api/mcp/reauthorize-server', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_name: serverName, force }),
            });
            const result = await response.json().catch(() => ({}));
            if (response.ok && result.success) {
                const advisoryNames = Object.keys(result.advisory_tools || {});
                message.success(
                    (result.forced
                        ? `Force re-authorized ${serverName} (blocking warnings overridden)`
                        : result.message || `Re-authorized ${serverName}`) +
                    (advisoryNames.length
                        ? ` — ${advisoryNames.length} advisory-only warning(s) accepted`
                        : '')
                );
                await fetchMCPStatus();
                window.dispatchEvent(new Event('mcpStatusChanged'));
            } else if (result.can_force) {
                // Blocking injection-pattern matches remain. Surface the
                // per-tool reasons and let the user explicitly override.
                const blocking = result.blocking_tools || {};
                const advisory = result.advisory_tools || {};
                Modal.confirm({
                    title: `Re-authorize ${serverName} anyway?`,
                    icon: <WarningOutlined style={{ color: '#faad14' }} />,
                    width: 620,
                    content: (
                        <div>
                            <p style={{ marginBottom: 8 }}>
                                {result.message}
                            </p>
                            <div style={{ fontWeight: 600, color: '#cf1322' }}>
                                Blocking (injection-pattern match):
                            </div>
                            <ul style={{ marginTop: 4 }}>
                                {Object.entries(blocking).map(([tool, warns]: [string, any]) => (
                                    <li key={tool}>
                                        <b>{tool}</b>
                                        <ul>{(warns as string[]).map((w, i) => <li key={i}>{w}</li>)}</ul>
                                    </li>
                                ))}
                            </ul>
                            {Object.keys(advisory).length > 0 && (
                                <>
                                    <div style={{ fontWeight: 600, color: '#8c6b00' }}>
                                        Advisory only (accepted automatically):
                                    </div>
                                    <ul style={{ marginTop: 4 }}>
                                        {Object.entries(advisory).map(([tool, warns]: [string, any]) => (
                                            <li key={tool}><b>{tool}</b>: {(warns as string[]).join('; ')}</li>
                                        ))}
                                    </ul>
                                </>
                            )}
                            <p style={{ marginTop: 8, fontSize: 12, color: '#888' }}>
                                Only override if you have reviewed these descriptions and trust this server.
                                The override lasts until the next server restart.
                            </p>
                        </div>
                    ),
                    okText: 'Re-authorize anyway',
                    okButtonProps: { danger: true },
                    cancelText: 'Cancel',
                    onOk: () => reauthorizeServer(serverName, true),
                });
            } else {
                // Non-overridable error — surface the backend's reason.
                message.error(result.message || 'Re-authorization refused');
            }
        } catch (error) {
            message.error('Failed to re-authorize server');
            console.error('Reauthorize error:', error);
        } finally {
            setReauthorizing(prev => ({ ...prev, [serverName]: false }));
        }
    };

    const toggleServer = async (serverName: string, enabled: boolean) => {
        setToggling(prev => ({ ...prev, [serverName]: true }));
        try {
            const response = await fetch('/api/mcp/toggle-server', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    server_name: serverName,
                    enabled: enabled
                }),
            });

            if (response.ok) {
                const result = await response.json();
                if (result.success) {
                    message.success(result.message);
                    if (!enabled) {
                        // A disabled server's tool list is stale; fold its panel shut.
                        setExpandedKeys(prev => prev.filter(key => key !== serverName));
                    }
                    await fetchMCPStatus(); // Refresh status
                    window.dispatchEvent(new Event('mcpStatusChanged'));
                } else {
                    message.error(result.message || 'Failed to toggle server');
                }
            } else {
                message.error('Failed to toggle server');
            }
        } catch (error) {
            message.error('Failed to toggle server');
            console.error('Toggle error:', error);
        } finally {
            setToggling(prev => ({ ...prev, [serverName]: false }));
        }
    };

    const uninstallService = async (serverName: string) => {
        setToggling(prev => ({ ...prev, [serverName]: true }));
        try {
            const response = await fetch('/api/mcp/registry/services/uninstall', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_name: serverName }),
            });

            if (response.ok) {
                const result = await response.json();
                message.success(`Service ${serverName} uninstalled successfully`);
                await fetchMCPStatus(); // Refresh status
                window.dispatchEvent(new Event('mcpStatusChanged'));
            } else {
                const error = await response.json();
                message.error(`Failed to uninstall service: ${error.detail || 'Unknown error'}`);
            }
        } catch (error) {
            message.error('Failed to uninstall service');
            console.error('Uninstall error:', error);
        } finally {
            setToggling(prev => ({ ...prev, [serverName]: false }));
        }
    };

    const updateServerPermission = async (serverName: string, permission: PermissionLevel) => {
        try {
            const response = await fetch('/api/mcp/permissions/server', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_name: serverName, permission }),
            });
            if (response.ok) {
                message.success(`Permission for ${serverName} updated.`);
                fetchPermissions();
            } else {
                message.error('Failed to update permission.');
            }
        } catch (error) {
            message.error('Failed to update permission.');
        }
    };

    const updateToolPermission = async (serverName: string, toolName: string, permission: PermissionLevel) => {
        try {
            const response = await fetch('/api/mcp/permissions/tool', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_name: serverName, tool_name: toolName, permission }),
            });
            if (response.ok) {
                message.success(`Permission for ${toolName} updated.`);
                fetchPermissions();
                // Refresh full status so token_costs.server_details (enabled_tools, enabled_tokens) updates
                fetchMCPStatus(true);
            } else {
                message.error('Failed to update permission.');
            }
        } catch (error) {
            message.error('Failed to update permission.');
        }
    };

    // No force flag: the only refresh path is Reload Config / Re-run preflight,
    // which clears the whole serverDetails cache rather than refetching one
    // entry. A per-server force would be a second, subtly different refresh
    // path with no caller.
    const fetchServerDetails = async (serverName: string) => {
        if (serverDetails[serverName]) return; // Already fetched

        setDetailsLoading(prev => ({ ...prev, [serverName]: true }));
        try {
            const response = await fetch(`/api/mcp/servers/${serverName}/details`);
            if (response.ok) {
                const data = await response.json();
                console.log(`Fetched details for ${serverName}:`, data);
                setServerDetails(prev => ({ ...prev, [serverName]: data }));
            } else {
                console.error(`Failed to fetch details for ${serverName}: ${response.status} ${response.statusText}`);
                // Set empty details to prevent infinite loading
                setServerDetails(prev => ({ ...prev, [serverName]: { tools: [], resources: [], prompts: [], logs: [] } }));
            }
        } catch (error) {
            console.error(`Failed to fetch details for ${serverName}:`, error);
            // Set empty details to prevent infinite loading
            setServerDetails(prev => ({ ...prev, [serverName]: { tools: [], resources: [], prompts: [], logs: [] } }));
        } finally {
            setDetailsLoading(prev => ({ ...prev, [serverName]: false }));
        }
    };

    const handlePanelChange = (keys: string | string[]) => {
        const newKeys = Array.isArray(keys) ? keys : [keys];
        setExpandedKeys(newKeys);
        newKeys.forEach(key => {
            if (key) {
                fetchServerDetails(key);
            }
        });
    };

    // Opened from a Bench card: land on that server, details already loading.
    useEffect(() => {
        if (visible && focusServer) {
            setExpandedKeys([focusServer]);
            fetchServerDetails(focusServer);
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [visible, focusServer]);

    // One-line description shown beside the server name in the panel header.
    // The name itself is always shown; this used to REPLACE it whenever a
    // description existed, leaving the header with no way to tell which
    // mcp_config.json entry a panel was.
    const getServerHeadline = (serverName: string): string | null => {
        const serverConfig = status?.server_configs?.[serverName];
        // A registry install can leave an entire README in `description`;
        // the panel header needs one line, not the tool catalogue.
        const headline = summarizeServiceDescription(serverConfig?.description);
        if (headline) {
            return headline;
        }
        if (serverConfig?.service_id && serverConfig.service_id !== serverName) {
            return serverConfig.service_id;
        }
        return null;
    };

    const handleBuiltinToolToggle = async (category: string, enabled: boolean) => {
        try {
            const response = await fetch('/api/mcp/builtin-tools/toggle', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ category, enabled })
            });
            
            if (response.ok) {
                setBuiltinTools(prev => ({
                    ...prev,
                    [category]: { ...prev[category], enabled }
                }));
                message.success(`${enabled ? 'Enabled' : 'Disabled'} ${category} builtin tools`);
                window.dispatchEvent(new CustomEvent('mcpStatusChanged')); // Notify other components
            }
        } catch (error) {
            message.error('Failed to update builtin tool settings');
        }
    };

    const getConfigStatusMessage = () => {
        if (!status) return null;

        const getPathDescription = (path: string, index: number) => {
            if (path.includes('/.ziya/')) return '(user\'s home)';
            if (path.endsWith('/mcp_config.json') && !path.includes('/.ziya/')) {
                if (path.includes('/mcp_config.json') && path.split('/').length > 2) {
                    return '(project root)';
                }
                return '(current working directory)';
            }
            return '';
        };

        if (status.config_path && status.config_exists) {
            return `Using config: ${status.config_path}`;
        } else if (status.config_search_paths && status.config_search_paths.length > 0) {
            return (
                <div>
                    <div>No MCP configuration file found in search path.</div>
                    <div style={{ fontSize: '11px', opacity: 0.7, marginTop: '2px' }}>
                        Using built-in server defaults.
                    </div>
                    <div style={{ fontSize: '11px', opacity: 0.7, marginTop: '4px', wordBreak: 'break-all' }}>
                        Search path: {status.config_search_paths.map((path, index) => (
                            <div key={index} style={{ marginTop: index > 0 ? '2px' : '0' }}>
                                {index > 0 && '↓ '}
                                <code style={{
                                    backgroundColor: 'rgba(0,0,0,0.1)',
                                    padding: '1px 3px',
                                    borderRadius: '2px',
                                    fontSize: '10px',
                                    fontFamily: 'monospace'
                                }}>{path}</code>
                                <span style={{ marginLeft: '4px', fontStyle: 'italic' }}>
                                    {getPathDescription(path, index)}
                                </span>
                            </div>
                        ))}
                    </div>
                </div>
            );
        } else {
            return 'Using built-in server defaults';
        }
    };

    const formatTokenCount = (tokens: number): string => {
        if (tokens >= 1000000) {
            return `${(tokens / 1000000).toFixed(1)}M`;
        }
        if (tokens >= 1000) {
            return `${(tokens / 1000).toFixed(1)}K`;
        }
        return tokens.toString();
    };

    return (
        <Modal
            title="MCP Server Status"
            open={visible}
            onCancel={onClose}
            footer={[
                <div key="footer" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', width: '100%' }}>
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                        <Button icon={<CloudServerOutlined />} onClick={() => setShowRegistry(true)}>
                            Browse Registry
                        </Button>
                        <Tooltip title="Re-reads config from disk and reconnects all servers. This will reset any enable/disable changes made in this session.">
                            <Button icon={<ReloadOutlined />} onClick={reinitializeMCP} loading={loading}>
                                Reload Config
                            </Button>
                        </Tooltip>
                        <span style={{ fontSize: '11px', color: '#888', marginLeft: 4 }}>
                            Changes take effect immediately.
                        </span>
                    </div>
                    <Button type="primary" onClick={onClose}>
                        Done
                    </Button>
                </div>
            ]}
            width={800}
        >
            {loading ? (
                <div style={{ textAlign: 'center', padding: '40px' }}>
                    <Spin size="large" />
                </div>
            ) : status ? (
                <Space direction="vertical" style={{ width: '100%' }} size="large">
                    <Row gutter={16}>
                        <Col span={12}>
                            <Alert
                                message={`MCP System ${status.initialized ? 'Initialized' : 'Not Initialized'}`}
                                description={
                                    <div>
                                        <div>{status.connected_servers}/{status.total_servers} servers connected</div>
                                        <div style={{ fontSize: '12px', marginTop: '4px', opacity: 0.8 }}>
                                            {getConfigStatusMessage()}
                                        </div>
                                    </div>
                                }
                                type={status.initialized && status.connected_servers > 0 ? 'success' : 'warning'}
                                showIcon
                                style={{ height: '100%' }}
                            />
                        </Col>
                        <Col span={12}>
                            {status.token_costs?.breakdown && (
                                <McpTokenHeading breakdown={status.token_costs.breakdown} />
                            )}
                            {status.token_costs && !status.token_costs.breakdown && (() => {
                                const { total_tool_tokens, enabled_tool_tokens, instructions } = status.token_costs;
                                
                                // Calculate token savings from disabled servers/tools
                                const disabledTokens = total_tool_tokens - enabled_tool_tokens;
                                const savingsPercent = total_tool_tokens > 0 
                                    ? Math.round((disabledTokens / total_tool_tokens) * 100)
                                    : 0;
                                
                                // Use enabled_tool_tokens for the grand total, not total_tool_tokens
                                const grandTotal = enabled_tool_tokens + instructions.per_model_cost;
                                
                                return (
                                    <Alert
                                        message={
                                            <span>
                                                Total Context Token Usage
                                                {disabledTokens > 0 && (
                                                    <span style={{ fontSize: '12px', marginLeft: '8px', opacity: 0.7 }}>
                                                        (saving {formatTokenCount(disabledTokens)} tokens)
                                                    </span>
                                                )}
                                            </span>
                                        }
                                        description={
                                            <div>
                                                <div style={{ fontSize: '20px', fontWeight: 'bold', marginBottom: '8px' }}>
                                                    {formatTokenCount(grandTotal)} <span style={{ fontSize: '14px', fontWeight: 'normal', opacity: 0.7 }}>tokens</span>
                                                </div>
                                                <div style={{ fontSize: '12px', opacity: 0.7 }}>
                                                    <div>🔧 MCP Tools: <strong>{formatTokenCount(enabled_tool_tokens)}</strong> tokens 
                                                        {disabledTokens > 0 && (
                                                            <span style={{ opacity: 0.7 }}>
                                                                {' '}({formatTokenCount(total_tool_tokens)} total, {formatTokenCount(disabledTokens)} disabled)
                                                            </span>
                                                        )}
                                                    </div>
                                                    <div>📋 Instructions: <strong>{formatTokenCount(instructions.per_model_cost)}</strong> tokens (for current model)</div>
                                                </div>
                                            </div>
                                        }
                                        type="info"
                                        showIcon
                                        style={{ height: '100%' }}
                                    />
                                );
                            })()}
                            {!status.token_costs && (
                                <Alert
                                    message="Token Usage Unavailable"
                                    description="Token cost calculation is not available"
                                    type="warning"
                                    showIcon
                                    style={{ height: '100%' }}
                                />
                            )}
                        </Col>
                    </Row>
                    
                    {/* Config parse error banner */}
                    {status.config_error && (
                        <Alert
                            message="MCP Configuration Error"
                            description={
                                <div>
                                    <div>{status.config_error}</div>
                                    <div style={{ fontSize: '12px', marginTop: '8px', opacity: 0.8 }}>
                                        Fix the JSON syntax error and click <strong>Reload Config</strong> to retry.
                                        Only built-in servers are available until the config file is corrected.
                                    </div>
                                </div>
                            }
                            type="error"
                            showIcon
                            icon={<WarningOutlined />}
                            style={{ marginBottom: 0 }}
                        />
                    )}

                    {/* Per-entry config problems. Distinct from config_error
                        above: the file parsed, but these entries are wholly or
                        partly ignored. Without this the only symptom is a
                        configured server being silently absent. */}
                    {!!status.config_findings?.length && (
                        <Alert
                            type={status.config_findings.some(f => f.severity === 'error') ? 'error' : 'warning'}
                            showIcon
                            style={{ marginTop: '16px', marginBottom: 0 }}
                            message={
                                <span>
                                    {status.config_findings.length} problem
                                    {status.config_findings.length === 1 ? '' : 's'} in your MCP config
                                    {status.config_findings.some(f => f.severity === 'error') && (
                                        <Tag color="red" style={{ marginLeft: 8, fontSize: 10 }}>
                                            {status.config_findings.filter(f => f.severity === 'error').length} blocking
                                        </Tag>
                                    )}
                                </span>
                            }
                            description={
                                <div>
                                    <div style={{ fontSize: 12, opacity: 0.85, marginBottom: 10 }}>
                                        The file loaded, but these entries need attention.
                                    </div>
                                    {status.config_findings.map((f, i) => (
                                        <div
                                            key={`${f.server}-${f.code}-${i}`}
                                            style={{
                                                display: 'flex',
                                                gap: 10,
                                                padding: '8px 0',
                                                borderTop: i === 0 ? 'none' : `1px solid ${isDarkMode ? '#303030' : '#f0f0f0'}`,
                                            }}
                                        >
                                            <span style={{
                                                fontFamily: 'monospace',
                                                fontSize: 11,
                                                minWidth: 34,
                                                color: f.severity === 'error' ? '#ff4d4f' : '#faad14',
                                            }}>
                                                {f.line ? `L${f.line}` : '—'}
                                            </span>
                                            <div style={{ fontSize: 12.5 }}>
                                                <div style={{ marginBottom: 2 }}>
                                                    {f.server && (
                                                        <code style={{
                                                            background: isDarkMode ? '#000' : '#f5f5f5',
                                                            padding: '1px 5px',
                                                            borderRadius: 3,
                                                            marginRight: 6,
                                                        }}>
                                                            {f.server}
                                                        </code>
                                                    )}
                                                    <Text strong>{f.summary}</Text>
                                                </div>
                                                <div style={{ opacity: 0.85, lineHeight: 1.5 }}>
                                                    {f.detail}
                                                </div>
                                            </div>
                                        </div>
                                    ))}
                                    <div style={{ fontSize: 12, marginTop: 10, opacity: 0.8 }}>
                                        Edit <code>{status.config_path}</code> and click{' '}
                                        <strong>Reload Config</strong> to re-check.
                                    </div>
                                </div>
                            }
                        />
                    )}

                    {/* External servers first, then builtin tools and servers. Each
                        section is built here and emitted in that order below. */}
                    {(() => {
                    const builtinSection = (
                    <div>
                        <Divider orientation="left">
                            <Space>
                                <ExperimentOutlined />
                                Builtin Tools
                                {Object.keys(builtinTools).length > 0 && (
                                    <Tag color="blue">
                                        {Object.values(builtinTools).filter((cat: any) => cat.enabled).length} enabled
                                        {/* Also count builtin servers */}
                                        {status.servers && Object.values(status.servers).filter((s: any) => s.builtin).length > 0 && 
                                            ` + ${Object.values(status.servers).filter((s: any) => s.builtin).length} servers`}
                                    </Tag>
                                )}
                            </Space>
                        </Divider>
                        
                        {/* Render on-demand tools section */}
                        {(() => {
                            // Check if we have any on-demand tools (active or available)
                            const ondemandServer = status.servers?.['ondemand'];
                            const hasActiveTools = ondemandServer && ondemandServer.tools > 0;
                            const availableTools = ondemandServer?.available_tools || [];
                            
                            if (hasActiveTools) {
                                // Show active on-demand tools
                                const tokenCount = status.token_costs?.servers['ondemand'] || 0;
                                const toolDetails = ondemandServer.tool_details || [];
                                
                                return (
                                    <div key="ondemand" style={{ 
                                        marginBottom: 12, 
                                        padding: 16, 
                                        border: isDarkMode ? '1px solid #434343' : '1px solid #eee',
                                        borderRadius: 6,
                                        backgroundColor: isDarkMode ? '#1a1f2e' : '#f0f5ff'
                                    }}>
                                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                                            <div style={{ flex: 1 }}>
                                                <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
                                                    <strong style={{ fontSize: '14px' }}>On-demand Tools - Active</strong>
                                                    <Tag color="blue" style={{ marginLeft: 8 }}>
                                                        {ondemandServer.tools} tool{ondemandServer.tools !== 1 ? 's' : ''} loaded
                                                    </Tag>
                                                    {tokenCount > 0 && (
                                                        <Tag color="purple" style={{ marginLeft: 4 }}>
                                                            {formatTokenCount(tokenCount)} tokens
                                                        </Tag>
                                                    )}
                                                </div>
                                                <div style={{ fontSize: '12px', color: isDarkMode ? '#a0a0a0' : '#666', marginBottom: 12 }}>
                                                    Specialized tools automatically loaded based on files in context
                                                </div>
                                                {toolDetails.length > 0 && (
                                                    <div style={{ 
                                                        fontSize: '12px', 
                                                        marginTop: 8,
                                                        paddingLeft: 12,
                                                        borderLeft: `2px solid ${isDarkMode ? '#40a9ff' : '#1890ff'}`
                                                    }}>
                                                        {toolDetails.map((detail, idx) => (
                                                            <div key={idx} style={{ marginBottom: 6 }}>
                                                                <strong style={{ color: isDarkMode ? '#40a9ff' : '#1890ff' }}>{detail.name}</strong>
                                                                <div style={{ fontSize: '11px', color: isDarkMode ? '#888' : '#999', marginTop: 2 }}>
                                                                    Triggered by: <code style={{ 
                                                                        backgroundColor: isDarkMode ? '#1f1f1f' : '#f5f5f5',
                                                                        padding: '2px 6px',
                                                                        borderRadius: 3,
                                                                        fontSize: '11px'
                                                                    }}>{detail.trigger_desc}</code> file{detail.triggers.length > 1 ? 's' : ''} in context
                                                                </div>
                                                            </div>
                                                        ))}
                                                    </div>
                                                )}
                                            </div>
                                        </div>
                                    </div>
                                );
                            } else if (availableTools.length > 0) {
                                // Show compact collapsed section for available but inactive tools
                                const availableCount = availableTools.filter(t => t.dependencies_met).length;
                                const unavailableCount = availableTools.filter(t => !t.dependencies_met).length;
                                
                                return (
                                    <div key="ondemand-available" style={{ 
                                        marginBottom: 12, 
                                        padding: 12, 
                                        border: isDarkMode ? '1px solid #434343' : '1px solid #eee',
                                        borderRadius: 6,
                                        backgroundColor: isDarkMode ? '#1a1a1a' : '#fafafa'
                                    }}>
                                        <div 
                                            style={{ 
                                                display: 'flex', 
                                                alignItems: 'center', 
                                                cursor: 'pointer',
                                                fontSize: '13px'
                                            }}
                                            onClick={() => setOnDemandToolsExpanded(!onDemandToolsExpanded)}
                                        >
                                            <span style={{ marginRight: 8 }}>{onDemandToolsExpanded ? '▼' : '▶'}</span>
                                            <strong>On-demand Tools</strong>
                                            <Tag color="default" style={{ marginLeft: 8, fontSize: '11px' }}>
                                                None Active
                                            </Tag>
                                            {availableCount > 0 && (
                                                <Tag color="green" style={{ marginLeft: 4, fontSize: '11px' }}>
                                                    {availableCount} available
                                                </Tag>
                                            )}
                                            {unavailableCount > 0 && (
                                                <Tag color="orange" style={{ marginLeft: 4, fontSize: '11px' }}>
                                                    {unavailableCount} needs dependencies
                                                </Tag>
                                            )}
                                        </div>
                                        
                                        {onDemandToolsExpanded && (
                                            <div style={{ marginTop: 12, paddingLeft: 20 }}>
                                                <div style={{ fontSize: '11px', color: isDarkMode ? '#888' : '#999', marginBottom: 8 }}>
                                                    Tools automatically loaded when matching files are added to context
                                                </div>
                                                {availableTools.map((tool, idx) => (
                                                    <div key={idx} style={{ 
                                                        marginBottom: 8,
                                                        paddingBottom: 8,
                                                        borderBottom: idx < availableTools.length - 1 ? `1px solid ${isDarkMode ? '#2a2a2a' : '#e8e8e8'}` : 'none'
                                                    }}>
                                                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                                            <strong style={{ fontSize: '12px', color: isDarkMode ? '#40a9ff' : '#1890ff' }}>
                                                                {tool.name}
                                                            </strong>
                                                            {tool.dependencies_met ? (
                                                                <Tag color="green" style={{ fontSize: '10px', padding: '0 4px' }}>
                                                                    Ready
                                                                </Tag>
                                                            ) : (
                                                                <Tag color="orange" style={{ fontSize: '10px', padding: '0 4px' }}>
                                                                    Dependencies Missing
                                                                </Tag>
                                                            )}
                                                        </div>
                                                        <div style={{ fontSize: '10px', color: isDarkMode ? '#666' : '#999', marginTop: 2 }}>
                                                            Triggers: <code style={{ 
                                                                backgroundColor: isDarkMode ? '#0d0d0d' : '#f0f0f0',
                                                                padding: '1px 4px',
                                                                borderRadius: 2,
                                                                fontSize: '10px'
                                                            }}>{tool.triggers.join(', ')}</code>
                                                            {!tool.dependencies_met && (
                                                                <span style={{ marginLeft: 6, color: '#ff9800' }}>
                                                                    • Install: pip install {tool.missing_dependencies.join(' ')}
                                                                </span>
                                                            )}
                                                        </div>
                                                    </div>
                                                ))}
                                            </div>
                                        )}
                                    </div>
                                );
                            }
                            
                            return null; // No on-demand tools at all
                        })()}
                        
                        {/* Render regular builtin MCP servers (time, shell) */}
                        {status.servers && Object.entries(status.servers)
                            .filter(([name, server]: [string, any]) => server.builtin && !server.is_ondemand)
                            .map(([name, server]: [string, any]) => {
                                const isEnabled = status.server_configs?.[name]?.enabled !== false;
                                const tokenCount = status.token_costs?.servers[name] || 0;
                                
                                return (
                                    <div key={name} style={{ 
                                        marginBottom: 12, 
                                        padding: 16, 
                                        border: isDarkMode ? '1px solid #434343' : '1px solid #eee',
                                        borderRadius: 6,
                                        backgroundColor: isEnabled && server.connected ? (isDarkMode ? '#162312' : '#f6ffed') : (isDarkMode ? '#1f1f1f' : '#fafafa')
                                    }}>
                                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                                            <div style={{ flex: 1 }}>
                                                <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
                                                    <strong style={{ fontSize: '14px', textTransform: 'capitalize' }}>{name} Server</strong>
                                                    <Tag color={isEnabled && server.connected ? 'green' : (isEnabled ? 'orange' : 'default')} style={{ marginLeft: 8 }}>
                                                        {isEnabled ? (server.connected ? 'Connected' : 'Disconnected') : 'Disabled'}
                                                    </Tag>
                                                    <Tag color="purple" style={{ marginLeft: 4 }}>
                                                        <ExperimentOutlined /> Builtin Server
                                                    </Tag>
                                                    {server.tools > 0 && (
                                                        <Tag color="blue" style={{ marginLeft: 4 }}>
                                                            <ToolOutlined /> {server.tools} tool{server.tools !== 1 ? 's' : ''}
                                                        </Tag>
                                                    )}
                                                    {tokenCount > 0 && (
                                                        <Tag color="cyan" style={{ marginLeft: 4 }}>
                                                            {formatTokenCount(tokenCount)} tokens
                                                        </Tag>
                                                    )}
                                                </div>
                                                <div style={{ fontSize: '12px', color: isDarkMode ? '#a0a0a0' : '#666', marginBottom: 8 }}>
                                                    {name === 'time' ? 'Provides current date and time information' : 
                                                     name === 'shell' ? 'Execute shell commands with configurable safety controls' : 
                                                     'Built-in MCP server'}
                                                </div>
                                                {server.connected && server.tools > 0 && (
                                                    <div style={{ fontSize: '11px', color: isDarkMode ? '#888' : '#999' }}>
                                                        <Space>
                                                            <span>{server.tools} tools</span>
                                                            {server.resources > 0 && <span>• {server.resources} resources</span>}
                                                            {server.prompts > 0 && <span>• {server.prompts} prompts</span>}
                                                        </Space>
                                                    </div>
                                                )}
                                            </div>
                                            <Space>
                                                {name === 'shell' && (
                                                    <Button
                                                        size="small"
                                                        icon={<SettingOutlined />}
                                                        onClick={() => {
                                                            onOpenShellConfig?.();
                                                            onClose();
                                                        }}
                                                    >
                                                        Configure
                                                    </Button>
                                                )}
                                                <Switch
                                                    checked={isEnabled}
                                                    onChange={(checked) => toggleServer(name, checked)}
                                                    loading={toggling[name]}
                                                    size="small"
                                                />
                                            </Space>
                                        </div>
                                    </div>
                                );
                            })}
                        
                        {Object.entries(builtinTools).map(([category, config]: [string, BuiltinToolCategory]) => (
                            <div key={category} style={{ 
                                marginBottom: 12, 
                                padding: 16, 
                                border: isDarkMode ? '1px solid #434343' : '1px solid #eee',
                                borderRadius: 6,
                                backgroundColor: config.enabled ? (isDarkMode ? '#162312' : '#f6ffed') : (isDarkMode ? '#1f1f1f' : '#fafafa')
                            }}>
                                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                                    <div style={{ flex: 1 }}>
                                        <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
                                            <strong style={{ fontSize: '14px' }}>{config.name}</strong>
                                            <Tag color={config.dependencies_available ? 'green' : 'orange'} style={{ marginLeft: 8 }}>
                                                {config.dependencies_available ? 'Ready' : 'Dependencies Missing'}
                                            </Tag>
                                            <Tag color="purple" style={{ marginLeft: 4 }}>
                                                <ExperimentOutlined /> Builtin
                                            </Tag>
                                            {(() => {
                                                const tokenCount = status.token_costs?.servers[category] || 0;
                                                return tokenCount > 0 ? (
                                                    <Tag color="cyan" style={{ marginLeft: 4 }}>
                                                        {formatTokenCount(tokenCount)} tokens
                                                    </Tag>
                                                ) : null;
                                            })()}
                                        </div>
                                        <div style={{ fontSize: '12px', color: isDarkMode ? '#a0a0a0' : '#666', marginBottom: 8 }}>
                                            {config.description}
                                        </div>
                                        {config.requires_dependencies && !config.dependencies_available && (
                                            <Alert 
                                                type="warning" 
                                                message="Missing Dependencies"
                                                description={
                                                    <div>
                                                        Install with: <code>pip install {config.requires_dependencies.join(' ')}</code>
                                                    </div>
                                                }
                                                style={{ marginBottom: 8 }}
                                            />
                                        )}
                                        {config.available_tools && config.available_tools.length > 0 && (
                                            <div style={{ fontSize: '11px', color: isDarkMode ? '#888' : '#999' }}>
                                                Available tools: {config.available_tools.join(', ')}
                                            </div>
                                        )}
                                    </div>
                                    <Switch
                                        checked={config.enabled}
                                        onChange={(checked) => handleBuiltinToolToggle(category, checked)}
                                        disabled={!config.dependencies_available}
                                        size="small"
                                    />
                                </div>
                            </div>
                        ))}
                        
                        {Object.keys(builtinTools).length === 0 && 
                         (!status.servers || Object.values(status.servers)
                             .filter((s: any) => s.builtin && !s.is_ondemand).length === 0) && (
                            <Empty 
                                description="No builtin tools available" 
                                image={Empty.PRESENTED_IMAGE_SIMPLE}
                                style={{ margin: '32px 0' }}
                            />
                        )}
                    </div>
                    );

                    // External MCP Servers section
                    const externalSection = (() => {
                        // Only show MCP Servers section if there are non-builtin servers
                        const nonBuiltinServers = status.servers && status.server_configs ? 
                            Object.keys(status.server_configs).filter(name => !status.servers[name]?.builtin) : [];
                        
                        if (nonBuiltinServers.length === 0) {
                            return null; // Don't render the section if no non-builtin servers
                        }
                        
                        return (
                            <>
                    <Divider orientation="left">
                        <Space>
                            <CloudServerOutlined />
                                        External MCP Servers
                            {status.servers && (
                                <Tag color="blue">
                                                {nonBuiltinServers.length} configured
                                </Tag>
                            )}
                        </Space>
                    </Divider>
                    
                    <Collapse activeKey={expandedKeys} onChange={handlePanelChange}>
                                    {nonBuiltinServers.map(name => {
                            const server = status.servers[name] || { connected: false, resources: 0, tools: 0, prompts: 0, capabilities: {} };
                            const isEnabled = status.server_configs?.[name]?.enabled !== false;
                            const serverPermission = permissions?.servers?.[name]?.permission || permissions?.defaults?.server || 'ask';
                                        
                                        // Skip builtin servers as they're shown in builtin section
                                        if (server.builtin) return null;

                            return (
                                <Panel
                                    key={name}
                                    header={
                                        <div style={{ width: '100%', minWidth: 0 }}>
                                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12 }}>
                                            <Space style={{ minWidth: 0 }}>
                                                <Tooltip title={isEnabled ? (server.connected ? 'Connected' : 'Disconnected') : 'Disabled'}>
                                                    <span data-testid={`server-status-${name}`}
                                                          style={{ width: 8, height: 8, borderRadius: '50%', flex: 'none', display: 'inline-block',
                                                                   background: isEnabled && server.connected ? '#52c41a' : (isEnabled ? '#ff4d4f' : '#bfbfbf') }} />
                                                </Tooltip>
                                                <Text strong data-testid={`server-name-${name}`} style={{ whiteSpace: 'nowrap', flex: 'none' }}>{name}</Text>
                                                {server.quarantined && (
                                                    <>
                                                        <Tooltip title="This server's tool definitions changed since they were last approved (possible rug-pull). Its tools are excluded until you re-authorize.">
                                                            <Tag color="volcano" icon={<WarningOutlined />}>Quarantined</Tag>
                                                        </Tooltip>
                                                        <Button
                                                            size="small"
                                                            danger
                                                            icon={<ReloadOutlined />}
                                                            loading={reauthorizing[name]}
                                                            onClick={(e) => { e.stopPropagation(); reauthorizeServer(name); }}
                                                        >
                                                            Re-authorize
                                                        </Button>
                                                    </>
                                                )}
                                                {server.builtin && <Tag color="blue">built-in</Tag>}
                                                {status.server_configs?.[name]?.url && (
                                                    <Tag color="geekblue" icon={<CloudOutlined />}>
                                                        {status.server_configs[name]?.transport === 'sse' ? 'Remote (SSE)' : 'Remote'}
                                                    </Tag>
                                                )}
                                            </Space>
                                            <Space style={{ flex: 'none', whiteSpace: 'nowrap' }}>
                                                <Tag icon={<ToolOutlined />}>
                                                    {(() => {
                                                        const details = status.token_costs?.server_details?.[name];
                                                        if (details && details.enabled_tools < details.total_tools) {
                                                            return `${details.enabled_tools}/${details.total_tools} tools`;
                                                        }
                                                        return `${server.tools} tools`;
                                                    })()}
                                                </Tag>
                                                {server.resources > 0 && <Tag icon={<DatabaseOutlined />}>{server.resources} resources</Tag>}
                                                {status.token_costs?.servers[name] !== undefined && (
                                                    <Tag color={isEnabled && server.connected ? undefined : 'default'}
                                                         style={isEnabled && server.connected ? {} : { opacity: 0.5 }}>
                                                        {(() => {
                                                            // What this server sends for the open conversation.
                                                            const placed = serverTokenLabel(status.token_costs?.breakdown?.per_server?.[name]);
                                                            if (placed) return placed.text;
                                                            const details = status.token_costs?.server_details?.[name];
                                                            const totalTokens = status.token_costs!.servers[name];
                                                            if (details && details.enabled_tokens < totalTokens) {
                                                                return `${formatTokenCount(details.enabled_tokens)}/${formatTokenCount(totalTokens)} tokens`;
                                                            }
                                                            return `${formatTokenCount(totalTokens)} tokens`;
                                                        })()}
                                                    </Tag>
                                                )}
                                            </Space>
                                        </div>
                                        {(() => {
                                            const headline = getServerHeadline(name);
                                            return headline ? (
                                                // width 0 + minWidth 100%: fills the header without
                                                // widening it.  A long one-line description otherwise
                                                // sets the header's minimum width and pushes the tags
                                                // on the right past the card's edge.
                                                <Text type="secondary" ellipsis={{ tooltip: headline }}
                                                      style={{ display: 'block', width: 0, minWidth: '100%', boxSizing: 'border-box', marginTop: 4, paddingLeft: 16, fontSize: 12 }}>
                                                    {headline}
                                                </Text>
                                            ) : null;
                                        })()}
                                        </div>
                                    }
                                >
                                    <Space direction="vertical" style={{ width: '100%' }}>
                                        <Descriptions bordered size="small" column={1}>
                                            <Descriptions.Item label="Server Process">
                                                <Switch
                                                    checked={isEnabled}
                                                    onChange={(checked) => toggleServer(name, checked)}
                                                    loading={toggling[name]}
                                                    size="small"
                                                />
                                                <span style={{ marginLeft: 8 }}>{isEnabled ? 'Enabled' : 'Disabled'}</span>
                                                {isEnabled && server.tools > 0 && (() => {
                                                    const details = status.token_costs?.server_details?.[name];
                                                    const totalTools = details?.total_tools ?? server.tools;
                                                    const enabledTools = details?.enabled_tools ?? totalTools;
                                                    const disabledTools = totalTools - enabledTools;
                                                    
                                                    if (disabledTools > 0) {
                                                        return <span style={{ marginLeft: 8, fontSize: '11px', color: '#ff4d4f' }}>({enabledTools}/{totalTools} tools enabled)</span>;
                                                    }
                                                    return (
                                                        <span style={{ marginLeft: 8, fontSize: '11px', color: '#999' }}>
                                                            ({totalTools} tools, all enabled)
                                                        </span>
                                                    );
                                                })()}
                                            </Descriptions.Item>
                                            {status.server_sources?.[name] && (
                                                <Descriptions.Item label="Source">
                                                    {(() => {
                                                        const src = status.server_sources![name];
                                                        return (
                                                            <Space direction="vertical" size={2}>
                                                                <span>{describeServerSource(src)}</span>
                                                                {(src.file || src.overridden_in) && (
                                                                    <Text type="secondary" style={{ fontSize: 12 }} copyable>
                                                                        {src.file || src.overridden_in}
                                                                    </Text>
                                                                )}
                                                                {src.foreign_keys && src.foreign_keys.length > 0 && (
                                                                    <Text type="secondary" style={{ fontSize: 12 }}>
                                                                        Uses {src.foreign_keys.join(', ')}: keys Kiro, Q Developer or Claude Code
                                                                        write, so this entry was likely copied from one of their configs.
                                                                    </Text>
                                                                )}
                                                            </Space>
                                                        );
                                                    })()}
                                                </Descriptions.Item>
                                            )}
                                            {status.token_costs?.servers[name] && (
                                                <Descriptions.Item label="Context Cost">
                                                    {(() => {
                                                        const totalTokens = status.token_costs.servers[name];
                                                        const details = status.token_costs?.server_details?.[name];
                                                        const enabledTokens = details?.enabled_tokens ?? totalTokens;
                                                        const disabledTokens = totalTokens - enabledTokens;
                                                        const row = status.token_costs?.breakdown?.per_server?.[name];
                                                        const placed = row && row.placement !== 'on_hand' ? serverTokenLabel(row) : null;
                                                        
                                                        return (
                                                            <span>
                                                                <Tag color={isEnabled && server.connected && (!placed || placed.sent) ? 'blue' : 'default'}
                                                                     style={isEnabled && server.connected ? {} : { opacity: 0.5 }}>
                                                                    {placed ? placed.text : `${formatTokenCount(enabledTokens)} tokens active`}
                                                                </Tag>
                                                                {disabledTokens > 0 && (
                                                                    <Tag color="default" style={{ opacity: 0.6 }}>
                                                                        {formatTokenCount(disabledTokens)} tokens saved
                                                                    </Tag>
                                                                )}
                                                            </span>
                                                        );
                                                    })()}
                                                </Descriptions.Item>
                                            )}
                                            {!isEnabled && status.server_configs?.[name]?.registry_provider && (
                                                <Descriptions.Item label="Actions">
                                                    <Button 
                                                        type="primary" 
                                                        danger 
                                                        size="small"
                                                        onClick={() => uninstallService(name)}
                                                        loading={toggling[name]}
                                                    >
                                                        Uninstall Service
                                                    </Button>
                                                </Descriptions.Item>
                                            )}
                                        </Descriptions>
                                        {detailsLoading[name] ? <Spin /> : serverDetails[name] ? (
                                            // A server that failed to start opens on its Logs tab, where
                                            // the failure and any Sign in button are; under Tools it
                                            // showed only an empty list.
                                            <Tabs defaultActiveKey={serverDetails[name].startup_failure || serverDetails[name].preflight_failure ? 'logs' : 'tools'}>
                                                <TabPane tab={`Tools (${serverDetails[name].tools.length})`} key="tools">
                                                    <List
                                                        dataSource={serverDetails[name].tools}
                                                        renderItem={(tool: MCPTool) => {
                                                            // Default to 'enabled' if no explicit permission set
                                                            const toolPermission = permissions?.servers?.[name]?.tools?.[tool.name]?.permission || permissions?.defaults?.tool || 'enabled';
                                                            const isToolEnabled = toolPermission === 'enabled';
                                                            
                                                            // Server is enabled only if config says enabled AND it's connected
                                                            const isServerEnabled = status?.server_configs?.[name]?.enabled !== false && server.connected;
                                                            const isEffectivelyActive = isToolEnabled && isServerEnabled;
                                                            const toolTokens = status.token_costs?.server_details?.[name]?.tool_tokens?.[tool.name];
                                                            
                                                            return (
                                                                <List.Item style={{ 
                                                                    opacity: isEffectivelyActive ? 1 : 0.4,
                                                                    backgroundColor: isEffectivelyActive ? 'transparent' : (isDarkMode ? '#1a1a1a' : '#f5f5f5'),
                                                                    pointerEvents: isServerEnabled ? 'auto' : 'none',
                                                                }}>
                                                                    <List.Item.Meta
                                                                        title={
                                                                            <span style={{ textDecoration: isEffectivelyActive ? 'none' : 'line-through' }}>
                                                                                {tool.name}
                                                                                {toolTokens != null && (
                                                                                    <Tag color={isEffectivelyActive ? 'cyan' : 'default'}
                                                                                         style={{ marginLeft: 8, opacity: isEffectivelyActive ? 1 : 0.5 }}>
                                                                                        {formatTokenCount(toolTokens)} tokens
                                                                                    </Tag>
                                                                                )}
                                                                            </span>
                                                                        }
                                                                        description={
                                                                            tool.description ? (
                                                                                <div style={{ fontSize: '13px' }}>
                                                                                    <MarkdownRenderer
                                                                                        markdown={tool.description}
                                                                                        enableCodeApply={false}
                                                                                    />
                                                                                </div>
                                                                            ) : null
                                                                        }
                                                                    />
                                                                    <Space>
                                                                        <Switch
                                                                            checked={isToolEnabled}
                                                                            onChange={(checked) => updateToolPermission(name, tool.name, checked ? 'enabled' : 'disabled')}
                                                                            disabled={!isServerEnabled}
                                                                            size="small"
                                                                        />
                                                                        <span style={{ fontSize: '12px', color: !isServerEnabled ? '#888' : (isToolEnabled ? '#52c41a' : '#999') }}>
                                                                            {!isServerEnabled ? 'Server off' : (isToolEnabled ? 'Enabled' : 'Disabled')}
                                                                        </span>
                                                                    </Space>
                                                                </List.Item>
                                                            );
                                                        }}
                                                        locale={{ emptyText: <Empty description="No tools found" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
                                                    />
                                                </TabPane>
                                                <TabPane tab={`Resources (${serverDetails[name].resources.length})`} key="resources">
                                                    <List
                                                        dataSource={serverDetails[name].resources}
                                                        renderItem={(resource: MCPResource) => (
                                                            <List.Item>
                                                                <List.Item.Meta
                                                                    title={resource.name}
                                                                    description={
                                                                        resource.description ? (
                                                                            <div style={{ fontSize: '13px' }}>
                                                                                <MarkdownRenderer
                                                                                    markdown={resource.description}
                                                                                    enableCodeApply={false}
                                                                                />
                                                                                <div style={{ color: '#999', fontSize: '11px', marginTop: '4px' }}>{resource.uri}</div>
                                                                            </div>
                                                                        ) : resource.uri
                                                                    }
                                                                />
                                                            </List.Item>
                                                        )}
                                                        locale={{ emptyText: <Empty description="No resources found" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
                                                    />
                                                </TabPane>
                                                <TabPane tab={`Prompts (${serverDetails[name].prompts.length})`} key="prompts">
                                                    <List
                                                        dataSource={serverDetails[name].prompts}
                                                        renderItem={(prompt: MCPPrompt) => (
                                                            <List.Item>
                                                                <List.Item.Meta
                                                                    title={prompt.name}
                                                                    description={
                                                                        prompt.description ? (
                                                                            <div style={{ fontSize: '13px' }}>
                                                                                <MarkdownRenderer
                                                                                    markdown={prompt.description}
                                                                                    enableCodeApply={false}
                                                                                />
                                                                            </div>
                                                                        ) : null
                                                                    }
                                                                />
                                                            </List.Item>
                                                        )}
                                                        locale={{ emptyText: <Empty description="No prompts found" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
                                                    />
                                                </TabPane>
                                                <TabPane tab="Config Stanza" key="config">
                                                    <div>
                                                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
                                                            <Text type="secondary" style={{ fontSize: '12px' }}>
                                                                Configuration file: {status.config_path || '~/.ziya/mcp_config.json'}
                                                            </Text>
                                                            <Button
                                                                size="small"
                                                                icon={<CopyOutlined />}
                                                                data-testid="mcp-config-stanza-copy"
                                                                onClick={() => {
                                                                    copyJsonToClipboard(portableServerStanza(name, status.server_configs?.[name] || {})).then(ok =>
                                                                        ok ? message.success('Config stanza copied as JSON')
                                                                           : message.error('Clipboard is not available in this browser'));
                                                                }}
                                                            >
                                                                Copy
                                                            </Button>
                                                        </div>
                                                        {/* Plain text, never markdown: a selection is
                                                            rewritten to clean text/plain so a paste into
                                                            mcp_config.json cannot pick up U+00A0. */}
                                                        <pre
                                                            data-testid="mcp-config-stanza"
                                                            onCopy={handlePlainTextCopy}
                                                            style={{
                                                            backgroundColor: isDarkMode ? '#1f1f1f' : '#f5f5f5',
                                                            padding: '12px',
                                                            borderRadius: '4px',
                                                            fontSize: '12px',
                                                            overflow: 'auto',
                                                            maxHeight: '300px',
                                                            whiteSpace: 'pre',
                                                        }}>
                                                            {JSON.stringify(portableServerStanza(name, status.server_configs?.[name] || {}), null, 2)}
                                                        </pre>
                                                    </div>
                                                </TabPane>
                                                <TabPane tab="Logs" key="logs">
                                                    <div>
                                                        <Text type="secondary" style={{ fontSize: '12px', marginBottom: 8, display: 'block' }}>
                                                            Server logs (startup, errors, and recent activity)
                                                        </Text>
                                                        {/* A preflight failure means no process was ever
                                                            created, so the absence of logs is the expected
                                                            outcome rather than a fault. Explain that first,
                                                            above any log tail. */}
                                                        {serverDetails[name]?.startup_failure && !serverDetails[name]?.preflight_failure && (
                                                            <Alert
                                                                type={serverDetails[name]?.startup_failure?.code === 'oauth_sign_in_required' ? 'warning' : 'error'}
                                                                showIcon
                                                                style={{ marginBottom: 12 }}
                                                                message={serverDetails[name]?.startup_failure?.summary}
                                                                description={
                                                                    <div style={{ fontSize: 12.5 }}>
                                                                        <div>{serverDetails[name]?.startup_failure?.detail}</div>
                                                                        {serverDetails[name]?.startup_failure?.hint && (
                                                                            <div style={{ marginTop: 6 }}>{serverDetails[name]?.startup_failure?.hint}</div>
                                                                        )}
                                                                        {serverDetails[name]?.startup_failure?.code === 'oauth_sign_in_required' && (
                                                                            <Button size="small" type="primary" style={{ marginTop: 8 }}
                                                                                loading={!!signingIn[name]}
                                                                                data-testid="mcp-oauth-sign-in"
                                                                                onClick={() => signInServer(name)}>
                                                                                Sign in
                                                                            </Button>
                                                                        )}
                                                                    </div>
                                                                }
                                                            />
                                                        )}
                                                        {serverDetails[name]?.preflight_failure && (
                                                            <div style={{
                                                                border: `1px solid ${isDarkMode ? '#7a2626' : '#ffccc7'}`,
                                                                borderRadius: 6,
                                                                overflow: 'hidden',
                                                                marginBottom: 12,
                                                            }}>
                                                                <div style={{
                                                                    background: isDarkMode ? '#2b1416' : '#fff2f0',
                                                                    borderLeft: '3px solid #ff4d4f',
                                                                    padding: '12px 14px',
                                                                }}>
                                                                    <div style={{
                                                                        display: 'flex',
                                                                        alignItems: 'center',
                                                                        gap: 8,
                                                                        marginBottom: 6,
                                                                    }}>
                                                                        <Tag color="red" style={{ margin: 0, fontSize: 10 }}>
                                                                            NEVER STARTED
                                                                        </Tag>
                                                                        <Text strong style={{ fontSize: 13 }}>
                                                                            {serverDetails[name]?.preflight_failure?.summary}
                                                                        </Text>
                                                                    </div>
                                                                    <div style={{ fontSize: 12.5, lineHeight: 1.6 }}>
                                                                        {serverDetails[name]?.preflight_failure?.detail}
                                                                    </div>
                                                                </div>

                                                                <div style={{ padding: '12px 14px' }}>
                                                                    {!!serverDetails[name]?.preflight_failure?.searched?.length && (
                                                                        <>
                                                                            <Text type="secondary" style={{
                                                                                fontSize: 10.5,
                                                                                textTransform: 'uppercase',
                                                                                letterSpacing: '.5px',
                                                                                display: 'block',
                                                                                marginBottom: 6,
                                                                            }}>
                                                                                Resolution trace
                                                                            </Text>
                                                                            <pre style={{
                                                                                background: isDarkMode ? '#0a0a0a' : '#fafafa',
                                                                                border: `1px solid ${isDarkMode ? '#262626' : '#f0f0f0'}`,
                                                                                borderRadius: 4,
                                                                                padding: '9px 11px',
                                                                                fontSize: 11,
                                                                                lineHeight: 1.7,
                                                                                margin: '0 0 12px 0',
                                                                                maxHeight: 130,
                                                                                overflow: 'auto',
                                                                                whiteSpace: 'pre-wrap',
                                                                                wordBreak: 'break-all',
                                                                            }}>
{`searched ${serverDetails[name]?.preflight_failure?.searched?.length} location(s):
${serverDetails[name]?.preflight_failure?.searched?.join('\n')}`}
                                                                            </pre>
                                                                        </>
                                                                    )}

                                                                    {serverDetails[name]?.preflight_failure?.hint && (
                                                                        <Alert
                                                                            type="info"
                                                                            showIcon
                                                                            message="Suggested fix"
                                                                            description={
                                                                                <div style={{ fontSize: 12.5 }}>
                                                                                    {serverDetails[name]?.preflight_failure?.hint}
                                                                                </div>
                                                                            }
                                                                            style={{ marginBottom: 12 }}
                                                                        />
                                                                    )}

                                                                    <Space>
                                                                        <Button
                                                                            size="small"
                                                                            type="primary"
                                                                            icon={<ReloadOutlined />}
                                                                            loading={loading}
                                                                            onClick={reinitializeMCP}
                                                                        >
                                                                            Re-run preflight
                                                                        </Button>
                                                                        <Button
                                                                            size="small"
                                                                            onClick={() => {
                                                                                const f = serverDetails[name]?.preflight_failure;
                                                                                const report = [
                                                                                    `MCP server: ${name}`,
                                                                                    `stage: ${serverDetails[name]?.startup_stage ?? 'unknown'}`,
                                                                                    `code: ${f?.code}`,
                                                                                    `summary: ${f?.summary}`,
                                                                                    `detail: ${f?.detail}`,
                                                                                    `hint: ${f?.hint}`,
                                                                                    '',
                                                                                    'searched:',
                                                                                    ...(f?.searched ?? []),
                                                                                ].join('\n');
                                                                                navigator.clipboard?.writeText(report);
                                                                                message.success('Diagnostic report copied');
                                                                            }}
                                                                        >
                                                                            Copy report
                                                                        </Button>
                                                                    </Space>
                                                                </div>
                                                            </div>
                                                        )}

                                                        {serverDetails[name]?.logs?.length ? (
                                                            <pre style={{ 
                                                                backgroundColor: isDarkMode ? '#1f1f1f' : '#f5f5f5',
                                                                padding: '12px',
                                                                borderRadius: '4px',
                                                                fontSize: '11px',
                                                                overflow: 'auto',
                                                                maxHeight: '300px',
                                                                whiteSpace: 'pre-wrap',
                                                                wordBreak: 'break-word'
                                                            }}>
                                                                {serverDetails[name]?.logs?.join('\n')}
                                                            </pre>
                                                        ) : !serverDetails[name]?.preflight_failure && (
                                                            <Empty 
                                                                description={server.connected ? "No recent logs" : "Server disconnected - no logs available"} 
                                                                image={Empty.PRESENTED_IMAGE_SIMPLE} 
                                                            />
                                                        )}
                                                    </div>
                                                </TabPane>
                                            </Tabs>
                                        ) : (
                                            <Alert message="Could not load server details. The server might be disconnected or disabled." type="warning" />
                                        )}
                                    </Space>
                                </Panel>
                            );
                        })}
                    </Collapse>
                            </>
                        );
                    })();

                    // Shown in place of the external section when there are none.
                    const noExternalAlert = status.servers && Object.keys(status.servers).filter(name => !status.servers[name]?.builtin).length === 0 && (
                        <Alert message="No external MCP servers configured" type="info" showIcon style={{ marginTop: 16 }} />
                    );

                    return (
                        <>
                            {externalSection}
                            {noExternalAlert}
                            {builtinSection}
                        </>
                    );
                    })()}
                </Space>
            ) : (
                <Alert message="Failed to load MCP status" type="error" />
            )}

            <MCPRegistryModal
                visible={showRegistry}
                onClose={() => {
                    setShowRegistry(false);
                    fetchMCPStatus(); // Refresh status when registry modal closes
                }}
            />
        </Modal>
    );
};

export default MCPStatusModal;
