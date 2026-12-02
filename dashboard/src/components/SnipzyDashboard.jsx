import React, { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle, ArrowDownRight, ArrowRight, CalendarClock, CheckCircle2,
  Clock3, ExternalLink, Film, History, Loader2, Play, Plus, RefreshCw,
  Settings, Share2, Video, Youtube,
} from 'lucide-react';
import { apiJson } from '../lib/api';
import { getApiUrl } from '../config';
import { SOCIAL_PLATFORMS } from '../lib/socialPlatforms';
import HistoryTab from './HistoryTab';
import YouTubeAccountsCard from './publishing/YouTubeAccountsCard';

const PLATFORM_LOOKUP = Object.fromEntries(SOCIAL_PLATFORMS.map((p) => [p.value, p]));
const TIKTOK = { value: 'tiktok', label: 'TikTok', Icon: Video };
const YOUTUBE = { value: 'youtube', label: 'YouTube', Icon: Youtube };

const fmtDate = (value, options = { month: 'short', day: 'numeric', year: 'numeric' }) => {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date.toLocaleDateString(undefined, options) : 'Date unavailable';
};

const fmtDateTime = (value) => {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime())
    ? date.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
    : 'Time unavailable';
};

const errorText = (err) => err?.detail || 'Could not load this data. Check the connection and try again.';
const responseArray = (...values) => values.find(Array.isArray) || null;

function Panel({ title, icon: Icon, action, children, className = '' }) {
  return (
    <section className={`card min-w-0 p-4 sm:p-5 ${className}`}>
      <div className="mb-4 flex items-center justify-between gap-3">
        <h2 className="flex min-w-0 items-center gap-2 font-medium text-ink">
          {Icon && React.createElement(Icon, { size: 16, className: 'shrink-0 text-brass' })}
          <span className="truncate">{title}</span>
        </h2>
        {action}
      </div>
      {children}
    </section>
  );
}

