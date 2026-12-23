/** @jest-environment jsdom */
/**
 * The folder-scan error above the left pane's tabs (reported 2026-12-20).
 *
 * It was an antd Alert (title + description) plus a hint paragraph, about
 * 250px tall, with no way to close it, shown on every tab.  It is now one
 * line with Retry and a dismiss button.
 *
 * DIRECTION: before the fix there is no retry or dismiss control and the
 * "Folder Scan Error" title is rendered, so every test here fails.
 */
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';

const mockFolder: any = { isScanning: false, scanProgress: null, scanError: null };
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => mockFolder }));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));

import { FolderScanProgress } from '../FolderScanProgress';

const ERROR = 'Load project folders timed out after 60000ms';

beforeEach(() => {
    mockFolder.isScanning = false;
    mockFolder.scanProgress = null;
    mockFolder.scanError = ERROR;
});

test('the error is one line that carries the server message', () => {
    render(<FolderScanProgress />);
    const strip = screen.getByTestId('folder-scan-error');
    expect(strip).toHaveTextContent(ERROR);
    // No block alert, no separate hint paragraph.
    expect(screen.queryByText('Folder Scan Error')).toBeNull();
    expect(strip.querySelector('.ant-alert')).toBeNull();
    expect(strip.querySelectorAll('div, p').length).toBe(0);
    // The full text, and the hint, are on hover for a narrow pane.
    expect(strip.querySelector('span')!.getAttribute('title')).toContain(ERROR);
    expect(strip.querySelector('span')!.style.whiteSpace).toBe('nowrap');
});

test('Retry asks FolderContext for a rescan', () => {
    const heard = jest.fn();
    window.addEventListener('refreshFolders', heard);
    try {
        render(<FolderScanProgress />);
        fireEvent.click(screen.getByTestId('folder-scan-retry'));
        expect(heard).toHaveBeenCalledTimes(1);
    } finally {
        window.removeEventListener('refreshFolders', heard);
    }
});

test('dismiss hides it; the same error stays hidden, a different one shows', () => {
    const view = render(<FolderScanProgress />);
    fireEvent.click(screen.getByTestId('folder-scan-dismiss'));
    expect(screen.queryByTestId('folder-scan-error')).toBeNull();
    view.rerender(<FolderScanProgress />);
    expect(screen.queryByTestId('folder-scan-error')).toBeNull();
    mockFolder.scanError = 'Failed to process folder structure';
    view.rerender(<FolderScanProgress />);
    expect(screen.getByTestId('folder-scan-error')).toHaveTextContent('Failed to process folder structure');
});

test('a running scan still shows its progress, and nothing shows when idle', () => {
    mockFolder.scanError = null;
    mockFolder.isScanning = true;
    const view = render(<FolderScanProgress />);
    expect(screen.getByText('Scanning Folder Structure')).toBeInTheDocument();
    mockFolder.isScanning = false;
    view.rerender(<FolderScanProgress />);
    expect(view.container).toBeEmptyDOMElement();
});
