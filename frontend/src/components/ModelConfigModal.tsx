import React, { useState, useEffect, useCallback, useRef } from 'react';
import { Modal, Form, Radio, Checkbox, Slider, Switch, Button, Typography, Tooltip, Select, message, Space, Tag } from 'antd';
import { SettingOutlined, InfoCircleOutlined } from '@ant-design/icons';
import { useTheme } from '../context/ThemeContext';
import { useProject } from '../context/ProjectContext';
import UsageCostModal from './UsageCostModal';
import { ResearchSettingsSection } from './ResearchSettingsSection';
import { DEFAULTS as RESEARCH_DEFAULTS, changedSelectors, type ResearchSelectors } from '../utils/researchMode';
import {
  selectorValue, applySelection, coerceThinkingSettings, reasoningIsOff, DEFAULT_THINKING_DISPLAY,
} from '../utils/thinkingDisplay';

const { Text } = Typography; // Keep existing import

export interface ModelInfo {
  id: string;
  name: string;
  /** Local servers: true when the server currently holds this model in
   *  memory, false when it does not, null/undefined when not reported. */
  loaded?: boolean | null;
}

/** An endpoint this install is permitted to use (from /api/endpoints). */
export interface EndpointInfo {
  id: string;
  /** Display name when the id is not self-explanatory (local-dwarfstar → "Local · DwarfStar (:8000)"). */
  label?: string | null;
  /** Model alias to select when switching to this endpoint. */
  default_model?: string | null;
  model_count?: number;
  /** False when the endpoint has no credentials configured. */
  available?: boolean;
  /** What to set to make it available (present only when unavailable). */
  hint?: string | null;
}

/**
 * Where a model change applies: the global server default, a per-project
 * pin, or a per-conversation pin.  Pins are per-browser-tab and
 * non-persisted (see frontend/src/utils/modelPins.ts).
 */
export type ModelScope = 'server' | 'project' | 'folder' | 'conversation';

interface ModelConfigModalProps {
  visible: boolean;
  onClose: () => void;
  modelId: string | Record<string, string>;
  endpoint: string;
  /**
   * Endpoints this install may use.  The endpoint pulldown is only rendered
   * when more than one is permitted — a single-endpoint install sees the
   * modal exactly as before.
   */
  endpoints?: EndpointInfo[];
  /** Endpoint currently chosen in the modal; defaults to `endpoint`. */
  selectedEndpoint?: string;
  /** Default model alias for `selectedEndpoint`, used on endpoint switch. */
  endpointDefaultModel?: string | null;
  onEndpointChange?: (endpoint: string) => void;
  region: string;
  displayModelId?: string; // New prop for the actual model ID to display
  inferenceEndpoint?: string; // The actual string sent to the Bedrock API
  availableModels: ModelInfo[];
  onModelChange: (modelId: string, scope: ModelScope, persistent: boolean) => Promise<boolean>;
  /**
   * Scope the modal opens with — callers pass the currently-active pin
   * scope so an Apply that only tweaks settings doesn't silently clear
   * an existing pin.  Defaults to 'server'.
   */
  initialScope?: ModelScope;
  /** Whether the active conversation is in a folder (folder scope enabled). */
  folderAvailable?: boolean;
  /** Whether the currently-active pin is a saved (persistent) pref. */
  initialPersistent?: boolean;
  /**
   * Research selectors (design/research-modes.md): the saved selection the
   * dialog opens with, whether Exhaustive is armed, and what Apply calls
   * when either was changed.  Omitted: the section is not shown.
   */
  research?: {
    value: ResearchSelectors;
    armed: boolean;
    onApply: (next: ResearchSelectors, scope: ModelScope, armed: boolean) => Promise<void>;
  };
  capabilities: ModelCapabilities | null; // Use the imported type
  onSave: (settings: ModelSettings) => Promise<void>;
  currentSettings: ModelSettings;
}

export interface ModelSettings {
  temperature: number;
  top_k: number;
  max_output_tokens: number;
  max_input_tokens: number;
  thinking_mode: boolean;  // Reasoning on/off (ZIYA_THINKING_MODE)
  /** How much reasoning streams back when on: "quiet" | "summary" | "full" (ZIYA_THINKING_DISPLAY). */
  thinking_display?: string;
  thinking_level?: string;  // For Gemini 3 models: "low", "medium", "high"
  thinking_effort?: string;  // For Claude 4.6+ models: "low", "medium", "high", "max"
}

