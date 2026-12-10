import React, { useState, useEffect } from 'react';
import { RefreshCw, AlertCircle } from 'lucide-react';
import { gcpAuthApi } from '../api';

export default function GCPScopeSelector({
  sessionId,
  credentialId,
  useEnvAdc = false,
  projectId,
  setProjectId,
  folderId,
  setFolderId,
  organizationId,
  setOrganizationId,
  allProjects,
  setAllProjects,
}) {
  const [resources, setResources] = useState({ projects: [], organizations: [], folders: [], warnings: [] });
  const [loading, setLoading] = useState(false);
  const [fetchError, setFetchError] = useState('');

  const canDiscover = Boolean(sessionId || credentialId || useEnvAdc);

  const fetchResources = async () => {
    if (!canDiscover) return;
    setLoading(true);
    setFetchError('');
    try {
      const data = await gcpAuthApi.listResources({ sessionId, credentialId, useEnvAdc });
      setResources({
        projects: data.projects || [],
        organizations: data.organizations || [],
        folders: data.folders || [],
        warnings: data.warnings || [],
      });
    } catch (err) {
      setFetchError(err.response?.data?.detail || 'Could not load GCP projects/organizations.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (sessionId || credentialId) {
      fetchResources();
    } else {
      setResources({ projects: [], organizations: [], folders: [], warnings: [] });
      setFetchError('');
    }
  }, [sessionId, credentialId]);

  const handleProjectSelect = (val) => {
    setProjectId(val);
    if (val) {
      setAllProjects(false);
      setFolderId('');
      setOrganizationId('');
    }
  };

  const handleOrgSelect = (val) => {
    setOrganizationId(val);
    if (val) {
      setAllProjects(false);
      setProjectId('');
      setFolderId('');
    }
  };

  const handleFolderSelect = (val) => {
    setFolderId(val);
    if (val) {
      setAllProjects(false);
      setProjectId('');
      setOrganizationId('');
    }
  };

  return (
    <div className="space-y-3 pt-2 border-t border-dark-border/60">
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-slate-300">GCP Target Scope (Project, Folder, or Organization)</span>
        {canDiscover && (
          <button
            type="button"
            disabled={loading}
            onClick={fetchResources}
            className="text-xs text-brand-400 hover:text-brand-300 flex items-center gap-1 cursor-pointer disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>{loading ? 'Loading...' : 'Load Projects & Orgs'}</span>
          </button>
        )}
      </div>

      {fetchError && (
        <div className="p-2.5 bg-amber-500/10 border border-amber-500/30 rounded-lg flex items-center gap-2 text-xs text-amber-300">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{fetchError} You can still enter IDs manually below.</span>
        </div>
      )}

      {resources.warnings?.length > 0 && (
        <div className="p-2 bg-dark-bg/70 border border-dark-border rounded-lg text-[11px] text-slate-400">
          {resources.warnings.map((w, i) => (
            <div key={i}>{w}</div>
          ))}
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        {/* Project Selector + Input */}
        <div className="space-y-1.5">
          <label className="block text-xs text-slate-400">GCP Project ID (Optional)</label>
          {resources.projects.length > 0 && (
            <select
              disabled={allProjects}
              value={resources.projects.some((p) => p.projectId === projectId) ? projectId : ''}
              onChange={(e) => handleProjectSelect(e.target.value)}
              className="w-full bg-dark-bg border border-dark-border rounded-xl px-3 py-2 text-xs text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
            >
              <option value="">-- Select from {resources.projects.length} accessible projects --</option>
              {resources.projects.map((p) => (
                <option key={p.projectId} value={p.projectId}>
                  {p.name} ({p.projectId})
                </option>
              ))}
            </select>
          )}
          <input
            type="text"
            disabled={allProjects}
            value={projectId}
            onChange={(e) => handleProjectSelect(e.target.value)}
            placeholder="my-gcp-project-123"
            className="w-full bg-dark-bg border border-dark-border rounded-xl px-3.5 py-2 text-sm text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
          />
        </div>

        {/* Organization Selector + Input */}
        <div className="space-y-1.5">
          <label className="block text-xs text-slate-400">Organization ID (Optional)</label>
          {resources.organizations.length > 0 && (
            <select
              disabled={allProjects}
              value={resources.organizations.some((o) => o.organizationId === organizationId) ? organizationId : ''}
              onChange={(e) => handleOrgSelect(e.target.value)}
              className="w-full bg-dark-bg border border-dark-border rounded-xl px-3 py-2 text-xs text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
            >
              <option value="">-- Select from {resources.organizations.length} organizations --</option>
              {resources.organizations.map((o) => (
                <option key={o.organizationId} value={o.organizationId}>
                  {o.displayName} ({o.organizationId})
                </option>
              ))}
            </select>
          )}
          <input
            type="text"
            disabled={allProjects}
            value={organizationId}
            onChange={(e) => handleOrgSelect(e.target.value)}
            placeholder="123456789012"
            className="w-full bg-dark-bg border border-dark-border rounded-xl px-3.5 py-2 text-sm text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
          />
        </div>

        {/* Folder Selector + Input */}
        <div className="space-y-1.5 sm:col-span-2">
          <label className="block text-xs text-slate-400">Folder ID (Optional)</label>
          {resources.folders.length > 0 && (
            <select
              disabled={allProjects}
              value={resources.folders.some((f) => f.folderId === folderId) ? folderId : ''}
              onChange={(e) => handleFolderSelect(e.target.value)}
              className="w-full bg-dark-bg border border-dark-border rounded-xl px-3 py-2 text-xs text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
            >
              <option value="">-- Select from {resources.folders.length} folders --</option>
              {resources.folders.map((f) => (
                <option key={f.folderId} value={f.folderId}>
                  {f.displayName} ({f.folderId})
                </option>
              ))}
            </select>
          )}
          <input
            type="text"
            disabled={allProjects}
            value={folderId}
            onChange={(e) => handleFolderSelect(e.target.value)}
            placeholder="123456789012"
            className="w-full bg-dark-bg border border-dark-border rounded-xl px-3.5 py-2 text-sm text-white focus:border-brand-500 focus:outline-none disabled:opacity-50"
          />
        </div>
      </div>

      <label className="flex items-center gap-2 text-xs text-slate-400 cursor-pointer pt-1">
        <input
          type="checkbox"
          checked={allProjects}
          onChange={(e) => setAllProjects(e.target.checked)}
          className="accent-brand-500"
        />
        <span>Scan All Accessible GCP Projects</span>
      </label>
    </div>
  );
}
