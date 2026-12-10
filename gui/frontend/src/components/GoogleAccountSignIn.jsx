import React, { useState, useEffect, useRef } from 'react';
import {
  CheckCircle, AlertCircle, ExternalLink, Copy, RefreshCw, KeyRound, Check
} from 'lucide-react';
import { gcpAuthApi } from '../api';

function GoogleLogo() {
  return (
    <svg className="w-4 h-4 shrink-0" viewBox="0 0 24 24" aria-hidden="true">
      <path
        fill="#4285F4"
        d="M23.745 12.27c0-.7-.06-1.4-.19-2.07H12v4.51h6.6c-.29 1.52-1.14 2.82-2.4 3.68v3.05h3.88c2.27-2.09 3.665-5.17 3.665-9.17Z"
      />
      <path
        fill="#34A853"
        d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.88-3.05c-1.08.72-2.45 1.16-4.05 1.16-3.12 0-5.77-2.11-6.72-4.96H1.29v3.14C3.26 21.3 7.31 24 12 24Z"
      />
      <path
        fill="#FBBC05"
        d="M5.28 14.24c-.24-.72-.38-1.49-.38-2.24s.14-1.52.38-2.24V6.62H1.29C.47 8.24 0 10.06 0 12s.47 3.76 1.29 5.38l3.99-3.14Z"
      />
      <path
        fill="#EA4335"
        d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.31 0 3.26 2.7 1.29 6.62l3.99 3.14c.95-2.85 3.6-4.96 6.72-4.96Z"
      />
    </svg>
  );
}