export interface ModelCapabilities {
  supports_thinking: boolean;
  max_output_tokens: number;
  max_input_tokens?: number;
  token_limit: number;
  temperature_range: { min: number; max: number; default: number };
  top_k_range: { min: number; max: number; default: number } | null;
  max_output_tokens_range?: { min: number; max: number; default: number };
  max_input_tokens_range?: { min: number; max: number; default: number };
  supports_thinking_level?: boolean;
  thinking_level_default?: string;  // Default thinking level for the model
  supports_adaptive_thinking?: boolean;
  is_advanced_model?: boolean;  // Opus-class models that support max effort
  thinking_effort_default?: string;  // Default thinking effort for Claude 4.6+
  supported_efforts?: string[];  // Which effort levels the model supports
  /**
   * Reasoning display selector, computed server-side per model
   * (app/utils/thinking_options.py).  `thinking_options` is the honest set
   * of selector ids this backend can honour — e.g. ["off","quiet","summary"]
   * for adaptive Claude, ["quiet","summary","full"] for the OpenAI Responses
   * API, ["off","on"] where the API has no display knob.  Empty = no control.
   */
  thinking_group?: string | null;
  thinking_options?: string[];
  thinking_option_labels?: Record<string, string>;
  thinking_help?: string;
  thinking_title?: string;
  /** Currently effective display tier. */
  thinking_display?: string;
}

const DEFAULT_SETTINGS: ModelSettings = {
  temperature: 0.3,
  top_k: 15,
  max_output_tokens: 4096,
  max_input_tokens: 4096,
  thinking_mode: false,
  thinking_display: DEFAULT_THINKING_DISPLAY,
  thinking_level: "high",
  thinking_effort: "medium"
};

