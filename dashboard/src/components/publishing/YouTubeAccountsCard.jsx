import { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle, CheckCircle2, ExternalLink, Loader2, RefreshCw, ShieldCheck,
  Unplug, Youtube,
} from 'lucide-react';
import {
  disconnectAccount, errorMessage, listConnectedAccounts, reauthorizeAccount,
  startYouTubeConnect,
} from './publishingApi';

// Why a connection attempt ended the way it did. The API redirects with a
// reason code, never a provider message (which can echo request details), so
// every sentence here is ours.
const REASONS = {
  invalid_state: 'That connection link expired or was already used. Start again from this page.',
  access_denied: 'The connection was cancelled on Google\'s consent screen. Nothing was changed.',
  oauth_error: 'Google reported an error during the connection. Try again.',
  missing_code: 'Google did not return an authorization code. Try connecting again.',
  token_exchange: 'Google rejected the authorization code, which usually means it expired. Try again.',
  missing_scope: 'The YouTube upload and read permissions were not both granted. Connect again and allow access to your YouTube account.',
  no_refresh_token: 'Google did not issue a refresh token, so background publishing could not work. Remove SNIPZY from your Google account\'s third-party access and connect again.',
  // Only a successful channels.list that returned no items is reported as a
  // missing channel; every other Google failure keeps its own sentence.
  no_channel: 'Google reports that this account has no YouTube channel. Create a channel with that Google account, then connect again.',
  insufficient_permissions: 'Google refused to read the channel because the YouTube read permission was not granted. Reconnect and allow access to your YouTube account.',
  api_disabled: 'The YouTube Data API v3 is not enabled for this Google Cloud project. Enable it in Google Cloud Console, then connect again.',
  quota_exceeded: 'The YouTube Data API quota for this project is exhausted. Try again after the daily quota resets.',
  invalid_credentials: 'Google rejected the saved authorization while reading the channel. Reconnect the channel.',
  network: 'Could not reach Google to read the channel. Check the server\'s connection to the internet and try again.',
  provider_error: 'Google could not return the channel. Try again; if it keeps failing, check the server logs for the API error code.',
  not_configured: 'Direct YouTube publishing is not configured on this deployment.',
  encryption_unavailable: 'YouTube tokens cannot be stored: YOUTUBE_TOKEN_ENCRYPTION_KEY is missing or invalid.',
  internal: 'The connection could not be completed. Try again.',
};

function returnNotice(outcome) {
  if (!outcome) return null;
  if (outcome.outcome === 'connected') {
    return { tone: 'ok', text: 'YouTube channel connected. It can now publish clips directly.' };
  }
  if (outcome.outcome === 'cancelled') {
    return { tone: 'muted', text: REASONS[outcome.reason] || REASONS.access_denied };
  }
  return { tone: 'error', text: REASONS[outcome.reason] || REASONS.internal };
}

const toneClass = (tone) => (tone === 'ok'
  ? 'border-ok/30 bg-ok/10 text-ok'
  : tone === 'error'
    ? 'border-danger/30 bg-danger/10 text-danger'
    : 'border-rule bg-paper/60 text-muted');

