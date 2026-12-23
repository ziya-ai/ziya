/**
 * ActiveChatContext — slice context for the *current* conversation's
 * message state, streaming maps, editing state, and streaming mutations.
 *
 * Components rendering the active chat (Conversation, StreamedContent,
 * SendChat, EditSection) need currentMessages and the streaming setters,
 * but do NOT need the full conversations[] list or folder CRUD.
 * The streaming maps themselves change on every flush, so they live in
 * StreamedContentContext; carrying them here re-rendered every consumer
 * per flush.
 *
 * Separating these prevents folder/list-level changes from forcing
 * the message rendering pipeline to re-run.
 *
 * ChatProvider owns the actual state; this context is a narrow
 * pass-through — same pattern as StreamingContext.
 */
import React, { createContext, useContext, useMemo, Dispatch, SetStateAction } from 'react';
import { Conversation, Message } from '../utils/types';
import type { ProcessingState } from './ChatContext';
import type { ThinkingBlockData } from '../utils/thinkingBlocks';
import type { TaskBinding } from '../types/task_binding';

export interface ActiveChatContextValue {
  currentConversationId: string;
  /**
   * The conversation a click is moving to while its messages load; the
   * sidebar highlights it before currentConversationId changes.  null or
   * absent when no load is in flight.
   */
  selectingConversationId?: string | null;
  currentMessages: Message[];
  setCurrentConversationId: (id: string) => void;
  addMessageToConversation: (message: Message, targetConversationId: string, isNonCurrentConversation?: boolean) => void;
  loadConversation: (id: string) => void;
  loadConversationAndScrollToMessage: (conversationId: string, messageIndex: number) => Promise<void>;
  // initialTitle: seed the conversation title (used by "launch card in
  // new conversation" to name the chat after the card).  Returns the new
  // conversation id so callers can immediately bind/navigate to it.
  startNewChat: (specificFolderId?: string | null, initialTitle?: string) => Promise<string | undefined>;
  // Create a new conversation that lives only in React state for the
  // current UX session. Never written to IndexedDB or pushed to the
  // server. See promoteEphemeralToRetained for converting later.
  startNewEphemeralChat: (specificFolderId?: string | null) => Promise<void>;
  promoteEphemeralToRetained: (conversationId: string) => Promise<void>;
  editingMessageIndex: number | null;
  setEditingMessageIndex: (index: number | null) => void;
  // Streaming mutations (write access for components that start/stop streams)
  isStreaming: boolean;
  setIsStreaming: Dispatch<SetStateAction<boolean>>;
  streamingConversations: Set<string>;
    runningTaskConversations: Set<string>;
  /**
   * Per-conversation task bindings, for the sidebar's per-status gear
   * cluster.  See ChatContext for why this is bindings rather than more
   * boolean Sets.
   */
  conversationTaskBindings: Map<string, TaskBinding[]>;
  addStreamingConversation: (id: string) => void;
  removeStreamingConversation: (id: string) => void;
  // Streaming content setters.  The maps are read through
  // StreamedContentContext (useStreamedContent / Presence / Ref).
  setStreamedContentMap: Dispatch<SetStateAction<Map<string, string>>>;
  /** Ephemeral thinking blocks keyed by turn id -- see thinkingBlocks.ts. */
  setReasoningContentMap: Dispatch<SetStateAction<Map<string, ThinkingBlockData[]>>>;
  // Processing state
  getProcessingState: (conversationId: string) => ProcessingState;
  getProcessingActivityAt: (conversationId: string) => number | undefined;
  updateProcessingState: (conversationId: string, state: ProcessingState) => void;
  // Misc active-chat state
  lastResponseIncomplete: boolean;
  setDisplayMode: (conversationId: string, mode: 'raw' | 'pretty') => void;
  toggleMessageMute: (conversationId: string, messageIndex: number) => void;
  removeMessage: (conversationId: string, messageIndex: number) => void;
  /** Rewrite a message list in state AND IndexedDB (see ChatContext). */
  replaceMessages: (conversationId: string, update: (messages: Message[]) => Message[], extra?: Partial<Conversation>) => void;
  setChatContexts: (chatId: string, contextIds: string[], skillIds: string[], additionalFiles: string[], additionalPrompt: string | null) => Promise<void>;
  currentDisplayMode: 'raw' | 'pretty';
  throttlingRecoveryData: Map<string, { toolResults?: any[]; partialContent?: string }>;
  setThrottlingRecoveryData: (data: Map<string, any>) => void;
}

