import React from 'react';
import { useConfig } from '../context/ConfigContext';

/**
 * Shown while the server runs in developer mode (design/developer-mode.md).
 * Display only: the mode is set by ZIYA_DEVELOPER_MODE when the server
 * starts and cannot be changed from here.
 */
export const DeveloperModeTag: React.FC = () => {
    const { config } = useConfig();
    if (!config.developerMode) return null;
    return (
        <span
            data-testid="developer-mode-tag"
            title={'Developer mode: the model can read Ziya\'s own stored state '
                + '(conversations, task runs, memory), decrypted. What it reads is sent '
                + 'to the model provider. Set by ZIYA_DEVELOPER_MODE when the server starts.'}
            style={{
                marginLeft: 8,
                padding: '0 6px',
                border: '1px solid #d97706',
                borderRadius: 8,
                color: '#b45309',
                fontSize: 11,
                whiteSpace: 'nowrap',
            }}
        >
            developer mode
        </span>
    );
};
