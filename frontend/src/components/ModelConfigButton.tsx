import React, { useState, useEffect, useCallback, useRef } from 'react';
import { Button, message, Form } from 'antd';
import { SettingOutlined } from '@ant-design/icons';
import { ModelConfigModal, ModelCapabilities, ModelSettings, ModelInfo, ModelScope, EndpointInfo } from './ModelConfigModal';
import { isSafari } from '../utils/browserUtils';
import { modelCapabilitiesService } from '../services/modelCapabilitiesService';
import { useActiveChat } from '../context/ActiveChatContext';
import { useProject } from '../context/ProjectContext';
import { useChatContext } from '../context/ChatContext';
import { useResolvedModelPin } from '../hooks/useResolvedModelPin';
import { useResearchMode } from '../hooks/useResearchMode';
import { changedSelectors } from '../utils/researchMode';
import {
  setConversationModelPin, setFolderModelPin,
  setProjectModelPin, clearContextModelPins,
} from '../utils/modelPins';

// Extend the ModelInfo interface to include display_name property
interface ExtendedModelInfo extends ModelInfo {
  display_name?: string;
  name: string;
}

interface ModelConfigButtonProps {
  modelId: string;
}

export const ModelConfigButton = ({ modelId }: ModelConfigButtonProps): JSX.Element => {
  const [modalVisible, setModalVisible] = useState(false);
  // Context for per-conversation / per-project model pins.  Rendered
  // inside FolderTree, which sits under both providers.
  const { currentConversationId } = useActiveChat();
  const { currentProject, updateProject } = useProject();
  const { folders, updateFolder, setConversationModelPreference } = useChatContext();
  // Effective pin + the active conversation's folder id (for folder scope).
  const { pin: activePin, folderId: activeFolderId } = useResolvedModelPin();
  // Research selectors for the dialog's Research section.
  const research = useResearchMode();
  const [settings, setSettings] = useState<ModelSettings>({
    temperature: 0,
    top_k: 15,
    max_output_tokens: 4096,
    max_input_tokens: 4096,
    thinking_mode: false,
    thinking_display: 'summary',
    thinking_level: 'high'
  });
  const [currentModelId, setCurrentModelId] = useState<string>(modelId);
  const [endpoint, setEndpoint] = useState<string>('bedrock');
  const [region, setRegion] = useState<string>('us-west-2');
  const [displayModelId, setDisplayModelId] = useState<string>('');
  const [inferenceEndpoint, setInferenceEndpoint] = useState<string>('');
  const [capabilities, setCapabilities] = useState<ModelCapabilities | null>(null);
  const [availableModels, setAvailableModels] = useState<ExtendedModelInfo[]>([]);
  // Endpoints this install may use, and the one the modal is currently
  // showing.  `endpoint` above tracks what is actually RUNNING and is
  // refreshed by polling; this is the user's in-modal choice, which must
  // not be clobbered by that polling.
  const [endpoints, setEndpoints] = useState<EndpointInfo[]>([]);
  const [selectedEndpoint, setSelectedEndpoint] = useState<string>('');
  // Set once the user picks an endpoint, so verifyCurrentModel stops
  // overwriting the model list with the running endpoint's models.
  const endpointDirtyRef = useRef<boolean>(false);
    const capabilitiesLoadedRef = useRef<boolean>(false);
    const [form] = Form.useForm();
    const [isPolling, setIsPolling] = useState(false);
    const lastFetchTimeRef = useRef<number>(0);

    const fetchAvailableModels = async (forEndpoint?: string) => {
        try {
            const url = forEndpoint
                ? `/api/available-models?endpoint=${encodeURIComponent(forEndpoint)}`
                : '/api/available-models';
            const response = await fetch(url);
            if (!response.ok) throw new Error('Failed to fetch available models');
            const data = await response.json();
            setAvailableModels(data);
        } catch (error) {
            console.error('Error fetching available models:', error);
            message.error('Failed to load available models');
        }
    };

    const fetchEndpoints = async () => {
        try {
            const response = await fetch('/api/endpoints');
            if (!response.ok) throw new Error('Failed to fetch endpoints');
            const data = await response.json();
            setEndpoints(Array.isArray(data?.endpoints) ? data.endpoints : []);
        } catch (error) {
            // Non-fatal: the modal simply omits the endpoint pulldown.
            console.error('Error fetching endpoints:', error);
        }
    };

    const handleEndpointChange = async (nextEndpoint: string) => {
        if (nextEndpoint === selectedEndpoint) return;
        endpointDirtyRef.current = nextEndpoint !== endpoint;
        setSelectedEndpoint(nextEndpoint);
        await fetchAvailableModels(nextEndpoint);
    };

    const verifyCurrentModel = useCallback(async () => {
        // Prevent multiple simultaneous calls
    if (isPolling) return;

    try {
      setIsPolling(true);
      const response = await fetch('/api/current-model');
      if (!response.ok) {
        throw new Error('Failed to verify current model');
      }
      const data = await response.json();
      const actualModelId = data.model_id;
      const actualEndpoint = data.endpoint;
      const actualRegion = data.region;
      const actualDisplayModelId = data.display_model_id;
      const actualInferenceEndpoint = data.inference_endpoint || '';

      // Update capabilities if they exist in the response
      if (data.capabilities) {
        console.log("Setting capabilities from current-model response:", data.capabilities);
        setCapabilities(data.capabilities);
        capabilitiesLoadedRef.current = true;
      }

      console.log("API response for current model:", data);
      // Handle the case where model_id is an object - convert to string
      const safeModelId = typeof actualModelId === 'object' ? JSON.stringify(actualModelId) : actualModelId;

      // Only update if the actual model is different from what we're displaying
      if (safeModelId !== currentModelId) {
        setCurrentModelId(safeModelId);

        setEndpoint(actualEndpoint);
        // Refresh the model list to match the running endpoint — unless the
        // user has selected a different endpoint in the open modal, whose
        // model list we must not overwrite.
        if (!endpointDirtyRef.current) {
          setSelectedEndpoint(actualEndpoint);
          await fetchAvailableModels(actualEndpoint);
        }
        setRegion(actualRegion);
        setDisplayModelId(actualDisplayModelId);
        setInferenceEndpoint(actualInferenceEndpoint);

        // Update settings with values from the API response
        setSettings(prevSettings => {
          console.log("Updating settings with API response:", data.settings);
          return {
            ...prevSettings, ...data.settings,
            // Use the values from the API response, falling back to capabilities
            max_input_tokens: data.settings.max_input_tokens ||
              data.token_limit ||
              capabilities?.token_limit ||
              capabilities?.max_input_tokens ||
              prevSettings.max_input_tokens,
            max_output_tokens: data.settings.max_output_tokens || capabilities?.max_output_tokens || prevSettings.max_output_tokens
          };
        });
      } else {
        setEndpoint(actualEndpoint); // Update endpoint even if model ID hasn't changed
        setRegion(actualRegion); // Update region even if model ID hasn't changed
        setDisplayModelId(actualDisplayModelId); // Update display model ID even if model ID hasn't changed
        setInferenceEndpoint(actualInferenceEndpoint); // Update inference endpoint even if model ID hasn't changed
        if (!endpointDirtyRef.current) {
          setSelectedEndpoint(actualEndpoint);
          await fetchAvailableModels(actualEndpoint);
        }
      }
    } catch (error) {
      console.error('Error verifying current model:', error);
      message.error('Failed to verify current model configuration');
    } finally {
      setIsPolling(false);
    }
    }, [currentModelId, capabilities, isPolling]);

    // CONSOLIDATED: Single effect for fetching model info
    // Reset capabilitiesLoadedRef when modal closes so re-opens refetch
    useEffect(() => {
        // Debounce all fetches to prevent cascade
        const now = Date.now();
        const shouldFetch = (
            modalVisible && 
            !isPolling && 
            (now - lastFetchTimeRef.current > 1000) &&
            !capabilitiesLoadedRef.current
        );

        if (shouldFetch) {
            lastFetchTimeRef.current = now;
            const fetchData = async () => {
                try {
                    setIsPolling(true);
                    await verifyCurrentModel();
                    await fetchModelCapabilities();
                    await fetchEndpoints();
                } finally {
                    setIsPolling(false);
                }
            };
            fetchData();
        } else if (!modalVisible) {
            // Reset so the next modal open triggers a fresh fetch
            capabilitiesLoadedRef.current = false;
            // Drop any in-modal endpoint selection so the next open starts
            // from whatever is actually running.
            if (endpointDirtyRef.current) {
                endpointDirtyRef.current = false;
                setSelectedEndpoint(endpoint);
                fetchAvailableModels(endpoint);
            }
        }
    }, [modalVisible, isPolling]);


    // Fetch initial capabilities and settings when modal opens
  useEffect(() => {
    if (modalVisible) {
      const fetchInitialState = async () => {
        try {
          // Reset form values to ensure we don't have stale data
          form.resetFields();
          // Fetch current model settings
          const response = await fetch('/api/current-model');
          if (response.ok) {
            const data = await response.json();
            setSettings(data.settings);
          }
          // Fetch capabilities for the current model
          await fetchModelCapabilities();
        } catch (error) {
          console.error('Error fetching initial state:', error);
        }
      };
      fetchInitialState();
    }
  }, [modalVisible]);

  // Fetch model capabilities
  const fetchModelCapabilities = async (specificModelId?: string, isModelChange: boolean = false) => {
    try {
      // Use specificModelId if provided, then currentModelId state, then prop as fallback
      const effectiveModelId = specificModelId || currentModelId || modelId;
      const url = effectiveModelId ?
        `/api/model-capabilities?model=${encodeURIComponent(effectiveModelId)}` :
        '/api/model-capabilities';

      const response = await fetch(url, { cache: 'no-cache' });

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
      setCapabilities(data);
      capabilitiesLoadedRef.current = true;

      // Update settings with capabilities
      setSettings(prev => ({
        ...prev,
        max_input_tokens: data.max_input_tokens || data.token_limit || prev.max_input_tokens,
        max_output_tokens: data.max_output_tokens || prev.max_output_tokens
      }));

      // Get current form values to use as fallbacks
      const currentFormValues = form.getFieldsValue();
      // Also update form values
      form.setFieldsValue({
        max_input_tokens: data.token_limit || data.max_input_tokens,
        max_output_tokens: data.max_output_tokens,
        temperature: data.temperature_range?.default || currentFormValues.temperature || 0.3,
        top_k: data.top_k_range?.default || currentFormValues.top_k || 15
      });


      if (isModelChange) {
        // Update form with new model's default values
        if (specificModelId) {
          form.setFieldsValue({
            model: modelId,
            temperature: data.temperature_range.default,
            top_k: data.top_k_range?.default || 15,
            max_output_tokens: data.max_output_tokens,
            max_input_tokens: data.token_limit
          });
        }
        console.log('Updated form with new model settings');
        return data;
      }

      console.log("Updated form with capabilities:", form.getFieldsValue());
      return data;
    } catch (error) {
      console.error('Failed to load model capabilities:', error);
      message.error('Failed to load model capabilities');
    }
    return null;
  };

  // Fetch available models with correct endpoint on mount
  useEffect(() => { verifyCurrentModel(); }, []);

  const handleModelChange = async (
    selectedModelId: string, scope: ModelScope = 'server', persistent = false,
  ): Promise<boolean> => {
    if (scope !== 'server') {
      // Pin path — never touches the server's global model.  Two layers:
      // tab-only (modelPins store) or saved (record modelPreference, which
      // syncs + survives restarts).  chatApi/useSendPayload resolve the
      // effective pin at send time.
      const effectiveBefore = activePin?.model || currentModelId;

      // Validate the target scope has an anchor id before pinning.
      if (scope === 'conversation' && !currentConversationId) {
        message.error('No active conversation to pin a model to');
        return false;
      }
      if (scope === 'folder' && !activeFolderId) {
        message.error('The active conversation is not in a folder');
        return false;
      }
      if (scope === 'project' && !currentProject?.id) {
        message.error('No active project to pin a model to');
        return false;
      }

      try {
        if (persistent) {
          // Saved layer: write modelPreference onto the record.  Clear any
          // tab-only pin at the same scope so the saved value is what
          // resolves (tab would otherwise shadow it).
          if (scope === 'conversation') {
            setConversationModelPin(currentConversationId, null);
            setConversationModelPreference(currentConversationId, selectedModelId);
          } else if (scope === 'folder') {
            setFolderModelPin(activeFolderId, null);
            const folder = folders.find(f => f.id === activeFolderId);
            if (folder) await updateFolder({ ...folder, modelPreference: selectedModelId, updatedAt: Date.now() });
          } else {
            setProjectModelPin(currentProject!.id, null);
            await updateProject(currentProject!.id, {
              settings: { ...currentProject!.settings, modelPreference: selectedModelId },
            });
          }
        } else {
          // Tab-only layer: in-memory store, dropped on reload.
          if (scope === 'conversation') {
            setConversationModelPin(currentConversationId, selectedModelId);
          } else if (scope === 'folder') {
            setFolderModelPin(activeFolderId, selectedModelId);
          } else {
            setProjectModelPin(currentProject!.id, selectedModelId);
          }
        }
      } catch (e) {
        console.error('Failed to persist model pin:', e);
        message.error('Failed to save model pin');
        return false;
      }

      const layer = persistent ? 'saved' : 'this tab only';
      if (effectiveBefore !== selectedModelId) {
        window.dispatchEvent(new CustomEvent('modelChanged', {
          detail: {
            previousModel: effectiveBefore,
            newModel: `${selectedModelId} (pinned: this ${scope}, ${layer})`,
            modelId: selectedModelId,
            previousModelId: effectiveBefore,
          },
        }));
      }
      message.success(`Model pinned for this ${scope} (${layer}): ${selectedModelId}`);
      return true;
    }
    // Server-default scope: this context follows the global model again.
    // Clear BOTH layers (tab pins + saved prefs) covering it.
    clearContextModelPins(currentConversationId, activeFolderId, currentProject?.id);
    if (currentConversationId) setConversationModelPreference(currentConversationId, null);
    if (activeFolderId) {
      const folder = folders.find(f => f.id === activeFolderId);
      if (folder && folder.modelPreference) {
        await updateFolder({ ...folder, modelPreference: null, updatedAt: Date.now() }).catch(console.error);
      }
    }
    if (currentProject?.id && (currentProject.settings as any)?.modelPreference) {
      await updateProject(currentProject.id, {
        settings: { ...currentProject.settings, modelPreference: null },
      }).catch(console.error);
    }
    if (selectedModelId === currentModelId) {
      // Apply was a pin-clear (or a no-op) — no global change needed.
      return true;
    }
    try {
      console.log('Attempting to change model to:', selectedModelId);
      // First try to set the model
      const response = await fetch('/api/set-model', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model_id: selectedModelId }),
      });

      const data = await response.json();

      if (!response.ok || data.status !== 'success') {
        console.error('Model change failed:', data);
        throw new Error(data.message || 'Failed to change model');
      }

      console.log('Model change API succeeded, verifying...');
      
      // Verify the model was actually changed
      const verifyResponse = await fetch('/api/current-model');
      if (!verifyResponse.ok) {
        throw new Error('Failed to verify model change');
      }
      
      const currentModel = await verifyResponse.json();
      console.log('Verification response:', currentModel);

      // Compare using model_alias instead of model_id for consistency
      if (currentModel.model_alias === selectedModelId || currentModel.model_id === selectedModelId) {
        console.log('Model change verified successfully');
        setCurrentModelId(selectedModelId);
        
        // Invalidate capabilities cache when model changes
        modelCapabilitiesService.invalidateCache();
        message.success(`Model updated to ${selectedModelId} successfully`);

        // Verify the model was actually changed
        const selectedModel = availableModels.find(m => m.id === selectedModelId);
        const displayName = selectedModel?.display_name || selectedModel?.name || selectedModelId;
        const previousModelObj = availableModels.find(m => m.id === modelId || m.name === modelId);
          const previousDisplayName = previousModelObj?.display_name || previousModelObj?.name || modelId;

          // Dispatch a custom event for model change notification
          if (selectedModelId !== modelId) {
            window.dispatchEvent(new CustomEvent('modelChanged', {
              detail: {
                previousModel: previousDisplayName,
                newModel: displayName,
                modelId: selectedModelId,
                previousModelId: modelId
              }
            }));
          }

          // Dispatch event for token display update
          window.dispatchEvent(new CustomEvent('modelSettingsChanged', {
            detail: currentModel
        }));

        return true;
      } else {
        console.error('Model verification failed. Expected:', selectedModelId, 'Got:', currentModel.model_alias || currentModel.model_id);
        throw new Error('Model change verification failed - model did not update');
      }
    } catch (error) {
      console.error('Model change error:', error);
      message.error('Failed to change model');
      return false;
    }
  };

  const handleSaveSettings = async (newSettings: ModelSettings) => {
    try {
      // Send settings to backend
      const response = await fetch('/api/model-settings', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(newSettings),
      });

      if (!response.ok) {
        throw new Error('Failed to save settings');
      }

      // Verify the changes by fetching current model settings
      const verifyResponse = await fetch('/api/current-model');
      if (!verifyResponse.ok) {
        throw new Error('Failed to verify settings');
      }
      
      const currentSettings = await verifyResponse.json();
      
      // Get supported parameters from capabilities
      const supportedParams = currentSettings.capabilities?.supported_parameters || [];
      console.log('Supported parameters for verification:', supportedParams);
      
      // Check if a parameter is supported by this model based on its capabilities
      const isSupported = (param: string): boolean => {
        switch (param) {
          case 'temperature':
            return currentSettings.capabilities?.temperature_range != null;
          case 'top_k':
            return currentSettings.capabilities?.top_k_range != null || supportedParams.includes('top_k');
          case 'thinking_level':
            return currentSettings.capabilities?.supports_thinking_level || false;
          case 'thinking_effort':
            return currentSettings.capabilities?.supports_adaptive_thinking || false;
          case 'thinking_display':
            // /api/current-model echoes ZIYA_THINKING_DISPLAY in settings once
            // it has been set; only then is there something to compare against.
            return typeof currentSettings.settings?.thinking_display === 'string';
          case 'thinking_mode':
          case 'max_output_tokens':
          case 'max_input_tokens':
            return true;
          default:
            return supportedParams.includes(param);
        }
      };
      
      // Build normalized settings objects with ONLY supported parameters
      const normalizedActualSettings: any = {};
      const normalizedExpectedSettings: any = {};
      
      // Only include supported parameters in comparison
      const paramsToCheck = ['temperature', 'top_k', 'max_output_tokens', 'max_input_tokens', 'thinking_mode', 'thinking_level', 'thinking_effort'];
      
      for (const param of paramsToCheck) {
        if (isSupported(param)) {
          // Normalize actual settings
          if (param === 'thinking_mode') {
            normalizedActualSettings[param] = currentSettings.settings[param] === "1" || currentSettings.settings[param] === true || currentSettings.settings[param] === 1;
          } else if (param === 'top_k') {
            normalizedActualSettings[param] = parseInt(currentSettings.settings[param]);
          } else {
            normalizedActualSettings[param] = currentSettings.settings[param];
          }
          
          // Normalize expected settings
          if (param === 'thinking_mode') {
            normalizedExpectedSettings[param] = Boolean(newSettings[param as keyof ModelSettings]);
          } else {
            normalizedExpectedSettings[param] = newSettings[param as keyof ModelSettings];
          }
        }
      };

      // Helper function to compare numbers with tolerance
      const isClose = (a: number, b: number, tolerance = 0.001) => Math.abs(a - b) <= tolerance;

      // Check if SUPPORTED settings match what we tried to set.
      // Skip comparison when expected value is undefined (param not submitted by form).
      const settingsMatch = {
        temperature: (isSupported('temperature') && normalizedExpectedSettings.temperature !== undefined) ? isClose(normalizedActualSettings.temperature, normalizedExpectedSettings.temperature) : true,
        top_k: (isSupported('top_k') && normalizedExpectedSettings.top_k !== undefined) ? normalizedActualSettings.top_k === normalizedExpectedSettings.top_k : true,
        max_output_tokens: (isSupported('max_output_tokens') && normalizedExpectedSettings.max_output_tokens !== undefined) ? normalizedActualSettings.max_output_tokens === normalizedExpectedSettings.max_output_tokens : true,
        thinking_mode: (isSupported('thinking_mode') && normalizedExpectedSettings.thinking_mode !== undefined) ? normalizedActualSettings.thinking_mode === normalizedExpectedSettings.thinking_mode : true,
        thinking_display: (isSupported('thinking_display') && normalizedExpectedSettings.thinking_display !== undefined) ? normalizedActualSettings.thinking_display === normalizedExpectedSettings.thinking_display : true,
        thinking_level: (isSupported('thinking_level') && normalizedExpectedSettings.thinking_level !== undefined) ? normalizedActualSettings.thinking_level === normalizedExpectedSettings.thinking_level : true,
        thinking_effort: (isSupported('thinking_effort') && normalizedExpectedSettings.thinking_effort !== undefined) ? normalizedActualSettings.thinking_effort === normalizedExpectedSettings.thinking_effort : true
      };

      const allMatch = Object.values(settingsMatch).every(match => match);

      if (!allMatch) {
        console.error('Settings mismatch:', {
          expected: normalizedExpectedSettings,
          actual: normalizedActualSettings,
          rawActual: currentSettings.settings,
          settingsMatch
        });
        throw new Error('Some settings did not update correctly');
      }

      // Only update local state if verification succeeds
      setSettings(normalizedExpectedSettings);
      message.success('Model settings updated and verified');

      // Dispatch event for token display update
      window.dispatchEvent(new CustomEvent('modelSettingsChanged', {
        detail: { settings: newSettings, capabilities }
      }));

    } catch (error) {
      console.error('Error saving or verifying model settings:', error);
      throw error; // Re-throw to allow modal to reset state
    }
  };

  return (
    <>
      <Button
        title={isSafari() ? 
          'Model configuration (Note: Some features may not work properly in Safari)' : 
          'Model configuration'}
        type="text"
        icon={<SettingOutlined />}
        onClick={() => setModalVisible(true)}
      />

      <ModelConfigModal
        visible={modalVisible}
        onClose={() => setModalVisible(false)}
        modelId={
          // Open on the effective (pinned) model so an untouched Apply
          // re-affirms the pin instead of silently replacing it.
          activePin?.model
          ?? (typeof currentModelId === 'object' ? JSON.stringify(currentModelId) : currentModelId)
        }
        // An agent's model is not a pin the user can edit here.
        initialScope={activePin && activePin.scope !== 'agent' ? activePin.scope : 'server'}
        initialPersistent={activePin?.persistent ?? false}
        folderAvailable={!!activeFolderId}
        displayModelId={displayModelId}
        inferenceEndpoint={inferenceEndpoint}
        capabilities={capabilities}
        endpoint={endpoint}
        endpoints={endpoints}
        selectedEndpoint={selectedEndpoint || endpoint}
        endpointDefaultModel={
          endpoints.find(e => e.id === (selectedEndpoint || endpoint))?.default_model ?? null
        }
        onEndpointChange={handleEndpointChange}
        region={region}
        availableModels={availableModels}
        onModelChange={handleModelChange}
        onSave={handleSaveSettings}
        research={{
          value: research.saved,
          armed: research.armed,
          onApply: async (next, scope, arm) => {
            // Only a changed selection is written: an Apply that just arms
            // Exhaustive must not copy this conversation's mode outward.
            if (Object.keys(changedSelectors(next, research.saved)).length > 0) {
              await research.saveAt(scope, next);
            }
            research.arm(arm);
          },
        }}
        currentSettings={settings}
      />
    </>
  );
};