export const ModelConfigModal: React.FC<ModelConfigModalProps> = ({
  visible,
  onClose,
  modelId,
  endpoint,
  endpoints,
  selectedEndpoint,
  endpointDefaultModel,
  onEndpointChange,
  region,
  displayModelId,
  inferenceEndpoint,
  availableModels,
  onModelChange,
  initialScope,
  folderAvailable,
  initialPersistent,
  capabilities,
  onSave,
  currentSettings,
  research
}) => {
  const { isDarkMode } = useTheme();
  const [form] = Form.useForm();
  const capabilitiesLoadedRef = useRef<boolean>(false);
  // The endpoint the form is describing.  Falls back to the running
  // endpoint when the caller doesn't drive a selection, so behaviour is
  // unchanged for single-endpoint installs.
  const activeEndpoint = selectedEndpoint || endpoint;
  // Only offer the pulldown when there is a real choice to make.
  const endpointChoices = endpoints && endpoints.length > 1 ? endpoints : [];

  const [formValues, setFormValues] = useState({
    temperature: currentSettings.temperature,
    top_k: currentSettings.top_k || 15,
    max_output_tokens: currentSettings.max_output_tokens,
    max_input_tokens: capabilities?.token_limit || 4096,
    thinking_mode: currentSettings.thinking_mode,
    thinking_display: currentSettings.thinking_display || capabilities?.thinking_display || DEFAULT_THINKING_DISPLAY,
    thinking_level: currentSettings.thinking_level || capabilities?.thinking_level_default || 'high',
    thinking_effort: currentSettings.thinking_effort || capabilities?.thinking_effort_default || 'medium'
  });
  const [sliderValues, setSliderValues] = useState({
    temperature: currentSettings.temperature || 0.3,
    top_k: currentSettings.top_k || 15,
    max_output_tokens: currentSettings.max_output_tokens || 4096,
    max_input_tokens: currentSettings.max_input_tokens || 4096
  });

  // Force initial update of sliders
  useEffect(() => {
    if (visible && capabilities) {
      handleValuesChange(currentSettings);
    }
  }, [visible, capabilities]);

  // Update slider max values when capabilities change
  useEffect(() => {
    if (capabilities) {
      console.log("Updating slider limits with capabilities:", capabilities);

      // Update form with capabilities
      form.setFieldsValue({
        temperature: currentSettings.temperature || capabilities.temperature_range?.default || 0.3,
        top_k: currentSettings.top_k || capabilities.top_k_range?.default || 15,
        max_output_tokens: currentSettings.max_output_tokens || capabilities.max_output_tokens,
        max_input_tokens: currentSettings.max_input_tokens || capabilities.max_input_tokens || capabilities.token_limit,
        thinking_level: currentSettings.thinking_level || capabilities.thinking_level_default || 'high',
        thinking_effort: currentSettings.thinking_effort || capabilities.thinking_effort_default || 'medium'
      });

      // Force update of slider values
      handleValuesChange(form.getFieldsValue());

      console.log("Updated form with capabilities:", form.getFieldsValue());
    }
  }, [capabilities, currentSettings]);

  const [settings, setSettings] = useState<ModelSettings>(DEFAULT_SETTINGS);
  const [isUpdating, setIsUpdating] = useState(false);
  const [isLoadingCapabilities, setIsLoadingCapabilities] = useState(false);
  const [selectedModelCapabilities, setSelectedModelCapabilities] = useState<ModelCapabilities | null>(capabilities);
  const capabilitiesCheckedRef = useRef<boolean>(false);
  // Reasoning selector state.  The option list is whatever the server says
  // this model can honour; the two underlying form fields stay hidden and
  // are written together by applySelection.
  const thinkingOptions: string[] =
    selectedModelCapabilities?.thinking_options ?? capabilities?.thinking_options ?? [];
  const thinkingLabels: Record<string, string> =
    selectedModelCapabilities?.thinking_option_labels ?? capabilities?.thinking_option_labels ?? {};
  const thinkingHelp = selectedModelCapabilities?.thinking_help ?? capabilities?.thinking_help ?? '';
  const thinkingTitle = selectedModelCapabilities?.thinking_title ?? capabilities?.thinking_title ?? 'Reasoning';
  const watchedThinkingMode = Form.useWatch('thinking_mode', form);
  const watchedThinkingDisplay = Form.useWatch('thinking_display', form);

  // Scope for the model change: server default vs project/conversation
  // pin.  Re-seeded from initialScope each time the modal opens.
  const [pinScope, setPinScope] = useState<ModelScope>(initialScope || 'server');
  // Usage & cost view.  Reached from here, not from a top-level link: dollar
  // figures stay out of prominent view until a user goes looking.  The
  // ledger is global; the current project only sets the initial scope.
  const [showUsageCost, setShowUsageCost] = useState(false);
  const { currentProject } = useProject();
  // Whether the pin should be saved (persists across tabs & restarts) vs
  // tab-only.  Re-seeded from the active pin's layer on open.
  const [persist, setPersist] = useState<boolean>(!!initialPersistent);

  useEffect(() => {
    if (visible) {
      setPinScope(initialScope || 'server');
      setPersist(!!initialPersistent);
    }
  }, [visible, initialScope, initialPersistent]);

  // Research selectors, re-seeded each time the dialog opens.
  const [researchSel, setResearchSel] = useState<ResearchSelectors>(research?.value ?? RESEARCH_DEFAULTS);
  const [armExhaustiveNext, setArmExhaustiveNext] = useState<boolean>(!!research?.armed);
  useEffect(() => {
    if (visible) {
      setResearchSel(research?.value ?? RESEARCH_DEFAULTS);
      setArmExhaustiveNext(!!research?.armed);
    }
    // Seeded on open only: an edit in progress must not be reset.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible]);
  const armingExhaustive = armExhaustiveNext && !research?.armed;
  // Where Apply saves the research selectors.  There is no server-wide
  // research layer.  "Server default" used to mean the project, so a depth
  // chosen with the scope left alone followed every new conversation
  // (2026-12-07).  A project or folder default is now an explicit choice.
  const researchScope: ModelScope = pinScope === 'server' ? 'conversation' : pinScope;

  // Debug logging for props and state changes
  const propsLoggedRef = useRef(false);

  useEffect(() => {
    if (visible && !propsLoggedRef.current) {
      console.log('ModelConfigModal props:', {
        modelId: typeof modelId === 'object' ? JSON.stringify(modelId) : modelId,
        displayModelId,
        capabilities,
        currentSettings,
        visible
      });
      propsLoggedRef.current = true;
    } else if (!visible) {
      // Reset the ref when modal closes
      propsLoggedRef.current = false;
    }
  }, [visible, modelId, displayModelId, capabilities, currentSettings]);

  // Sync selectedModelCapabilities from capabilities prop whenever it changes.
  // Reset the ref on close so we always pick up fresh capabilities on re-open.
  useEffect(() => {
    if (!visible) {
      capabilitiesCheckedRef.current = false;
    } else if (capabilities) {
      setSelectedModelCapabilities(capabilities);
      capabilitiesCheckedRef.current = true;
    }
  }, [visible, capabilities]);

  // Debug logging for form values - only log once when form changes
  const formLoggedRef = useRef(false);

  useEffect(() => {
    if (!formLoggedRef.current) {
      console.log('Current form values:', form.getFieldsValue());
      formLoggedRef.current = true;
    }
  }, [form]);

  // State to track current slider values
  const [currentValues, setCurrentValues] = useState({
    temperature: currentSettings.temperature,
    top_k: currentSettings.top_k,
    max_output_tokens: currentSettings.max_output_tokens,
    max_input_tokens: capabilities?.max_input_tokens || capabilities?.token_limit || currentSettings.max_input_tokens
  });

  // Initialize settings based on capabilities
  const initializeForm = useCallback(() => {
    if (capabilities && currentSettings) {
      console.log('Initializing form with:', {
        capabilities,
        currentSettings
      });

      // Handle case where modelId is an object - convert to string
      const safeModelId = typeof modelId === 'object' ? JSON.stringify(modelId) : modelId;

      const initialValues = {
        model: safeModelId,
        temperature: currentSettings.temperature,
        top_k: currentSettings.top_k,
        max_output_tokens: currentSettings.max_output_tokens,
        max_input_tokens: capabilities.max_input_tokens || capabilities.token_limit,
        thinking_mode: currentSettings.thinking_mode,
        thinking_display: currentSettings.thinking_display || capabilities.thinking_display || DEFAULT_THINKING_DISPLAY,
        thinking_level: currentSettings.thinking_level || capabilities.thinking_level_default || 'high',
        thinking_effort: currentSettings.thinking_effort || capabilities.thinking_effort_default || 'medium'
      };

      setFormValues(initialValues);
      form.setFieldsValue(initialValues);
      setCurrentValues(initialValues)
    }
  }, [capabilities, currentSettings, modelId, form]);

  // Initialize form only once when visible changes to true
  const formInitializedRef = useRef(false);

  useEffect(() => {
    if (visible && capabilities && currentSettings && !formInitializedRef.current) {
      initializeForm();
      formInitializedRef.current = true;
    } else if (!visible) {
      // Reset initialization ref when modal closes
      formInitializedRef.current = false;
    }
  }, [visible, capabilities, currentSettings, initializeForm]);

  const handleValuesChange = (changedValues: any) => {
    setSliderValues(prev => ({
      ...prev,
      ...changedValues
    }));
  };

  const fetchModelCapabilities = async (modelId: string) => {
    try {
      setIsLoadingCapabilities(true);
      const response = await fetch(
        `/api/model-capabilities?model=${encodeURIComponent(modelId)}` +
        `&endpoint=${encodeURIComponent(activeEndpoint)}`);

      if (!response.ok) {
        throw new Error(`Failed to fetch model capabilities: ${response.status}`);
      }
      const data = await response.json();

      // Check if there's an error in the response
      if (data.error) {
        console.error("Error in capabilities response:", data.error);
        message.error(`Failed to load model capabilities: ${data.error}`);
        return null;
      }

      console.log('Fetched capabilities:', data);
      setSelectedModelCapabilities(data);
      capabilitiesLoadedRef.current = true;

      // Update settings with capabilities
      setSettings(prev => ({
        ...prev,
        max_input_tokens: data.max_input_tokens || data.token_limit || prev.max_input_tokens,
        max_output_tokens: data.max_output_tokens || prev.max_output_tokens,
        thinking_level: data.thinking_level || prev.thinking_level,
        thinking_effort: data.thinking_effort || prev.thinking_effort
      }));

      // Get current form values to use as fallbacks
      const currentFormValues = form.getFieldsValue();

      // Build new values object
      const newValues = {
        temperature: data.temperature_range?.default ?? currentFormValues.temperature ?? 0.3,
        top_k: data.top_k_range?.default || 15,
        max_output_tokens: data.max_output_tokens,
        max_input_tokens: data.token_limit,
        // Keep the user's on/off across a model switch when the new model has
        // a reasoning control at all; coerceThinkingSettings makes the pair
        // coherent with the new option list at save time.
        thinking_mode: (data.thinking_options?.length ?? 0) > 0
          ? (form.getFieldValue('thinking_mode') ?? Boolean(data.supports_thinking))
          : false,
        thinking_display: data.thinking_display || form.getFieldValue('thinking_display') || DEFAULT_THINKING_DISPLAY,
        thinking_level: data.thinking_level_default || 'high',
        thinking_effort: data.thinking_effort_default || 'medium'
      };

      // Update form with new values
      handleValuesChange(newValues);
      form.setFieldsValue(newValues);

      console.log("Updated form with capabilities:", form.getFieldsValue());
      return data;
    } catch (error) {
      console.error('Failed to fetch model capabilities:', error);
      message.error('Failed to load model capabilities');
      return null;
    } finally {
      setIsLoadingCapabilities(false);
    }
  };

  const handleModelSelect = async (newModelId: string) => {
    console.log('Model selected:', newModelId);
    form.setFieldsValue({ model: newModelId });
    await fetchModelCapabilities(newModelId);
  };

  // After an endpoint switch the caller refetches availableModels.  Model
  // aliases do not carry across endpoints, so once the new list arrives the
  // selected model has to be re-pointed at something that exists on it.
  useEffect(() => {
    if (!visible || availableModels.length === 0) return;
    const current = form.getFieldValue('model');
    if (!current) return;
    if (availableModels.some(m => m.id === current)) return;
    const fallback =
      endpointDefaultModel && availableModels.some(m => m.id === endpointDefaultModel)
        ? endpointDefaultModel
        : availableModels[0].id;
    form.setFieldsValue({ model: fallback });
    fetchModelCapabilities(fallback);
  }, [visible, availableModels, endpointDefaultModel]);

  // Use selected model capabilities for form limits
  const activeCapabilities = selectedModelCapabilities || capabilities;
  const supportsTemperature = activeCapabilities?.temperature_range != null;
  const supportsTopK = activeCapabilities?.top_k_range != null;

  const tempLimits = selectedModelCapabilities?.temperature_range || capabilities?.temperature_range || { min: 0, max: 1, default: 0.3 };
  const topKLimits = selectedModelCapabilities?.top_k_range || capabilities?.top_k_range || { min: 0, max: 500, default: 15 };

  // Safely define ranges with complete fallback objects
  const defaultRange = { min: 1, max: 4096, default: 4096 };
  const outputRange = selectedModelCapabilities?.max_output_tokens_range ||
    capabilities?.max_output_tokens_range ||
    defaultRange;

  const inputRange = selectedModelCapabilities?.max_input_tokens_range ||
    capabilities?.max_input_tokens_range ||
    defaultRange;

  const handleApply = async () => {
    if (!capabilities || isLoadingCapabilities) return;
    try {
      const values = await form.validateFields();
      console.log('Apply clicked with values:', values);
      setIsUpdating(true);

      // First update the model if it changed
      const currentModelIdSafe = typeof modelId === 'object' ? JSON.stringify(modelId) : String(modelId);
      console.log('Comparing models - current:', currentModelIdSafe, 'new:', values.model);

      // Route through onModelChange when the model changed, when a pin
      // scope is selected (pinning the currently-selected model is
      // meaningful), or when the scope moved back to server (clears pins).
      const scopeChanged = pinScope !== (initialScope || 'server');
      const persistChanged = persist !== !!initialPersistent;
      if (values.model !== currentModelIdSafe || pinScope !== 'server' || scopeChanged || persistChanged) {
        console.log('Model/scope changed, calling onModelChange');
        const success = await onModelChange(values.model, pinScope, persist);
        if (!success) {
          console.log('Model change failed, aborting');
          setIsUpdating(false);
          return; // Don't proceed if model change failed
        }
        console.log('Model change succeeded');
      }
      // Then save the settings — but ONLY for server scope.  onSave POSTs
      // to /api/model-settings, which mutates process-wide ZIYA_* env vars
      // and force-reinitializes the global model.  A pin is by definition
      // scoped to one conversation / folder / project, so pushing the
      // pinned model's form values (temperature, max_output_tokens, drawn
      // from ITS capabilities) into global state would silently
      // reconfigure every other conversation — including ones running a
      // different model that may not even accept those values.
      //
      // Per-scope sampling settings are not yet modelled; until they are,
      // a pin changes WHICH model answers and nothing else.
      if (pinScope === 'server') {
        // Never post a (mode, tier) pair the model's option list cannot
        // express — e.g. thinking_mode:false to a group without "off".
        await onSave(coerceThinkingSettings(values, thinkingOptions));
      } else {
        console.log('Pin scope active — skipping global settings save');
      }
      if (research) {
        const changed = Object.keys(changedSelectors(researchSel, research.value)).length > 0;
        if (changed || armExhaustiveNext !== research.armed) {
          await research.onApply(researchSel, researchScope, armExhaustiveNext);
        }
      }
      onClose(); // Only close on successful save
    } catch (error: any) {
      console.error('Apply failed:', error);
      message.error('Failed to update model configuration');
    } finally {
      // Ensure loading state is reset
      setIsUpdating(false);
    }
  };

  return (
    <Modal
      title={
        <div>
          <SettingOutlined style={{ marginRight: 8 }} />
          Model Configuration
        </div>
      }
      open={visible}
      onCancel={onClose}
      footer={[
        <Button key="cancel" onClick={onClose}>
          Cancel
        </Button>,
        <Button key="apply" type="primary" danger={armingExhaustive} onClick={handleApply}
          loading={isUpdating} disabled={!capabilities || isLoadingCapabilities}>
          {armingExhaustive ? 'Apply and arm Exhaustive' : 'Apply'}
        </Button>
      ]}
      width={500}
    >
      {!capabilities ? (
        <Text role="status">Loading model configuration…</Text>
      ) : (
      <Form
        form={form}
        layout="vertical"
        disabled={isLoadingCapabilities}
        initialValues={settings}
        onValuesChange={handleValuesChange}
      >
        <Form.Item
          label={
            <Space align="center">
              <span>
                Apply model to <Tooltip title="Server default changes the model for everything and clears any pin here. Pinning to this project or conversation affects only requests from that scope, lasts for this browser tab only, and is forgotten on reload.">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            </Space>
          }
        >
          <Radio.Group
            value={pinScope}
            onChange={(e) => setPinScope(e.target.value)}
            size="small"
          >
            <Radio.Button value="server">Server default</Radio.Button>
            <Radio.Button value="project">This project</Radio.Button>
            <Radio.Button value="folder" disabled={!folderAvailable}>
              {folderAvailable
                ? <span>This folder</span>
                : <Tooltip title="The active conversation is not in a folder"><span>This folder</span></Tooltip>}
            </Radio.Button>
            <Radio.Button value="conversation">This conversation</Radio.Button>
          </Radio.Group>
        </Form.Item>
        {pinScope !== 'server' && (
          <Form.Item style={{ marginTop: -8 }}>
            <Checkbox
              checked={persist}
              onChange={(e) => setPersist(e.target.checked)}
            >
              Persist to this {pinScope === 'conversation' ? 'conversation' : pinScope}
              <Text type="secondary" style={{ display: 'block', fontSize: 11 }}>
                {persist
                  ? 'Saved — persists across tabs & server restarts.'
                  : 'This tab only — forgotten on reload.'}
              </Text>
            </Checkbox>
          </Form.Item>
        )}
        {pinScope !== 'server' && (
          <Form.Item style={{ marginTop: -8, marginBottom: 8 }}>
            <Text type="warning" style={{ fontSize: 11 }}>
              A pin selects which model answers this {pinScope}. The sampling
              settings below are server-global and are not applied by a pin —
              switch to “Server default” to change them.
            </Text>
          </Form.Item>
        )}
        {endpointChoices.length > 0 && (
          <Form.Item
            label={
              <Space align="center">
                <span>
                  Endpoint <Tooltip title="Which provider to draw models from. Switching endpoints changes the model list below. Endpoints without credentials are shown but cannot be selected.">
                    <InfoCircleOutlined style={{ marginLeft: 5 }} />
                  </Tooltip>
                </span>
              </Space>
            }
            extra={
              pinScope !== 'server' && activeEndpoint !== endpoint
                ? <Text type="secondary" style={{ fontSize: 11 }}>
                    This pin routes to {activeEndpoint} without changing the
                    server default ({endpoint}).
                  </Text>
                : undefined
            }
          >
            <Select
              value={activeEndpoint}
              onChange={(ep: string) => onEndpointChange && onEndpointChange(ep)}
              options={endpointChoices.map(ep => {
                const unavailable = ep.available === false;
                const suffix = ep.id === endpoint
                  ? ' (running)'
                  : unavailable ? ` — ${ep.hint || 'no credentials'}` : '';
                return {
                  // Never disable the RUNNING endpoint: it is demonstrably
                  // working, and a stale snapshot must not lock the user out
                  // of their own current selection.
                  disabled: unavailable && ep.id !== endpoint,
                  label: `${ep.label || ep.id}${suffix}`,
                  value: ep.id,
                };
              })}
            />
          </Form.Item>
        )}
        <Form.Item
          label={
            <Space align="center">
              <span>
                Model Selection <Tooltip title="Choose the model to use">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            </Space>
          }
          name="model"
          initialValue={typeof modelId === 'object' ? JSON.stringify(modelId) : modelId}
        >
          <Select
            onChange={handleModelSelect}
            options={
              // Loaded models (local servers) first: on a one-model-at-a-time
              // server picking anything else swaps it out.  Then newest to
              // oldest within each model family.
              [...availableModels]
                .sort((a, b) => {
                  if ((a.loaded === true) !== (b.loaded === true)) return a.loaded === true ? -1 : 1;

                  // Extract model family and version for both models
                  const extractFamilyAndVersion = (name: string): { family: string; version: number; subVersion: number } => {
                    // Handle patterns like "opus4.5", "sonnet3.7", "nova-pro", etc.
                    const match = name.match(/^([a-z]+)(\d+(?:\.\d+)?)?(-.*)?$/i);
                    if (!match) return { family: name, version: 0, subVersion: 0 };

                    const family = match[1]; // "opus", "sonnet", "nova"
                    const versionStr = match[2] || '0'; // "4.5", "3.7", undefined
                    const suffix = match[3] || ''; // "-pro", "-v2", etc.

                    // Parse version as major.minor
                    const versionParts = versionStr.split('.');
                    const major = parseInt(versionParts[0]) || 0;
                    const minor = parseInt(versionParts[1]) || 0;

                    // Combine into single comparable number: 4.5 -> 4.5, 4 -> 4.0
                    const version = major + (minor / 10);

                    // Handle suffixes: -v2 should come before base version
                    let subVersion = 0;
                    if (suffix.includes('-v2')) subVersion = 1;
                    if (suffix.includes('-pro')) subVersion = 2;
                    if (suffix.includes('-premier')) subVersion = 3;

                    return { family, version, subVersion };
                  };

                  const aInfo = extractFamilyAndVersion(a.name);
                  const bInfo = extractFamilyAndVersion(b.name);

                  // First sort by family name alphabetically
                  if (aInfo.family !== bInfo.family) {
                    return aInfo.family.localeCompare(bInfo.family);
                  }

                  // Within same family, sort by version (descending - newest first)
                  if (aInfo.version !== bInfo.version) {
                    return bInfo.version - aInfo.version; // Higher version first
                  }

                  // If versions are the same, sort by subVersion (descending)
                  return bInfo.subVersion - aInfo.subVersion;
                })
                .map(model => ({
                  label: model.loaded === true
                    ? <span>{model.name} <Tag color="green" style={{ marginLeft: 6 }}>loaded</Tag></span>
                    : model.name,
                  value: typeof model.id === 'object' ? JSON.stringify(model.id) : model.id
                }))
            }
          />
        </Form.Item>

        {supportsTemperature && <Form.Item
          label={
            <Space align="center">
              <span>
                Temperature <Tooltip title="Controls randomness: 0 is deterministic, 1 is very random">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            </Space>
          }
          name={["temperature"]}
          extra={
            <Text type="secondary" style={{ fontSize: '12px' }}>
              Current: {sliderValues.temperature} — Lower values produce focused, deterministic responses. Higher values increase creativity and variation.
            </Text>
          }
        >
          <Slider
            min={tempLimits.min}
            max={tempLimits.max}
            step={0.1}
            marks={{ 0: '0', 0.5: '0.5', 1: '1' }}
            tooltip={{ formatter: value => `${value}` }}
          />
        </Form.Item>}

        {activeEndpoint === 'bedrock' && supportsTopK && (
          <Form.Item label={
            <Space align="center">
              <span> Top K
                <Tooltip title="Number of tokens to consider at each step">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            </Space>}
            name="top_k"
            extra={
              <Text type="secondary" style={{ fontSize: '12px' }}>
                Current: {sliderValues.top_k} — Limits token choices per step. Lower values (1–15) give precise output; higher values allow more diverse responses.
              </Text>
            }
          >
            <Slider min={topKLimits.min} max={topKLimits.max} step={5} tooltip={{ formatter: value => `${value}` }} />
          </Form.Item>
        )}
        <Form.Item
          label={
            <Space align="center">
              <span>Max Output Tokens</span>
              <Tooltip title="Maximum number of tokens in the response">
                <InfoCircleOutlined />
              </Tooltip>
            </Space>
          }
          name="max_output_tokens"
          extra={
            <div style={{
              display: 'flex',
              justifyContent: 'space-between',
              marginTop: '8px',
              color: 'rgba(0, 0, 0, 0.45)'
            }}>
              <Text type="secondary" className="slider-value">
                Current: {sliderValues.max_output_tokens?.toLocaleString() || '0'}
              </Text>
              <Text type="secondary" style={{ marginLeft: 'auto' }}>
                Maximum: {outputRange?.max?.toLocaleString() || '4096'} tokens {/* <-- Use max from range with fallback */}
              </Text>
            </div>
          }
        >
          <Slider
            // Output budgets need thousand-token precision even when the
            // maximum exceeds 100k: a 10k step displays 32k as 30k.
            min={1000}
            max={outputRange?.max || 4096} // <-- Use max from range with fallback
            step={1000}
            onChange={(value) => form.setFieldsValue({ max_output_tokens: value })}
            tooltip={{
              formatter: (value?: number) => value ? `${value.toLocaleString()} tokens` : '0 tokens',
            }}
          />
        </Form.Item>

        {thinkingOptions.length > 0 && (
          <>
            {/* The two saved settings behind the selector.  Kept as real form
                fields so they reach onSave with everything else; the visible
                control below reads and writes them as one choice. */}
            <Form.Item name="thinking_mode" valuePropName="checked" hidden>
              <Switch />
            </Form.Item>
            <Form.Item name="thinking_display" hidden>
              <Select options={[]} />
            </Form.Item>
            <Form.Item
              label={
                <span>
                  {thinkingTitle}
                  <Tooltip title={thinkingHelp || 'Controls whether the model reasons before answering and how much of that reasoning is shown.'}>
                    <InfoCircleOutlined style={{ marginLeft: 5 }} />
                  </Tooltip>
                </span>
              }
              extra={
                <Text type="secondary" style={{ fontSize: '12px' }}>
                  {thinkingHelp}
                </Text>
              }
            >
              <Radio.Group
                optionType="button"
                buttonStyle="solid"
                data-testid="thinking-display-selector"
                value={selectorValue(watchedThinkingMode, watchedThinkingDisplay, thinkingOptions)}
                onChange={(e) => {
                  const next = applySelection(e.target.value, watchedThinkingDisplay);
                  form.setFieldsValue(next);
                  handleValuesChange(next);
                }}
              >
                {thinkingOptions.map((opt) => (
                  <Radio.Button key={opt} value={opt}>
                    {thinkingLabels[opt] ?? opt}
                  </Radio.Button>
                ))}
              </Radio.Group>
            </Form.Item>
          </>
        )}

        {selectedModelCapabilities?.supports_thinking_level && (
          <Form.Item
            label={
              <span>
                Thinking Level
                <Tooltip title="Controls depth of model reasoning (Gemini 3 models only)">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            }
            name="thinking_level"
          >
            <Select disabled={reasoningIsOff(watchedThinkingMode, thinkingOptions)}>
              <Select.Option value="low">Low (faster, less reasoning)</Select.Option>
              <Select.Option value="medium">Medium (balanced)</Select.Option>
              <Select.Option value="high">High (deeper reasoning)</Select.Option>
            </Select>
          </Form.Item>
        )}

        {selectedModelCapabilities?.supports_adaptive_thinking && (
          <Form.Item
            label={
              <span>
                Thinking Effort
                <Tooltip title="Controls how much effort the model puts into reasoning. 'medium' is recommended for agentic coding workflows. 'high' gives deeper reasoning at higher latency. 'max' is available for Opus models only.">
                  <InfoCircleOutlined style={{ marginLeft: 5 }} />
                </Tooltip>
              </span>
            }
            name="thinking_effort"
          >
            <Select disabled={reasoningIsOff(watchedThinkingMode, thinkingOptions)}>
              {(selectedModelCapabilities?.supported_efforts
                || capabilities?.supported_efforts
                || ['low', 'medium', 'high', ...(selectedModelCapabilities?.is_advanced_model ? ['max'] : [])]
              ).map((effort: string) => {
                const labels: Record<string, string> = {
                  low: 'Low (fastest, minimal reasoning)',
                  medium: 'Medium (recommended for coding)',
                  high: 'High (deeper reasoning, slower)',
                  xhigh: 'Extra High (very deep reasoning)',
                  max: 'Max (deepest reasoning)',
                };
                return (
                  <Select.Option key={effort} value={effort}>
                    {labels[effort] || effort}
                  </Select.Option>
                );
              })}
            </Select>
          </Form.Item>
        )}

        <Form.Item
          label={
            <Space align="center">
              <span>Max Input Tokens</span>
              <Tooltip title="Maximum number of tokens that can be sent to the model">
                <InfoCircleOutlined />
              </Tooltip>
            </Space>
          }
          name="max_input_tokens"
          extra={
            <div style={{
              display: 'flex',
              justifyContent: 'space-between',
              marginTop: '8px',
              color: 'rgba(0, 0, 0, 0.45)'
            }}>
              <Text type="secondary" className="slider-value">
                Current: {sliderValues.max_input_tokens?.toLocaleString() || '0'} tokens
              </Text>
              <Text type="secondary" style={{ marginLeft: 'auto' }}>
                Maximum: {inputRange?.max?.toLocaleString() || '4096'} tokens {/* <-- Use max from range with fallback */}
              </Text>
            </div>
          }>
          <Slider
            min={inputRange.max > 100000 ? 10000 : 1000}
            max={inputRange?.max || 4096} // <-- Use max from range with fallback
            step={inputRange.max > 100000 ? 10000 : 1000} // Adjust step based on max
            onChange={(value) => form.setFieldsValue({ max_input_tokens: value })}
            tooltip={{
              formatter: (value?: number) => value ? `${value.toLocaleString()} tokens` : '0 tokens',
            }}
          />
        </Form.Item>

        <div style={{ marginTop: 16, padding: 12, backgroundColor: isDarkMode ? '#1f1f1f' : '#f5f5f5', borderRadius: 4 }}>
          <div style={{ marginBottom: 4 }}>
            <Text type="secondary" strong>Model Alias:</Text>{' '}
            <Text type="secondary">{typeof modelId === 'string' ? modelId : JSON.stringify(modelId)}</Text>
          </div>
          <div style={{ marginBottom: 4 }}>
            <Text type="secondary" strong>Model ID:</Text>{' '}
            <Text type="secondary">{displayModelId || (typeof modelId === 'string' ? modelId : JSON.stringify(modelId))}</Text>
          </div>
          <div style={{ marginBottom: 4 }}>
            <Text type="secondary" strong>Endpoint:</Text>{' '}
            <Text type="secondary">{endpoint}</Text>
          </div>
          {endpoint === 'bedrock' && (
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" strong>Region:</Text>{' '}
              <Text type="secondary">{region}</Text>
            </div>
          )}
          {endpoint === 'bedrock' && inferenceEndpoint && (
            <div style={{ marginBottom: 0 }}>
              <Text type="secondary" strong>Inference Endpoint:</Text>{' '}
              <Text type="secondary" style={{ wordBreak: 'break-all' }}>{inferenceEndpoint}</Text>
            </div>
          )}
          <div style={{ marginTop: 8 }}>
            <a
              style={{ fontSize: 12 }}
              onClick={e => { e.preventDefault(); setShowUsageCost(true); }}
            >
              Usage &amp; cost…
            </a>
          </div>
        </div>
        {/* Last in the dialog and folded: most Applies do not touch it
            (design/research-modes.md). */}
        {research && (
          <ResearchSettingsSection
            value={researchSel}
            onChange={setResearchSel}
            armed={armExhaustiveNext}
            onArmedChange={setArmExhaustiveNext}
            savedTo={researchScope === 'conversation' ? 'this conversation'
              : researchScope === 'folder' ? 'this folder' : 'this project'}
          />
        )}
      </Form>
      )}
      <UsageCostModal
        visible={showUsageCost}
        onClose={() => setShowUsageCost(false)}
        projectId={currentProject?.id}
      />
    </Modal>
  );
};