export default function YouTubeAccountsCard({ justConnected = null, onNavigate }) {
  const [accounts, setAccounts] = useState([]);
  const [youtube, setYoutube] = useState(null);     // providers.youtube
  const [status, setStatus] = useState('loading');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState(() => returnNotice(justConnected));
  const [busy, setBusy] = useState('');
  const [redirecting, setRedirecting] = useState(false);

  const load = useCallback(async () => {
    setStatus((previous) => (previous === 'ready' ? 'refreshing' : 'loading'));
    try {
      const data = await listConnectedAccounts();
      setAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
      setYoutube(data?.providers?.youtube || null);
      setError('');
      setStatus('ready');
    } catch (err) {
      setError(errorMessage(err, 'Could not load connected accounts.'));
      setStatus('error');
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { setNotice(returnNotice(justConnected)); }, [justConnected]);

  const go = async (request) => {
    // A full-page navigation to Google: the consent screen (and the code it
    // returns) must never pass through React.
    setBusy('connect');
    setError('');
    try {
      const data = await request();
      const url = data?.authorize_url;
      if (!url) throw new Error('The server did not return an authorization URL.');
      setRedirecting(true);
      window.location.assign(url);
    } catch (err) {
      setBusy('');
      setError(errorMessage(err, 'Could not start the YouTube connection.'));
    }
  };

  const disconnect = async (account) => {
    const label = account.channel_title || account.channel_id;
    if (!window.confirm(`Disconnect ${label}? Uploads queued for it will fail until you reconnect.`)) {
      return;
    }
    setBusy(account.id);
    setError('');
    setNotice(null);
    try {
      const result = await disconnectAccount(account.id);
      setAccounts((current) => current.filter((row) => row.id !== account.id));
      setNotice({
        tone: 'ok',
        text: result?.revoked
          ? `${label} disconnected and the Google grant was revoked.`
          : `${label} disconnected. Google could not be reached to revoke the grant; you can remove it in your Google account settings.`,
      });
    } catch (err) {
      setError(errorMessage(err, 'Could not disconnect this channel.'));
    } finally {
      setBusy('');
    }
  };

  const configured = Boolean(youtube?.configured);
  const missing = youtube?.missing || [];

  return (
    <section className="card mt-6 p-4 sm:p-6">
      <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-input bg-paper3 text-brass">
            <Youtube size={19} />
          </span>
          <div className="min-w-0">
            <h2 className="font-medium text-ink">YouTube · direct</h2>
            <p className="mt-1 max-w-xl text-xs leading-relaxed text-muted">
              Publish clips straight to a channel with the YouTube Data API, using that
              channel&apos;s own Google authorization. Uploads are private unless you choose
              otherwise.
            </p>
          </div>
        </div>
        <div className="flex gap-2">
          <button className="btn-quiet px-3 py-2 text-xs" onClick={load}
            disabled={status === 'loading' || status === 'refreshing'}>
            <RefreshCw size={13} className={status === 'refreshing' ? 'animate-spin' : undefined} />
            Refresh
          </button>
          <button
            className="btn-primary px-3 py-2 text-xs"
            onClick={() => go(startYouTubeConnect)}
            disabled={!configured || Boolean(busy) || redirecting}
            title={configured ? undefined : 'Set the YouTube OAuth variables first'}
          >
            {busy === 'connect'
              ? <Loader2 size={13} className="animate-spin" />
              : <Youtube size={13} />}
            {redirecting ? 'Opening Google…' : 'Connect YouTube'}
          </button>
        </div>
      </div>

      {notice && (
        <p role="status" className={`mb-4 rounded-input border p-3 text-xs ${toneClass(notice.tone)}`}>
          {notice.text}
        </p>
      )}
      {error && <p role="alert" className="mb-4 text-sm text-danger">{error}</p>}

      {!configured && youtube && (
        <div className="mb-4 rounded-input border border-warn/30 bg-warn/10 p-3 text-xs leading-relaxed text-warn">
          <p className="flex items-center gap-1.5 font-medium">
            <AlertCircle size={13} /> OAuth is not configured on this server
          </p>
          <p className="mt-1">
            Direct YouTube publishing needs {missing.length ? missing.join(', ') : 'OAuth settings'}.
            Until then, YouTube posting stays available through Upload-Post.
          </p>
        </div>
      )}

      {status === 'loading' && !accounts.length ? (
        <div className="flex justify-center py-8"><Loader2 size={20} className="animate-spin text-brass" /></div>
      ) : !accounts.length ? (
        <div className="rounded-input border border-dashed border-rule2 px-4 py-7 text-center">
          <Youtube size={22} className="mx-auto mb-2 text-muted" />
          <p className="text-sm text-ink2">No channel connected directly</p>
          <p className="mx-auto mt-1 max-w-md text-xs leading-relaxed text-muted">
            {configured
              ? 'Connect a channel to publish with the official YouTube API. Upload-Post keeps working for every other destination.'
              : 'Add the YouTube OAuth variables to the server to enable this, then connect a channel here.'}
          </p>
          {!configured && onNavigate && (
            <button className="btn-quiet mt-4 px-3 py-2 text-xs" onClick={() => onNavigate('settings')}>
              Open settings
            </button>
          )}
        </div>
      ) : (
        <div className="space-y-2">
          {accounts.map((account) => {
            const ready = account.status === 'CONNECTED';
            return (
              <article key={account.id}
                className="flex flex-wrap items-center gap-3 rounded-input border border-rule bg-paper/60 p-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-input bg-paper3 text-ink2">
                  {ready ? <CheckCircle2 size={17} className="text-ok" /> : <AlertCircle size={17} className="text-warn" />}
                </span>
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-ink">
                    {account.channel_title || 'YouTube channel'}
                  </p>
                  <p className="readout mt-0.5 truncate" title={account.channel_id}>{account.channel_id}</p>
                  <p className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
                    <span className={ready ? 'badge-ok' : 'badge-warn'}>
                      {ready ? 'Connected' : 'Reconnect needed'}
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <ShieldCheck size={11} />
                      {(account.scopes || []).map((scope) => scope.split('/').pop()).join(', ') || 'no scopes recorded'}
                    </span>
                  </p>
                  {!ready && account.last_error && (
                    <p className="mt-1 text-[11px] text-warn">{account.last_error}</p>
                  )}
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    className="btn-quiet px-3 py-1.5 text-xs"
                    disabled={Boolean(busy) || redirecting}
                    onClick={() => go(() => reauthorizeAccount(account.id))}
                  >
                    {busy === 'connect' ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
                    {ready ? 'Reconnect' : 'Reauthorize'}
                  </button>
                  <button
                    className="btn-danger px-3 py-1.5 text-xs"
                    disabled={Boolean(busy)}
                    onClick={() => disconnect(account)}
                  >
                    {busy === account.id ? <Loader2 size={12} className="animate-spin" /> : <Unplug size={12} />}
                    Disconnect
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      )}

      <p className="mt-4 flex flex-wrap items-center gap-1.5 text-[11px] leading-relaxed text-muted">
        <ExternalLink size={11} />
        Google Cloud setup: enable the YouTube Data API v3, register {youtube?.redirect_uri || 'the callback URL'} as an
        authorized redirect URI, and paste the client id and secret into the server&apos;s environment.
      </p>
    </section>
  );
}