export default function GoogleAccountSignIn({
  mode, // 'user_account_oauth' | 'user_account_gcloud' | 'user_account'
  sessionId,
  email,
  onAuthenticated,
  onReset,
}) {
  // OAuth 2.0 state
  const [oauthConfig, setOauthConfig] = useState(null);
  const [showCustomOAuthForm, setShowCustomOAuthForm] = useState(false);
  const [clientId, setClientId] = useState('');
  const [clientSecret, setClientSecret] = useState('');
  const [clientSecretsContent, setClientSecretsContent] = useState('');
  const [saveAsDefault, setSaveAsDefault] = useState(true);
  const [oauthPendingState, setOauthPendingState] = useState('');
  const [oauthAuthUrl, setOauthAuthUrl] = useState('');
  const [copiedRedirect, setCopiedRedirect] = useState(false);

  // gcloud state
  const [gcloudStatus, setGcloudStatus] = useState(null);
  const [gcloudSessionId, setGcloudSessionId] = useState('');
  const [gcloudLoginState, setGcloudLoginState] = useState(null); // { status, auth_url, email, output_lines, error }
  const [gcloudCode, setGcloudCode] = useState('');

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const pollRef = useRef(null);
  const openedUrlRef = useRef('');

  const stopPolling = () => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  };

  useEffect(() => {
    setError('');
    stopPolling();
    if (mode === 'user_account_oauth') {
      loadOAuthConfig();
    } else if (mode === 'user_account_gcloud' || mode === 'user_account') {
      loadGcloudStatus();
    }
    return () => stopPolling();
  }, [mode]);

  // Listen for postMessage from OAuth popup window
  useEffect(() => {
    const handleMessage = (event) => {
      if (event.origin !== window.location.origin) return;
      const data = event.data;
      if (!data || data.type !== 'SCOUTSUITE_GCP_OAUTH') return;
      if (oauthPendingState && data.state && data.state !== oauthPendingState) return;

      if (data.status === 'completed') {
        stopPolling();
        setBusy(false);
        setOauthPendingState('');
        setOauthAuthUrl('');
        onAuthenticated({ sessionId: data.state, email: data.email || '' });
      } else if (data.status === 'failed') {
        stopPolling();
        setBusy(false);
        setOauthPendingState('');
        setError(data.error || 'Google sign-in failed.');
      }
    };

    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [oauthPendingState, onAuthenticated]);

  const loadOAuthConfig = async () => {
    try {
      const cfg = await gcpAuthApi.getOAuthConfig();
      setOauthConfig(cfg);
      setShowCustomOAuthForm(!cfg.configured);
    } catch (err) {
      console.error('Failed to load Google OAuth config:', err);
    }
  };

  const loadGcloudStatus = async () => {
    try {
      const st = await gcpAuthApi.getGcloudStatus();
      setGcloudStatus(st);
    } catch (err) {
      console.error('Failed to check gcloud status:', err);
    }
  };

  const handleClientSecretsFile = (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (ev) => {
      const text = ev.target.result;
      setClientSecretsContent(text);
      try {
        const parsed = JSON.parse(text);
        const section = parsed.installed || parsed.web || parsed;
        if (section.client_id) setClientId(section.client_id);
        if (section.client_secret) setClientSecret(section.client_secret);
      } catch {
        setError('Invalid OAuth client secrets JSON file.');
      }
    };
    reader.readAsText(file);
  };

  const redirectUri = `${window.location.origin}/api/gcp/oauth/callback`;

  const copyRedirectUri = async () => {
    try {
      await navigator.clipboard.writeText(redirectUri);
      setCopiedRedirect(true);
      setTimeout(() => setCopiedRedirect(false), 2000);
    } catch {
      // ignore clipboard restrictions
    }
  };

  const handleStartOAuth = async () => {
    setError('');
    setBusy(true);
    stopPolling();

    try {
      const payload = {
        redirect_uri: redirectUri,
        save_as_default: saveAsDefault,
      };
      if (showCustomOAuthForm || !oauthConfig?.configured) {
        if (clientSecretsContent) {
          payload.client_secrets_content = clientSecretsContent;
        } else if (clientId && clientSecret) {
          payload.client_id = clientId.trim();
          payload.client_secret = clientSecret.trim();
        }
      }

      const res = await gcpAuthApi.startOAuth(payload);
      setOauthPendingState(res.state);
      setOauthAuthUrl(res.auth_url);

      // Refresh config badge if saved as default
      if (saveAsDefault) {
        loadOAuthConfig();
      }

      window.open(res.auth_url, 'scoutsuite_google_oauth', 'width=520,height=680,scrollbars=yes');

      // Poll as reliable fallback in case popup opener reference is lost
      pollRef.current = setInterval(async () => {
        try {
          const st = await gcpAuthApi.getOAuthStatus(res.state);
          if (st.status === 'completed') {
            stopPolling();
            setBusy(false);
            setOauthPendingState('');
            setOauthAuthUrl('');
            onAuthenticated({ sessionId: res.state, email: st.email || '' });
          } else if (st.status === 'failed') {
            stopPolling();
            setBusy(false);
            setOauthPendingState('');
            setError(st.error || 'Google sign-in failed.');
          }
        } catch (pollErr) {
          stopPolling();
          setBusy(false);
          setError(pollErr.response?.data?.detail || 'OAuth session expired.');
        }
      }, 1500);
    } catch (err) {
      setBusy(false);
      setError(err.response?.data?.detail || 'Failed to initiate Google sign-in.');
    }
  };

  const handleClearOAuthDefault = async () => {
    try {
      await gcpAuthApi.deleteOAuthConfig();
      await loadOAuthConfig();
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to clear saved OAuth configuration.');
    }
  };

  const handleStartGcloud = async () => {
    setError('');
    setBusy(true);
    stopPolling();
    openedUrlRef.current = '';
    setGcloudCode('');

    try {
      const res = await gcpAuthApi.startGcloudLogin();
      setGcloudSessionId(res.session_id);
      setGcloudLoginState({ status: res.status, auth_url: null, output_lines: [] });

      pollRef.current = setInterval(async () => {
        try {
          const st = await gcpAuthApi.getGcloudLoginStatus(res.session_id);
          setGcloudLoginState(st);

          if (st.auth_url && openedUrlRef.current !== st.auth_url) {
            openedUrlRef.current = st.auth_url;
            window.open(st.auth_url, 'scoutsuite_gcloud_oauth', 'width=560,height=700,scrollbars=yes');
          }

          if (st.status === 'completed') {
            stopPolling();
            setBusy(false);
            onAuthenticated({ sessionId: res.session_id, email: st.email || '' });
          } else if (st.status === 'failed' || st.status === 'cancelled') {
            stopPolling();
            setBusy(false);
            if (st.error) setError(st.error);
          }
        } catch (pollErr) {
          stopPolling();
          setBusy(false);
          setError(pollErr.response?.data?.detail || 'gcloud sign-in session expired.');
        }
      }, 1000);
    } catch (err) {
      setBusy(false);
      setError(err.response?.data?.detail || 'Failed to launch gcloud sign-in.');
    }
  };

  const handleSubmitGcloudCode = async () => {
    if (!gcloudCode.trim() || !gcloudSessionId) return;
    setError('');
    try {
      await gcpAuthApi.submitGcloudCode(gcloudSessionId, gcloudCode.trim());
      setGcloudCode('');
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to submit verification code.');
    }
  };

  const handleCancelGcloud = async () => {
    stopPolling();
    setBusy(false);
    if (gcloudSessionId) {
      try {
        await gcpAuthApi.cancelGcloudLogin(gcloudSessionId);
      } catch {
        // ignore
      }
    }
    setGcloudSessionId('');
    setGcloudLoginState(null);
  };

  const handleSwitchAccount = () => {
    stopPolling();
    setBusy(false);
    setOauthPendingState('');
    setOauthAuthUrl('');
    setGcloudSessionId('');
    setGcloudLoginState(null);
    setError('');
    if (onReset) onReset();
  };

  // Connected state banner (shared for OAuth & gcloud)
  if ((mode === 'user_account_oauth' || mode === 'user_account_gcloud') && sessionId) {
    return (
      <div className="p-4 bg-emerald-500/10 border border-emerald-500/30 rounded-xl flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <CheckCircle className="w-5 h-5 text-emerald-400 shrink-0" />
          <div className="min-w-0">
            <div className="text-xs font-semibold text-emerald-300">Google Account Signed In</div>
            <div className="text-xs text-slate-300 font-mono truncate">
              {email || 'Authenticated Google User'}
            </div>
          </div>
        </div>
        <button
          type="button"
          onClick={handleSwitchAccount}
          className="px-3 py-1.5 text-xs font-medium rounded-lg bg-dark-bg border border-dark-border text-slate-300 hover:text-white hover:border-slate-500 transition cursor-pointer shrink-0"
        >
          Switch Account
        </button>
      </div>
    );
  }

  // Existing environment ADC mode
  if (mode === 'user_account') {
    return (
      <div className="p-3.5 bg-dark-bg/60 rounded-xl border border-dark-border space-y-2 text-xs">
        <div className="flex items-center justify-between">
          <span className="text-slate-300 font-medium">Environment Google ADC Status</span>
          <button
            type="button"
            onClick={loadGcloudStatus}
            className="text-brand-400 hover:text-brand-300 flex items-center gap-1 cursor-pointer"
          >
            <RefreshCw className="w-3 h-3" /> Refresh
          </button>
        </div>
        {gcloudStatus ? (
          <div className="space-y-1 text-slate-400">
            <div>
              Application Default Credentials:{' '}
              <span className={gcloudStatus.has_adc ? 'text-emerald-400 font-semibold' : 'text-amber-400 font-semibold'}>
                {gcloudStatus.has_adc ? 'Detected' : 'Not Found'}
              </span>
            </div>
            {gcloudStatus.active_account && (
              <div>
                Active gcloud account:{' '}
                <span className="font-mono text-slate-200">{gcloudStatus.active_account}</span>
              </div>
            )}
            {!gcloudStatus.has_adc && (
              <p className="text-amber-400/90 pt-1">
                No existing ADC found. Switch to OAuth 2.0 Sign-In or gcloud Interactive Sign-In above, or run{' '}
                <code className="text-brand-400">gcloud auth application-default login</code> in your terminal.
              </p>
            )}
          </div>
        ) : (
          <p className="text-slate-400">Checking environment credentials...</p>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-3 p-4 bg-dark-bg/50 rounded-xl border border-dark-border text-xs">
      {error && (
        <div className="p-2.5 bg-red-500/10 border border-red-500/30 rounded-lg flex items-center gap-2 text-red-400">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {mode === 'user_account_oauth' && (
        <div className="space-y-3">
          {oauthConfig?.configured && !showCustomOAuthForm && (
            <div className="flex items-center justify-between bg-dark-card/80 px-3 py-2 rounded-lg border border-dark-border">
              <div className="flex items-center gap-2 text-slate-300">
                <KeyRound className="w-3.5 h-3.5 text-brand-400" />
                <span>OAuth Client ({oauthConfig.source}):</span>
                <span className="font-mono text-slate-400">{oauthConfig.client_id_masked}</span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowCustomOAuthForm(true)}
                  className="text-brand-400 hover:underline cursor-pointer"
                >
                  Change
                </button>
                {oauthConfig.source === 'db' && (
                  <button
                    type="button"
                    onClick={handleClearOAuthDefault}
                    className="text-slate-500 hover:text-red-400 cursor-pointer"
                  >
                    Clear
                  </button>
                )}
              </div>
            </div>
          )}

          {(showCustomOAuthForm || !oauthConfig?.configured) && (
            <div className="space-y-3 p-3 bg-dark-card/60 rounded-lg border border-dark-border/80">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-slate-200">Google OAuth 2.0 Client Configuration</span>
                {oauthConfig?.configured && (
                  <button
                    type="button"
                    onClick={() => setShowCustomOAuthForm(false)}
                    className="text-slate-400 hover:text-white cursor-pointer"
                  >
                    Use Saved Default
                  </button>
                )}
              </div>

              <div className="p-2.5 bg-dark-bg rounded-lg border border-dark-border space-y-1.5 text-[11px] text-slate-400">
                <div>
                  Create an OAuth 2.0 Client ID (Web application) in Google Cloud Console and add this Authorized Redirect URI:
                </div>
                <div className="flex items-center justify-between gap-2 bg-dark-card px-2.5 py-1.5 rounded border border-dark-border">
                  <code className="text-brand-400 break-all">{redirectUri}</code>
                  <button
                    type="button"
                    onClick={copyRedirectUri}
                    className="text-slate-400 hover:text-white flex items-center gap-1 shrink-0 cursor-pointer"
                  >
                    {copiedRedirect ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
                    <span>{copiedRedirect ? 'Copied' : 'Copy'}</span>
                  </button>
                </div>
              </div>

              <div>
                <label className="block text-slate-400 mb-1">Upload OAuth Client Secrets JSON (Optional)</label>
                <input
                  type="file"
                  accept=".json"
                  onChange={handleClientSecretsFile}
                  className="w-full text-xs text-slate-400 file:mr-3 file:py-1.5 file:px-3 file:rounded-lg file:border-0 file:text-xs file:font-semibold file:bg-brand-500/10 file:text-brand-400 hover:file:bg-brand-500/20"
                />
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <div>
                  <label className="block text-slate-400 mb-1">OAuth Client ID</label>
                  <input
                    type="text"
                    value={clientId}
                    onChange={(e) => { setClientId(e.target.value); setClientSecretsContent(''); }}
                    placeholder="1234567890-abc.apps.googleusercontent.com"
                    className="w-full bg-dark-bg border border-dark-border rounded-lg px-3 py-1.5 text-xs text-white focus:border-brand-500 focus:outline-none"
                  />
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">OAuth Client Secret</label>
                  <input
                    type="password"
                    value={clientSecret}
                    onChange={(e) => { setClientSecret(e.target.value); setClientSecretsContent(''); }}
                    placeholder="GOCSPX-..."
                    className="w-full bg-dark-bg border border-dark-border rounded-lg px-3 py-1.5 text-xs text-white focus:border-brand-500 focus:outline-none"
                  />
                </div>
              </div>

              <label className="flex items-center gap-2 text-slate-400 cursor-pointer">
                <input
                  type="checkbox"
                  checked={saveAsDefault}
                  onChange={(e) => setSaveAsDefault(e.target.checked)}
                  className="accent-brand-500"
                />
                <span>Save as default Google OAuth Client for future sign-ins</span>
              </label>
            </div>
          )}

          <button
            type="button"
            disabled={busy}
            onClick={handleStartOAuth}
            className="w-full flex items-center justify-center gap-2.5 bg-white hover:bg-slate-100 disabled:opacity-60 text-slate-900 font-semibold py-2.5 px-4 rounded-xl shadow transition cursor-pointer"
          >
            <GoogleLogo />
            <span>{busy ? 'Waiting for Google Sign-In...' : 'Sign in with Google'}</span>
          </button>

          {oauthAuthUrl && (
            <div className="text-[11px] text-slate-400 flex items-center justify-between gap-2 bg-dark-card px-3 py-2 rounded-lg border border-dark-border">
              <span>Popup didn&apos;t open?</span>
              <a
                href={oauthAuthUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="text-brand-400 hover:underline flex items-center gap-1 font-medium"
              >
                <span>Open Google Sign-In</span>
                <ExternalLink className="w-3 h-3" />
              </a>
            </div>
          )}
        </div>
      )}

      {mode === 'user_account_gcloud' && (
        <div className="space-y-3">
          {gcloudStatus && !gcloudStatus.gcloud_installed ? (
            <div className="p-3 bg-amber-500/10 border border-amber-500/30 rounded-lg text-amber-300 space-y-1">
              <div className="font-semibold">gcloud CLI not detected on this server</div>
              <p className="text-amber-200/80">
                Install the Google Cloud CLI in your environment or use the{' '}
                <strong>Google Account (OAuth 2.0 Sign-In)</strong> option without gcloud.
              </p>
            </div>
          ) : (
            <>
              <p className="text-slate-400">
                Launches an isolated <code className="text-brand-400">gcloud auth application-default login</code>{' '}
                flow so you can sign in with any Google Account without needing a Service Account key or OAuth Client ID.
              </p>

              {!gcloudSessionId ? (
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleStartGcloud}
                  className="w-full flex items-center justify-center gap-2.5 bg-white hover:bg-slate-100 disabled:opacity-60 text-slate-900 font-semibold py-2.5 px-4 rounded-xl shadow transition cursor-pointer"
                >
                  <GoogleLogo />
                  <span>{busy ? 'Starting gcloud sign-in...' : 'Sign in with Google (via gcloud)'}</span>
                </button>
              ) : (
                <div className="space-y-3 p-3 bg-dark-card rounded-lg border border-dark-border">
                  <div className="flex items-center justify-between">
                    <span className="text-slate-300 font-medium">
                      Status: <span className="text-brand-400 font-mono">{gcloudLoginState?.status || 'starting'}</span>
                    </span>
                    <button
                      type="button"
                      onClick={handleCancelGcloud}
                      className="text-slate-400 hover:text-red-400 cursor-pointer"
                    >
                      Cancel
                    </button>
                  </div>

                  {gcloudLoginState?.auth_url && (
                    <a
                      href={gcloudLoginState.auth_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="w-full flex items-center justify-center gap-2 bg-brand-500 hover:bg-brand-600 text-slate-950 font-semibold py-2 px-3 rounded-lg transition"
                    >
                      <ExternalLink className="w-4 h-4" />
                      <span>Open Google Sign-In Page</span>
                    </a>
                  )}

                  {gcloudLoginState?.status === 'needs_code' && (
                    <div className="space-y-2 pt-1">
                      <label className="block text-slate-300">Paste Authorization Code from Google:</label>
                      <div className="flex gap-2">
                        <input
                          type="text"
                          value={gcloudCode}
                          onChange={(e) => setGcloudCode(e.target.value)}
                          placeholder="4/0A..."
                          className="flex-1 bg-dark-bg border border-dark-border rounded-lg px-3 py-1.5 text-xs text-white focus:border-brand-500 focus:outline-none"
                        />
                        <button
                          type="button"
                          onClick={handleSubmitGcloudCode}
                          className="px-3 py-1.5 bg-brand-500 hover:bg-brand-600 text-slate-950 font-semibold rounded-lg cursor-pointer"
                        >
                          Submit
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
