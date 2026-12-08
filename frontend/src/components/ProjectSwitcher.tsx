/**
 * ProjectSwitcher - Dropdown to switch between projects
 */
import React, { useState, useRef, useEffect } from 'react';
import { useProject } from '../context/ProjectContext';
import { Dropdown, Menu, Button, Input, message, Tooltip } from 'antd';
import { FolderOutlined, DownOutlined, EditOutlined, CheckOutlined, CloseOutlined, FolderOpenOutlined, SettingOutlined } from '@ant-design/icons';
import { useTheme } from '../context/ThemeContext';
import ProjectManagerModal from './ProjectManagerModal';
import { DirectoryBrowserModal } from './DirectoryBrowserModal';

export const ProjectSwitcher: React.FC = () => {
  const { 
    currentProject, 
    projects, 
    isLoadingProject, 
    switchProject,
    createProject,
    updateProject 
  } = useProject();
  const { isDarkMode } = useTheme();
  const [isOpen, setIsOpen] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [editedName, setEditedName] = useState('');
  const [showDirectoryBrowser, setShowDirectoryBrowser] = useState(false);
  const [showProjectManager, setShowProjectManager] = useState(false);
  const inputRef = useRef<any>(null);
  const [settingsProjectId, setSettingsProjectId] = useState<string | null>(null);
  
  // Focus input when editing starts
  useEffect(() => {
    if (isEditing && inputRef.current) {
      inputRef.current.focus();
      inputRef.current.select();
    }
  }, [isEditing]);
  
  const handleStartEdit = (e: React.MouseEvent) => {
    e.stopPropagation();
    setEditedName(currentProject?.name || '');
    setIsEditing(true);
  };
  
  const handleSaveEdit = async () => {
    if (!currentProject || !editedName.trim()) {
      message.error('Project name cannot be empty');
      return;
    }
    
    try {
      await updateProject(currentProject.id, { name: editedName.trim() });
      message.success('Project name updated');
      setIsEditing(false);
    } catch (error) {
      message.error('Failed to update project name');
      console.error(error);
    }
  };
  
  const handleCancelEdit = () => {
    setIsEditing(false);
    setEditedName('');
  };
  
  const handleOpenFolderClick = () => {
    setIsOpen(false);
    setShowDirectoryBrowser(true);
  };
  
  const handleDirectorySelect = async (path: string) => {
    try {
      const newProject = await createProject(path);
      message.success(`Project "${newProject.name}" created`);
      
      // Switch to the newly created project
      await switchProject(newProject.id);
      
      setShowDirectoryBrowser(false);
    } catch (error) {
      message.error('Failed to create project');
      console.error('Project creation error:', error);
    }
  };
  
  if (isLoadingProject) {
    return (
      <div style={{ padding: '10px 12px', background: isDarkMode ? '#0a0a0a' : '#ffffff', borderBottom: `1px solid ${isDarkMode ? '#333' : '#e0e0e0'}` }}>
        <div style={{ height: '32px', background: isDarkMode ? '#1f1f1f' : '#f0f0f0', borderRadius: '6px', animation: 'pulse 1.5s infinite' }} />
      </div>
    );
  }
  
  // If no project after loading, show error state
  if (!currentProject) {
    return (
      <div style={{ padding: '10px 12px', background: isDarkMode ? '#0a0a0a' : '#ffffff', borderBottom: `1px solid ${isDarkMode ? '#333' : '#e0e0e0'}` }}>
        <div style={{ padding: '8px', background: isDarkMode ? '#1f1f1f' : '#f0f0f0', borderRadius: '6px', color: '#ef4444', fontSize: '12px', textAlign: 'center' }}>
          Failed to load project
        </div>
      </div>
    );
  }
  
  const menu = (
    <Menu
      style={{ 
        background: isDarkMode ? '#1f1f1f' : '#ffffff', 
        border: `1px solid ${isDarkMode ? '#444' : '#d9d9d9'}`,
        borderRadius: '8px',
        minWidth: '280px',
        maxHeight: 'calc(100vh - 120px)',
      }}
      onClick={({ key }) => {
        // Guard: key can be undefined if a non-MenuItem element's click propagates
        if (!key) return;

        if (key === '__open_folder') {
          handleOpenFolderClick();
          } else if (key === '__manage_projects') {
            setIsOpen(false);
            setShowProjectManager(true);
        } else if (key.startsWith('__settings_')) {
          // Handled by onClick on the gear icon itself; prevent menu close
          return;
        } else if (key !== currentProject.id) {
          // The provider displays the failure; consume this fire-and-forget rejection.
          void switchProject(key).catch(() => {});
        }
        setIsOpen(false);
      }}
    >
      {/* Current project */}
      <Menu.ItemGroup 
        title={<span style={{ color: isDarkMode ? '#666' : '#999', fontSize: '9px', textTransform: 'uppercase' }}>Current</span>}
      >
        <Menu.Item 
          key={currentProject.id}
          style={{ 
            background: '#2563eb', 
            color: '#fff',
            borderRadius: '6px',
            margin: '4px 8px'
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
            <div style={{ width: '8px', height: '8px', background: '#22c55e', borderRadius: '50%' }} />
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 500 }}>{currentProject.name}</div>
              <div style={{ fontSize: '10px', opacity: 0.8 }}>{currentProject.path}</div>
            </div>
            <SettingOutlined
              style={{
                fontSize: '13px',
                opacity: 0.7,
                padding: '4px',
                borderRadius: '4px',
                transition: 'opacity 0.2s, background 0.2s',
              }}
              onClick={(e) => {
                e.stopPropagation();
                setIsOpen(false);
                setSettingsProjectId(currentProject.id);
              }}
              onMouseEnter={(e) => { e.currentTarget.style.opacity = '1'; e.currentTarget.style.background = 'rgba(255,255,255,0.15)'; }}
              onMouseLeave={(e) => { e.currentTarget.style.opacity = '0.7'; e.currentTarget.style.background = 'transparent'; }}
              title="Project settings"
            />
          </div>
        </Menu.Item>
      </Menu.ItemGroup>
      
      {/* Other projects */}
      {projects.filter(p => p.id !== currentProject.id).length > 0 && (
        <Menu.ItemGroup 
          title={<span style={{ color: isDarkMode ? '#666' : '#999', fontSize: '9px', textTransform: 'uppercase' }}>Recent</span>}
          style={{
            maxHeight: 'calc(100vh - 340px)',
            overflowY: 'auto',
          }}
        >
            {projects.filter(p => p.id !== currentProject.id).map(project => (
              <Menu.Item 
                key={project.id}
                style={{ margin: '4px 8px', borderRadius: '6px' }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                  <div style={{ width: '8px', height: '8px', background: '#22c55e', borderRadius: '50%' }} />
                  <div style={{ flex: 1 }}>
                    <div>{project.name}</div>
                      <div style={{ fontSize: '10px', color: isDarkMode ? '#5eead4' : '#999' }}>{project.path}</div>
                  </div>
                  <SettingOutlined
                    style={{
                      fontSize: '12px',
                      color: '#888',
                      opacity: 0.5,
                      padding: '4px',
                      borderRadius: '4px',
                      transition: 'opacity 0.2s, background 0.2s, color 0.2s',
                    }}
                    onClick={(e) => {
                      e.stopPropagation();
                      setIsOpen(false);
                      setSettingsProjectId(project.id);
                    }}
                    onMouseEnter={(e) => { e.currentTarget.style.opacity = '1'; e.currentTarget.style.color = isDarkMode ? '#d4d4d4' : '#333'; e.currentTarget.style.background = isDarkMode ? 'rgba(255,255,255,0.1)' : 'rgba(0,0,0,0.06)'; }}
                    onMouseLeave={(e) => { e.currentTarget.style.opacity = '0.5'; e.currentTarget.style.color = '#888'; e.currentTarget.style.background = 'transparent'; }}
                    title="Project settings"
                  />
                </div>
              </Menu.Item>
            ))}
        </Menu.ItemGroup>
      )}
      
      {/* Divider */}
      <Menu.Divider style={{ margin: '4px 0', background: isDarkMode ? '#333' : '#e0e0e0' }} />
      
      {/* Open folder action */}
      <Menu.Item 
        key="__open_folder"
        style={{ color: '#3b82f6', fontWeight: 500, margin: '4px 8px' }}
        icon={<FolderOpenOutlined />}
      >
        Open folder as project...
      </Menu.Item>

      {/* Manage projects action */}
      <Menu.Item
        key="__manage_projects"
        style={{ color: '#8b5cf6', fontWeight: 500, margin: '4px 8px' }}
        icon={<SettingOutlined />}
      >
        Manage projects...
      </Menu.Item>
    </Menu>
  );
  
  return (
    <div style={{ padding: '10px 12px', borderBottom: `1px solid ${isDarkMode ? '#333' : '#e0e0e0'}`, background: isDarkMode ? '#0a0a0a' : '#ffffff' }}>
      {isEditing ? (
        // Inline editing mode
        <div style={{ 
          display: 'flex', 
          alignItems: 'center', 
          gap: '6px',
          padding: '6px 10px',
          background: isDarkMode ? '#1f1f1f' : '#f5f5f5',
          border: '1px solid #2563eb',
          borderRadius: '6px'
        }}>
          <div style={{ width: '8px', height: '8px', background: '#22c55e', borderRadius: '50%', flexShrink: 0 }} />
          <Input
            ref={inputRef}
            value={editedName}
            onChange={e => setEditedName(e.target.value)}
            onPressEnter={handleSaveEdit}
            onBlur={handleSaveEdit}
            style={{ 
              flex: 1, 
              fontSize: '13px',
              height: '24px',
              padding: '0 6px',
              background: isDarkMode ? '#141414' : '#ffffff',
              border: `1px solid ${isDarkMode ? '#333' : '#d9d9d9'}`
            }}
            placeholder="Project name"
          />
          <Button 
            type="text" 
            size="small" 
            icon={<CheckOutlined />} 
            onClick={handleSaveEdit}
            style={{ padding: '0 4px', height: '24px', minWidth: '24px', color: '#22c55e' }}
          />
          <Button 
            type="text" 
            size="small" 
            icon={<CloseOutlined />} 
            onClick={handleCancelEdit}
            style={{ padding: '0 4px', height: '24px', minWidth: '24px', color: '#666' }}
          />
        </div>
      ) : (
        // Normal display mode
        <Dropdown 
        dropdownRender={() => menu}
        trigger={['click']}
        open={isOpen}
        onOpenChange={setIsOpen}
      >
        <div 
          style={{ 
            display: 'flex', 
            alignItems: 'center', 
            gap: '8px', 
            padding: '6px 10px', 
            background: isDarkMode ? '#1f1f1f' : '#f5f5f5', 
            border: `1px solid ${isDarkMode ? '#333' : '#d9d9d9'}`,
            borderRadius: '6px',
            cursor: 'pointer'
          }}
        >
          <div style={{ width: '8px', height: '8px', background: '#22c55e', borderRadius: '50%' }} />
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: '13px', fontWeight: 500, display: 'flex', alignItems: 'center', gap: '6px', color: isDarkMode ? '#e0e0e0' : '#1a1a1a' }}>
              {currentProject.name}
              <Tooltip title="Edit project name">
                <EditOutlined 
                  style={{ 
                    fontSize: '11px', 
                    color: isDarkMode ? '#666' : '#999',
                    cursor: 'pointer',
                    opacity: 0.6,
                    transition: 'opacity 0.2s'
                  }}
                  onClick={handleStartEdit}
                  onMouseEnter={(e) => e.currentTarget.style.opacity = '1'}
                  onMouseLeave={(e) => e.currentTarget.style.opacity = '0.6'}
                />
              </Tooltip>
            </div>
            <div style={{ fontSize: '9px', color: isDarkMode ? '#5eead4' : '#888', marginTop: '2px' }}>{currentProject.path}</div>
          </div>
          <DownOutlined style={{ fontSize: '10px', color: isDarkMode ? '#666' : '#999' }} />
        </div>
      </Dropdown>
      )}
      
      {/* Directory Browser Modal */}
      <DirectoryBrowserModal
        open={showDirectoryBrowser}
        onClose={() => setShowDirectoryBrowser(false)}
        onSelect={handleDirectorySelect}
      />

      {/* Project Manager Modal */}
      <ProjectManagerModal
        visible={showProjectManager}
        onClose={() => setShowProjectManager(false)}
      />

      {/* Project Settings Modal (opened from gear icon in dropdown) */}
      <ProjectManagerModal
        visible={!!settingsProjectId}
        onClose={() => setSettingsProjectId(null)}
        initialSettingsId={settingsProjectId}
      />
    </div>
  );
};