const ActiveChatContext = createContext<ActiveChatContextValue | undefined>(undefined);

export const ActiveChatProvider: React.FC<
  ActiveChatContextValue & { children: React.ReactNode }
> = ({ children, ...value }) => {
  const memoized = useMemo(
    () => ({
      currentConversationId: value.currentConversationId,
      selectingConversationId: value.selectingConversationId ?? null,
      currentMessages: value.currentMessages,
      setCurrentConversationId: value.setCurrentConversationId,
      addMessageToConversation: value.addMessageToConversation,
      loadConversation: value.loadConversation,
      loadConversationAndScrollToMessage: value.loadConversationAndScrollToMessage,
      startNewChat: value.startNewChat,
      startNewEphemeralChat: value.startNewEphemeralChat,
      promoteEphemeralToRetained: value.promoteEphemeralToRetained,
      editingMessageIndex: value.editingMessageIndex,
      setEditingMessageIndex: value.setEditingMessageIndex,
      isStreaming: value.isStreaming,
      setIsStreaming: value.setIsStreaming,
      streamingConversations: value.streamingConversations,
      runningTaskConversations: value.runningTaskConversations,
      conversationTaskBindings: value.conversationTaskBindings,
      addStreamingConversation: value.addStreamingConversation,
      removeStreamingConversation: value.removeStreamingConversation,
      setStreamedContentMap: value.setStreamedContentMap,
      setReasoningContentMap: value.setReasoningContentMap,
      getProcessingState: value.getProcessingState,
      getProcessingActivityAt: value.getProcessingActivityAt,
      updateProcessingState: value.updateProcessingState,
      lastResponseIncomplete: value.lastResponseIncomplete,
      setDisplayMode: value.setDisplayMode,
      toggleMessageMute: value.toggleMessageMute,
      removeMessage: value.removeMessage,
      replaceMessages: value.replaceMessages,
      currentDisplayMode: value.currentDisplayMode,
      setChatContexts: value.setChatContexts,
      throttlingRecoveryData: value.throttlingRecoveryData,
      setThrottlingRecoveryData: value.setThrottlingRecoveryData,
    }),
    [
      value.currentConversationId,
      value.selectingConversationId,
      value.currentMessages,
      value.editingMessageIndex,
      value.isStreaming,
      value.streamingConversations,
      value.runningTaskConversations,
      value.conversationTaskBindings,
      value.lastResponseIncomplete,
      value.throttlingRecoveryData,
      value.currentDisplayMode,
      // Stable callbacks — included for correctness, won't trigger re-renders
      value.setCurrentConversationId, value.addMessageToConversation,
      value.loadConversation, value.loadConversationAndScrollToMessage,
      value.startNewChat, value.startNewEphemeralChat, value.promoteEphemeralToRetained, value.setEditingMessageIndex,
      value.setIsStreaming, value.addStreamingConversation,
      value.removeStreamingConversation,
      value.setStreamedContentMap, value.setReasoningContentMap,
      value.getProcessingState, value.getProcessingActivityAt, value.updateProcessingState,
      value.setDisplayMode,
      value.toggleMessageMute, value.removeMessage, value.replaceMessages, value.setChatContexts,
      value.setThrottlingRecoveryData,
    ]
  );

  return (
    <ActiveChatContext.Provider value={memoized}>
      {children}
    </ActiveChatContext.Provider>
  );
};

export function useActiveChat(): ActiveChatContextValue {
  const ctx = useContext(ActiveChatContext);
  if (!ctx) throw new Error('useActiveChat must be used within ActiveChatProvider');
  return ctx;
}

/**
 * Non-throwing variant for components that render both inside the chat
 * (where the provider exists) and standalone in tests or embedded views.
 * Returns undefined rather than throwing when no provider is mounted.
 */
export function useActiveChatOptional(): ActiveChatContextValue | undefined {
  return useContext(ActiveChatContext);
}