function EmptyState({ icon: Icon = Film, title, detail, action }) {
  return (
    <div className="rounded-input border border-dashed border-rule2 px-4 py-7 text-center">
      {React.createElement(Icon, { size: 22, className: 'mx-auto mb-2 text-muted' })}
      <p className="text-sm text-ink2">{title}</p>
      {detail && <p className="mx-auto mt-1 max-w-md text-xs leading-relaxed text-muted">{detail}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

function StatCard({ label, value, detail, icon: Icon }) {
  return (
    <div className="card p-4 sm:p-5">
      <div className="mb-3 flex items-center justify-between gap-3">
        <p className="text-xs text-muted">{label}</p>
        <span className="flex h-8 w-8 items-center justify-center rounded-input bg-paper3 text-brass">
          {React.createElement(Icon, { size: 16 })}
        </span>
      </div>
      <p className="font-display text-3xl leading-none text-ink">{value}</p>
      <p className="mt-2 text-[11px] text-muted">{detail}</p>
    </div>
  );
}

function useDashboardData({ apiKey, profile, libraryAvailable }) {
  const [data, setData] = useState({ projects: [], videos: [], scheduled: [], posts: [] });
  const [loaded, setLoaded] = useState(false);
  const [errors, setErrors] = useState({});

  useEffect(() => {
    let current = true;
    setLoaded(false);
    const headers = apiKey ? { 'X-Upload-Post-Key': apiKey } : {};
    const query = profile ? `?user=${encodeURIComponent(profile)}` : '';
    const load = async () => {
      const tasks = [];
      if (libraryAvailable) {
        tasks.push(['projects', apiJson('/api/projects')]);
        tasks.push(['videos', apiJson('/api/history')]);
      }
      if (profile && (apiKey || libraryAvailable)) {
        tasks.push(['scheduled', apiJson(`/api/social/scheduled${query}`, { headers })]);
        tasks.push(['posts', apiJson(`/api/social/analytics/posts?limit=50${query ? `&${query.slice(1)}` : ''}`, { headers })]);
      }
      const settled = await Promise.all(tasks.map(async ([key, request]) => {
        try { return [key, await request, null]; }
        catch (err) { return [key, null, errorText(err)]; }
      }));
      if (!current) return;
      const next = { projects: [], videos: [], scheduled: [], posts: [] };
      const nextErrors = {};
      for (const [key, result, error] of settled) {
        if (error) nextErrors[key] = error;
        else {
          const rows = key === 'projects' ? responseArray(result?.projects)
            : key === 'videos' ? responseArray(result?.videos)
              : key === 'scheduled' ? responseArray(result?.scheduled_posts)
                : responseArray(result?.posts, result?.data, result?.items);
          if (!rows) nextErrors[key] = 'The backend returned data in an unexpected format.';
          else next[key] = rows;
        }
      }
      setData(next);
      setErrors(nextErrors);
      setLoaded(true);
    };
    load();
    return () => { current = false; };
  }, [apiKey, profile, libraryAvailable]);

  return { ...data, loaded, errors };
}

function ConnectedAccountRows({ connected = [], onConnect, compact = false }) {
  const rows = [YOUTUBE, TIKTOK];
  return (
    <div className={compact ? 'space-y-2' : 'grid gap-4 sm:grid-cols-2'}>
      {rows.map(({ value, label, Icon }) => {
        const isConnected = connected.includes(value);
        return (
          <div key={value} className="flex min-w-0 items-center gap-3 rounded-input border border-rule bg-paper/60 p-3">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-input bg-paper3 text-ink2">{React.createElement(Icon, { size: 17 })}</span>
            <div className="min-w-0 flex-1">
              <p className="text-sm font-medium text-ink">{label}</p>
              <p className={`mt-0.5 text-[11px] ${isConnected ? 'text-ok' : 'text-muted'}`}>
                {isConnected ? 'Connected via Upload-Post' : 'Not connected via Upload-Post'}
              </p>
            </div>
            {isConnected
              ? <CheckCircle2 size={16} className="shrink-0 text-ok" aria-label="Connected" />
              : onConnect && <button className="btn-quiet px-3 py-1.5 text-xs" onClick={onConnect}>Connect</button>}
          </div>
        );
      })}
    </div>
  );
}

export function OverviewPage({ onNavigate, apiKey, profile, userProfiles, libraryAvailable, requireLogin, onSignIn, currentJob, status, results, profileName }) {
  const { projects, videos, scheduled, posts, loaded, errors } = useDashboardData({ apiKey, profile, libraryAvailable });
  const connected = userProfiles.find((p) => p.username === profile)?.connected || [];
  const clipCount = libraryAvailable
    ? videos.length
    : (Array.isArray(results?.clips) ? results.clips.length : 0);
  const videoCount = libraryAvailable
    ? (errors.projects ? new Set(videos.map((v) => v.job_id).filter(Boolean)).size : projects.length)
    : (currentJob ? 1 : 0);
  const publishedCount = posts.filter((post) => post?.published_at || post?.post_url || post?.url).length;
  const recentProjects = projects.slice(0, 4);
  const recentPosts = posts.slice(0, 4);

  const currentActivity = currentJob ? {
    title: status === 'processing' ? 'Clip generation in progress' : status === 'complete' ? 'Clips generated' : status === 'error' ? 'Processing failed' : 'Video ready to process',
    detail: `${Array.isArray(results?.clips) ? results.clips.length : 0} clip${results?.clips?.length === 1 ? '' : 's'} in the current session`,
  } : null;

  return (
    <div className="h-full overflow-y-auto custom-scrollbar">
      <div className="mx-auto max-w-7xl space-y-5 p-4 sm:p-6 lg:p-8">
        <header className="flex flex-col justify-between gap-4 sm:flex-row sm:items-end">
          <div>
            <p className="eyebrow mb-2">SNIPZY AI · WORKSPACE</p>
            <h1 className="font-display text-3xl text-ink sm:text-4xl">Welcome back{profileName ? `, ${profileName}` : ''}</h1>
            <p className="mt-2 text-sm text-muted">Your video projects and publishing activity, at a glance.</p>
          </div>
          <div className="flex gap-2">
            <button className="btn-primary px-4 py-2.5" onClick={() => onNavigate('dashboard')}><Plus size={16} /> Quick create</button>
            <button className="btn-quiet px-3" onClick={() => onNavigate('settings')} aria-label="Open settings" title="Settings"><Settings size={17} /></button>
          </div>
        </header>

        {requireLogin && <div className="flex flex-col gap-3 rounded-input border border-rule bg-paper2 p-4 sm:flex-row sm:items-center sm:justify-between"><div><p className="text-sm font-medium text-ink">Sign in to view your saved projects</p><p className="mt-1 text-xs text-muted">Your account library and publishing activity are available after sign in.</p></div><button className="btn-quiet px-4 py-2 text-xs" onClick={onSignIn}>Sign in</button></div>}

        <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
          <StatCard label="Total videos" value={errors.videos || (!libraryAvailable && !currentJob) ? '—' : videoCount} detail={errors.projects ? 'Counted from saved clip projects' : libraryAvailable ? 'Saved projects' : currentJob ? 'Current session only' : requireLogin ? 'Sign in to view saved projects' : 'No local history endpoint'} icon={Film} />
          <StatCard label="Clips generated" value={errors.videos || (!libraryAvailable && !currentJob) ? '—' : clipCount} detail={errors.videos ? 'Backend history unavailable' : libraryAvailable ? 'Saved clips' : currentJob ? 'Current session only' : requireLogin ? 'Sign in to view saved clips' : 'No local history endpoint'} icon={Video} />
          <StatCard label="Scheduled posts" value={loaded && profile && !errors.scheduled ? scheduled.length : '—'} detail={errors.scheduled ? 'Schedule unavailable' : profile ? 'Upload-Post schedule' : 'Connect an account to load'} icon={CalendarClock} />
          <StatCard label="Published videos" value={loaded && profile && !errors.posts ? publishedCount : '—'} detail={errors.posts ? 'Post analytics unavailable' : profile ? 'From post analytics' : 'Connect an account to load'} icon={CheckCircle2} />
        </div>

        <div className="grid gap-5 xl:grid-cols-[1.3fr_1fr]">
          <Panel title="Recent projects" icon={Film} action={<button className="text-xs text-brass hover:text-ink" onClick={() => onNavigate('history')}>View all <ArrowRight size={13} className="ml-1 inline" /></button>}>
            {recentProjects.length ? <div className="divide-y divide-rule">
              {recentProjects.map((project) => (
                <button key={project.job_id} onClick={() => onNavigate('history')} className="flex w-full items-center gap-3 py-3 text-left hover:bg-paper3/40">
                  <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-input bg-paper3 text-brass"><Film size={16} /></span>
                  <span className="min-w-0 flex-1"><span className="block truncate text-sm text-ink">{project.title || 'Untitled video'}</span><span className="mt-0.5 block text-xs text-muted">{fmtDate(project.created_at)} · {Number(project.clip_count) || 0} clips</span></span>
                  <ArrowRight size={15} className="shrink-0 text-muted" />
                </button>
              ))}
            </div> : currentActivity
              ? <div className="flex items-center gap-3 rounded-input border border-rule bg-paper/60 p-3"><span className="text-brass"><Film size={17} /></span><div className="min-w-0"><p className="text-sm text-ink">{currentActivity.title}</p><p className="mt-1 text-xs text-muted">{currentActivity.detail}</p></div><span className="badge-brass ml-auto">{status}</span></div>
              : <EmptyState icon={errors.projects ? AlertCircle : Film} title={errors.projects ? 'Could not load projects' : loaded && libraryAvailable ? 'No projects yet' : requireLogin ? 'Sign in to view saved projects' : 'Project history is unavailable'} detail={errors.projects || (libraryAvailable ? 'Create a clip project and it will appear here.' : requireLogin ? 'Sign in to load your account library and saved activity.' : 'This self-hosted backend does not expose a project history endpoint yet. Current-session work appears here while available.')} action={<button className="btn-quiet px-3 py-2 text-xs" onClick={() => requireLogin ? onSignIn?.() : onNavigate('dashboard')}>{requireLogin ? 'Sign in' : 'Create clips'}</button>} />}
          </Panel>

          <Panel title="Upcoming publishing" icon={CalendarClock} action={<button className="text-xs text-brass hover:text-ink" onClick={() => onNavigate('publishing-queue')}>Open queue <ArrowRight size={13} className="ml-1 inline" /></button>}>
            {scheduled.length ? <div className="space-y-2">
              {scheduled.slice(0, 4).map((post) => <div key={post.job_id || post.id} className="flex items-start gap-3 rounded-input border border-rule bg-paper/60 p-3"><Clock3 size={15} className="mt-0.5 shrink-0 text-brass" /><div className="min-w-0"><p className="truncate text-sm text-ink">{post.title || post.caption || 'Scheduled clip'}</p><p className="mt-1 text-xs text-muted">{fmtDateTime(post.scheduled_date)} · {platformNames(post.platforms || post.platform)}</p></div></div>)}
            </div> : <EmptyState icon={CalendarClock} title={profile ? 'No scheduled posts' : 'No connected publishing profile'} detail={errors.scheduled || (profile ? 'Posts scheduled through Upload-Post will appear here.' : 'Connect Upload-Post to view your scheduled posts.')} />}
          </Panel>
        </div>

        <div className="grid gap-5 xl:grid-cols-2">
          <Panel title="Recent activity" icon={History}>
            {currentActivity || recentPosts.length ? <div className="space-y-3">
              {currentActivity && <ActivityRow icon={status === 'error' ? AlertCircle : status === 'processing' ? Loader2 : CheckCircle2} title={currentActivity.title} detail={currentActivity.detail} tone={status === 'error' ? 'text-danger' : status === 'processing' ? 'text-brass' : 'text-ok'} />}
              {recentPosts.map((post, index) => <ActivityRow key={post.id || post.post_url || index} icon={ArrowDownRight} title={post.title || post.caption || `${post.platform || 'Social'} post published`} detail={`${post.platform || 'Platform'} · ${fmtDate(post.published_at || post.created_at)}`} tone="text-ok" link={post.post_url || post.url} />)}
            </div> : <EmptyState icon={History} title="No recent activity" detail={errors.posts || 'Generated clips and published posts will be listed here when the backend has records.'} />}
          </Panel>
          <Panel title="Connected social accounts" icon={Share2} action={<button className="text-xs text-brass hover:text-ink" onClick={() => onNavigate('connected-accounts')}>Manage <ArrowRight size={13} className="ml-1 inline" /></button>}>
            {userProfiles.length ? <ConnectedAccountRows connected={connected} compact /> : <EmptyState icon={Share2} title="Accounts not loaded" detail={apiKey ? 'Connect or refresh the Upload-Post profile from Connected Accounts.' : 'Add an Upload-Post API key in Settings to check linked YouTube and TikTok accounts.'} action={<button className="btn-quiet px-3 py-2 text-xs" onClick={() => onNavigate('connected-accounts')}>Connected accounts</button>} />}
          </Panel>
        </div>
      </div>
    </div>
  );
}

function ActivityRow({ icon: Icon, title, detail, tone, link }) {
  return <div className="flex items-start gap-3">{React.createElement(Icon, { size: 15, className: `mt-0.5 shrink-0 ${tone}` })}<div className="min-w-0 flex-1"><p className="text-sm text-ink">{title}</p><p className="mt-1 text-xs text-muted">{detail}</p></div>{link && /^https?:\/\//.test(link) && <a href={link} target="_blank" rel="noreferrer" className="text-muted hover:text-brass" aria-label="Open published post"><ExternalLink size={14} /></a>}</div>;
}

function platformNames(value) {
  const items = Array.isArray(value) ? value : typeof value === 'string' ? value.split(/[\s,]+/) : [];
  return items.map((item) => PLATFORM_LOOKUP[item.toLowerCase()]?.label || item).join(', ') || 'Platform unavailable';
}

export function MyVideosPage({ libraryAvailable, requireLogin, onSignIn, jobId, status, results, onNavigate, onEdit, onReopenProject }) {
  if (requireLogin) {
    return <div className="h-full overflow-y-auto custom-scrollbar"><div className="mx-auto max-w-5xl p-4 sm:p-6 lg:p-8">
      <PageHeading eyebrow="LIBRARY" title="My videos" detail="Sign in to access your saved projects and clips." />
      <div className="card mt-6 p-8 text-center"><Film size={28} className="mx-auto mb-4 text-brass" /><h2 className="font-display text-2xl text-ink">Your library is linked to your account</h2><p className="mx-auto mt-2 max-w-md text-sm text-muted">Sign in with the email address you used to create your clips.</p><button onClick={onSignIn} className="btn-primary mt-5 px-4 py-2">Sign in</button></div>
    </div></div>;
  }
  if (libraryAvailable) {
    return (
      <div className="h-full overflow-y-auto custom-scrollbar">
        <div className="mx-auto max-w-7xl p-4 sm:p-6 lg:p-8">
          <PageHeading eyebrow="LIBRARY" title="My videos" detail="Projects and clips saved to your account." action={<button className="btn-primary px-4 py-2" onClick={() => onNavigate('dashboard')}><Plus size={15} /> Create clips</button>} />
          <div className="mt-6"><HistoryTab onReopenProject={onReopenProject} /></div>
        </div>
      </div>
    );
  }

  const clips = results?.clips || [];
  return (
    <div className="h-full overflow-y-auto custom-scrollbar">
      <div className="mx-auto max-w-7xl p-4 sm:p-6 lg:p-8">
        <PageHeading eyebrow="LIBRARY" title="My videos" detail="The local API does not expose a persistent project-list endpoint. This view shows the current in-session project only." action={<button className="btn-primary px-4 py-2" onClick={() => onNavigate('dashboard')}><Plus size={15} /> Create clips</button>} />
        <div className="mt-6">
          {jobId && clips.length ? <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {clips.map((clip, index) => <article key={`${jobId}-${index}`} className="card overflow-hidden">
              <div className="aspect-[9/16] bg-black"><video src={getApiUrl(clip.video_url)} controls preload="metadata" className="h-full w-full object-contain" /></div>
              <div className="space-y-3 p-4"><div><p className="line-clamp-2 text-sm font-medium text-ink">{clip.video_title_for_youtube_short || `Clip ${index + 1}`}</p><p className="mt-1 text-xs text-muted">Current session · {statusLabel(status)}</p></div><div className="flex gap-2"><button className="btn-quiet flex-1 px-3 py-2 text-xs" onClick={() => { onNavigate('dashboard'); onEdit(index); }}><Play size={14} /> View / edit</button><a className="btn-quiet px-3 py-2 text-xs" href={getApiUrl(clip.video_url)} download><ArrowDownRight size={14} /> Download</a></div></div>
            </article>)}
          </div> : <EmptyState icon={Film} title={status === 'processing' ? 'Video is processing' : 'No videos in this session'} detail={status === 'processing' ? 'Your current project will appear here when clips are ready.' : 'Create a clip project to see its generated clips here. Local project history is not exposed by this backend.'} action={<button className="btn-primary px-4 py-2" onClick={() => onNavigate('dashboard')}><Plus size={15} /> Create clips</button>} />}
        </div>
      </div>
    </div>
  );
}

function PageHeading({ eyebrow, title, detail, action }) {
  return <header className="flex flex-col justify-between gap-4 sm:flex-row sm:items-end"><div><p className="eyebrow mb-2">{eyebrow}</p><h1 className="font-display text-3xl text-ink sm:text-4xl">{title}</h1><p className="mt-2 max-w-2xl text-sm text-muted">{detail}</p></div>{action}</header>;
}

function statusLabel(status) {
  return ({ processing: 'Processing', complete: 'Ready', error: 'Failed' })[status] || 'Draft';
}

export function PublishingQueuePage({ apiKey, profile, canLoad, onNavigate }) {
  const [posts, setPosts] = useState(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState('all');
  const [busy, setBusy] = useState(null);
  const [notice, setNotice] = useState('');
  const reload = useCallback(async () => {
    setError('');
    if (!canLoad || !profile) { setPosts([]); return; }
    try {
      const user = `?user=${encodeURIComponent(profile)}`;
      const headers = apiKey ? { 'X-Upload-Post-Key': apiKey } : {};
      const result = await apiJson(`/api/social/scheduled${user}`, { headers });
      if (!Array.isArray(result?.scheduled_posts)) {
        setPosts([]);
        setError('The scheduling endpoint returned data in an unexpected format.');
        return;
      }
      setPosts(result.scheduled_posts);
    } catch (err) { setError(errorText(err)); setPosts([]); }
  }, [apiKey, canLoad, profile]);
  useEffect(() => { setPosts(null); reload(); }, [reload]);
  const headers = apiKey ? { 'X-Upload-Post-Key': apiKey } : {};
  const visible = (posts || []).filter((post) => filter === 'all' || (Array.isArray(post.platforms) ? post.platforms : [post.platform]).some((p) => String(p || '').toLowerCase() === filter));
  const cancel = async (post) => {
    const id = post.job_id;
    if (!id || !window.confirm('Cancel this scheduled post?')) return;
    setBusy(id); setNotice(''); setError('');
    try {
      await apiJson(`/api/social/scheduled/${encodeURIComponent(id)}?user=${encodeURIComponent(profile)}`, { method: 'DELETE', headers });
      setPosts((current) => current.filter((item) => (item.job_id || item.id) !== id));
      setNotice('Scheduled post cancelled.');
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(null); }
  };

  return (
    <div className="h-full overflow-y-auto custom-scrollbar">
      <div className="mx-auto max-w-7xl p-4 sm:p-6 lg:p-8">
        <PageHeading eyebrow="PUBLISHING" title="Publishing queue" detail="Scheduled posts returned by your connected Upload-Post profile." action={<button className="btn-quiet px-4 py-2" onClick={reload} disabled={!canLoad || !profile}><RefreshCw size={15} /> Refresh</button>} />
        <div className="mt-6 flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap gap-2">
            <button className={filter === 'all' ? 'btn-primary px-3 py-2 text-xs' : 'btn-quiet px-3 py-2 text-xs'} onClick={() => setFilter('all')}>All platforms</button>
            {[YOUTUBE, TIKTOK].map((p) => <button key={p.value} className={filter === p.value ? 'btn-primary px-3 py-2 text-xs' : 'btn-quiet px-3 py-2 text-xs'} onClick={() => setFilter(p.value)}>{p.label}</button>)}
          </div>
          <p className="text-xs text-muted">Schedule editing is not exposed by the existing API; cancel and reschedule from a clip when needed.</p>
        </div>
        {notice && <p role="status" className="mt-4 text-sm text-ok">{notice}</p>}
        {error && posts?.length > 0 && <p role="alert" className="mt-4 text-sm text-danger">{error}</p>}
        <div className="mt-5">
          {!canLoad || !profile ? (
            <EmptyState icon={CalendarClock} title="Publishing profile not connected" detail="Connect an Upload-Post profile and set it as active to see scheduled posts. SNIPZY does not currently publish through direct YouTube or TikTok OAuth." action={<button className="btn-quiet px-3 py-2 text-xs" onClick={() => onNavigate('connected-accounts')}>Connected accounts</button>} />
          ) : posts === null ? (
            <div className="flex justify-center py-16"><Loader2 size={22} className="animate-spin text-brass" /></div>
          ) : error ? (
            <EmptyState icon={AlertCircle} title="Schedule unavailable" detail={error} />
          ) : visible.length ? (
            <div className="overflow-hidden rounded-card border border-rule">
              <div className="hidden grid-cols-[minmax(0,2fr)_minmax(130px,1fr)_minmax(130px,1fr)_auto] gap-4 border-b border-rule bg-paper2 px-4 py-3 text-[11px] uppercase tracking-wide text-muted sm:grid"><span>Clip</span><span>Platforms</span><span>Scheduled for</span><span>Status</span></div>
              <div className="divide-y divide-rule">
                {visible.map((post) => {
                  const id = post.job_id || post.id;
                  const cancelId = post.job_id;
                  return <article key={id || `${post.scheduled_date}-${post.title}`} className="grid gap-3 bg-paper/40 px-4 py-4 sm:grid-cols-[minmax(0,2fr)_minmax(130px,1fr)_minmax(130px,1fr)_auto] sm:items-center">
                    <div className="min-w-0"><p className="truncate text-sm font-medium text-ink">{post.title || post.caption || post.video_title || 'Scheduled clip'}</p><p className="mt-1 truncate text-xs text-muted">{post.profile_username || profile}</p></div>
                    <p className="text-xs text-ink2">{platformNames(post.platforms || post.platform)}</p>
                    <p className="text-xs text-ink2">{fmtDateTime(post.scheduled_date)}</p>
                    <div className="flex items-center justify-between gap-2 sm:justify-end"><span className="badge-brass">Scheduled</span><button className="btn-quiet px-2.5 py-1.5 text-xs" disabled title="Schedule editing is not supported by the existing backend">Edit</button><button className="btn-danger px-3 py-1.5 text-xs" onClick={() => cancel(post)} disabled={!cancelId || busy === cancelId} title={!cancelId ? 'This schedule has no job ID supported by the cancel endpoint' : undefined}>{busy === cancelId ? <Loader2 size={13} className="animate-spin" /> : 'Cancel'}</button></div>
                  </article>;
                })}
              </div>
            </div>
          ) : (
            <EmptyState icon={CalendarClock} title={filter === 'all' ? 'Queue is empty' : `No ${PLATFORM_LOOKUP[filter]?.label || filter} posts scheduled`} detail="Posts scheduled through the existing Upload-Post integration appear here. Nothing is published from this empty state." />
          )}
        </div>
      </div>
    </div>
  );
}

export function ConnectedAccountsPage({ userProfiles, profilesState = 'idle', selectedProfile, apiKey, onConnect, onRefresh, onSelectProfile, onNavigate, justConnected = null }) {
  const profile = userProfiles.find((p) => p.username === selectedProfile) || userProfiles[0];
  const connected = profile?.connected || [];
  return <div className="h-full overflow-y-auto custom-scrollbar"><div className="mx-auto max-w-5xl p-4 sm:p-6 lg:p-8">
    <PageHeading eyebrow="INTEGRATIONS" title="Connected accounts" detail="Channels connected directly to SNIPZY are listed first; the Upload-Post profile below reports which networks it posts to." action={apiKey ? <button className="btn-quiet px-4 py-2" onClick={onRefresh}><RefreshCw size={15} /> Refresh status</button> : null} />
    <YouTubeAccountsCard justConnected={justConnected} onNavigate={onNavigate} />
    {userProfiles.length > 1 && <label className="mt-6 block max-w-sm text-xs text-muted">Upload-Post profile<select value={selectedProfile || profile?.username || ''} onChange={(e) => onSelectProfile(e.target.value)} className="input-field mt-2">{userProfiles.map((item) => <option key={item.username} value={item.username}>{item.username}</option>)}</select></label>}
    <section className="card mt-6 p-4 sm:p-6"><div className="mb-5 flex items-start gap-3"><span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-input bg-paper3 text-brass"><Share2 size={19} /></span><div><h2 className="font-medium text-ink">Upload-Post connection</h2><p className="mt-1 text-xs text-muted">SNIPZY reads platform status from the selected profile. API keys stay in this browser and are never displayed here.</p></div></div>
      {profilesState === 'error' && userProfiles.length > 0 && <p role="alert" className="mb-4 text-sm text-danger">Could not refresh profile status. Showing the last data loaded.</p>}
      {userProfiles.length ? <ConnectedAccountRows connected={connected} onConnect={onConnect} />
        : profilesState === 'loading' ? <div className="flex justify-center py-8"><Loader2 size={20} className="animate-spin text-brass" /></div>
          : profilesState === 'error' ? <EmptyState icon={AlertCircle} title="Could not load profiles" detail="Check the Upload-Post connection and refresh the profile status. This does not confirm that no profile exists." action={apiKey ? <button className="btn-quiet px-3 py-2 text-xs" onClick={onRefresh}>Try again</button> : null} />
            : <EmptyState icon={Share2} title={apiKey ? 'No profile found' : 'Upload-Post is not configured'} detail={apiKey ? 'The profile endpoint returned no profiles. Create one in Upload-Post, then refresh status.' : 'Add your Upload-Post API key in Settings. Direct YouTube and TikTok OAuth flows are not implemented yet.'} action={!apiKey ? <button className="btn-quiet px-3 py-2 text-xs" onClick={() => onNavigate('settings')}>Open settings</button> : null} />}
    </section>
    <p className="mt-4 text-xs leading-relaxed text-muted">Connected in the Upload-Post section means that profile reports the platform through Upload-Post. It does not by itself grant the YouTube Data API scope: direct uploads use the channel connected above, with its own Google authorization.</p>
    <div className="mt-6 flex flex-wrap gap-2"><button className="btn-quiet px-4 py-2 text-xs" onClick={() => window.open('https://app.upload-post.com/manage-users', '_blank', 'noopener')}>Manage Upload-Post profiles <ExternalLink size={13} /></button><button className="btn-quiet px-4 py-2 text-xs" onClick={onConnect}>Connect in Upload-Post <ExternalLink size={13} /></button></div>
  </div></div>;
}

export function PublishingHistoryPage({ apiKey, profile, canLoad, onNavigate }) {
  const [posts, setPosts] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let alive = true;
    if (!canLoad || !profile) { setPosts([]); return () => { alive = false; }; }
    const headers = apiKey ? { 'X-Upload-Post-Key': apiKey } : {};
    apiJson(`/api/social/analytics/posts?limit=100&user=${encodeURIComponent(profile)}`, { headers })
      .then((result) => {
        if (!alive) return;
        const rows = responseArray(result?.posts, result?.data, result?.items);
        if (!rows) { setPosts([]); setError('The analytics endpoint returned data in an unexpected format.'); }
        else setPosts(rows);
      })
      .catch((err) => { if (alive) { setError(errorText(err)); setPosts([]); } });
    return () => { alive = false; };
  }, [apiKey, profile, canLoad]);
  const published = (posts || []).filter((post) => post?.published_at || post?.post_url || post?.url);
  return <div className="h-full overflow-y-auto custom-scrollbar"><div className="mx-auto max-w-7xl p-4 sm:p-6 lg:p-8">
    <PageHeading eyebrow="PUBLISHING" title="Publishing history" detail="Published posts returned by Upload-Post analytics for the selected profile." action={<button className="btn-quiet px-4 py-2" onClick={() => onNavigate('publishing-queue')}><CalendarClock size={15} /> Open queue</button>} />
    <div className="mt-6">{!canLoad || !profile ? <EmptyState icon={History} title="Publishing profile not connected" detail="Connect an Upload-Post profile to load published-post history. No publishing activity is generated here." action={<button className="btn-quiet px-3 py-2 text-xs" onClick={() => onNavigate('connected-accounts')}>Connected accounts</button>} />
      : posts === null ? <div className="flex justify-center py-16"><Loader2 size={22} className="animate-spin text-brass" /></div>
        : error ? <EmptyState icon={AlertCircle} title="Could not load publishing history" detail={error} />
          : published.length ? <div className="overflow-hidden rounded-card border border-rule"><div className="hidden grid-cols-[minmax(0,2fr)_minmax(100px,1fr)_minmax(130px,1fr)_auto] gap-4 border-b border-rule bg-paper2 px-4 py-3 text-[11px] uppercase tracking-wide text-muted sm:grid"><span>Video</span><span>Platform</span><span>Published</span><span>Status</span></div><div className="divide-y divide-rule">{published.map((post, index) => { const href = post.post_url || post.url || post.link; return <article key={post.id || href || index} className="grid gap-3 bg-paper/40 px-4 py-4 sm:grid-cols-[minmax(0,2fr)_minmax(100px,1fr)_minmax(130px,1fr)_auto] sm:items-center"><div className="flex min-w-0 items-center gap-3"><span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-input bg-paper3 text-brass"><Film size={16} /></span><div className="min-w-0"><p className="truncate text-sm font-medium text-ink">{post.title || post.caption || 'Published video'}</p>{href && /^https?:\/\//.test(href) && <a href={href} target="_blank" rel="noreferrer" className="mt-1 inline-flex items-center gap-1 text-xs text-muted hover:text-brass">Open post <ExternalLink size={12} /></a>}</div></div><p className="text-xs text-ink2">{PLATFORM_LOOKUP[String(post.platform || '').toLowerCase()]?.label || post.platform || 'Platform unavailable'}</p><p className="text-xs text-ink2">{fmtDate(post.published_at || post.created_at)}</p><span className="badge-ok w-fit">{post.status || 'Published'}</span></article>; })}</div></div>
            : <EmptyState icon={History} title="No published videos found" detail="The Upload-Post analytics endpoint returned no published posts for this profile." />}</div>
  </div></div>;
}

