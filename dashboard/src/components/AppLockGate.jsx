import { useState } from 'react';
import { AlertCircle, ArrowRight, Eye, EyeOff, Loader2, Lock, ShieldCheck, User } from 'lucide-react';
import { lockIn } from '../lib/appLock';

// The first screen of a self-hosted install: one username, one password, no
// email round trip. Shown by main.jsx before any view when the backend reports
// appLockEnabled (APP_LOCK_PASSWORD in the env, see app_lock.py).
const POINTS = [
  ['01', 'Long video in, vertical clips out', 'Moments picked, reframed to 9:16, captions burned in. One paste starts the run.'],
  ['02', 'Your hardware, your queue', 'Nothing waits behind another account: the GPU on this machine is the only one in the line.'],
  ['03', 'No cloud account', 'API keys stay in this browser and the local backend. There is no signup, no plan, no meter.'],
];

export default function AppLockGate({ onUnlocked }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [reveal, setReveal] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const submit = async (e) => {
    e.preventDefault();
    if (busy || !username.trim() || !password) return;
    setBusy(true);
    setError('');
    try {
      await lockIn(username.trim(), password);
      onUnlocked?.();
    } catch (err) {
      setError(err.message || 'Could not sign in.');
      setPassword('');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="relative flex flex-col min-h-screen overflow-hidden bg-paper text-ink2">
      {/* Atmosphere: two soft light pools, no images to load, so the page paints
          with the first frame instead of after a download. */}
      <div aria-hidden className="absolute inset-0 pointer-events-none">
        <div
          className="absolute rounded-full opacity-[0.20] blur-[120px] -top-[38%] -left-[18%] h-[80vh] w-[70vw]"
          style={{ background: 'radial-gradient(circle at center, var(--color-accent) 0%, transparent 66%)' }}
        />
        <div
          className="absolute rounded-full opacity-[0.10] blur-[130px] -bottom-[45%] -right-[12%] h-[70vh] w-[55vw]"
          style={{ background: 'radial-gradient(circle at center, var(--color-accent-2) 0%, transparent 70%)' }}
        />
      </div>

      <div className="relative grid flex-1 lg:grid-cols-[1.05fr_minmax(0,0.95fr)]">
        {/* Brand column: wide screens only, so the form is the whole page on a phone. */}
        <section className="flex-col justify-between hidden p-10 border-r xl:p-16 border-rule lg:flex">
          <div className="flex items-center gap-3">
            <div className="flex items-center justify-center w-8 h-8 text-sm font-semibold border rounded-input bg-brass text-paper border-rule" aria-hidden="true">S</div>
            <span className="text-lg font-display text-ink">SNIPZY <span className="text-brass">AI</span></span>
          </div>

          <div className="max-w-md mt-16 mb-10 animate-fade">
            <p className="eyebrow mb-5">Private workspace</p>
            <h1 className="text-4xl font-display leading-[1.05] text-ink xl:text-5xl">
              your studio is <span className="text-brass">locked</span>.
            </h1>
            <p className="mt-5 text-sm leading-relaxed text-muted">
              Sign in to the pipeline: one password, then every clip, render and published
              video stays yours. No account to create, no email to wait for.
            </p>
          </div>

          <div className="mt-auto">
            <ul className="m-0 list-none divide-y divide-rule">
              {POINTS.map(([ord, title, body]) => (
                <li key={ord} className="flex gap-4 py-4">
                  <span className="readout pt-0.5 shrink-0">{ord}</span>
                  <div>
                    <p className="text-sm font-medium lowercase text-ink">{title}</p>
                    <p className="mt-1 text-xs leading-relaxed text-muted">{body}</p>
                  </div>
                </li>
              ))}
            </ul>
            <p className="mt-6 text-[11px] tracking-[0.08em] text-muted">
              SELF-HOSTED · LOCAL GPU PIPELINE · NO TELEMETRY
            </p>
          </div>
        </section>

        {/* Form column */}
        <section className="flex items-center justify-center p-5 sm:p-10">
          <div className="w-full max-w-[380px]">
            <div className="flex items-center gap-3 mb-8 lg:hidden">
              <div className="flex items-center justify-center w-8 h-8 text-sm font-semibold border rounded-input bg-brass text-paper border-rule" aria-hidden="true">S</div>
              <span className="text-lg font-display text-ink">SNIPZY <span className="text-brass">AI</span></span>
            </div>

            <div className="p-6 border sm:p-7 rounded-card border-rule2 bg-paper2/80 backdrop-blur-sm animate-fade">
              <div className="flex items-start justify-between gap-3">
                <div>
                  <p className="eyebrow mb-2">Sign in</p>
                  <h2 className="text-2xl font-display lowercase text-ink">welcome back</h2>
                </div>
                <span className="flex items-center justify-center border rounded-full w-9 h-9 border-rule text-brass shrink-0">
                  <ShieldCheck size={16} />
                </span>
              </div>
              <p className="mt-2 mb-6 text-xs leading-relaxed text-muted">
                This workspace asks for the password of the person who runs it.
              </p>

              <form onSubmit={submit} className="space-y-3" noValidate>
                <div className="relative">
                  <User size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-muted pointer-events-none" />
                  <input
                    type="text"
                    name="username"
                    value={username}
                    onChange={(e) => { setUsername(e.target.value); setError(''); }}
                    placeholder="username"
                    autoComplete="username"
                    autoCapitalize="none"
                    spellCheck={false}
                    autoFocus
                    className="input-field pl-9"
                  />
                </div>

                <div className="relative">
                  <Lock size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-muted pointer-events-none" />
                  <input
                    type={reveal ? 'text' : 'password'}
                    name="password"
                    value={password}
                    onChange={(e) => { setPassword(e.target.value); setError(''); }}
                    placeholder="password"
                    autoComplete="current-password"
                    className="input-field pl-9 pr-11"
                  />
                  <button
                    type="button"
                    onClick={() => setReveal((v) => !v)}
                    aria-label={reveal ? 'Hide password' : 'Show password'}
                    className="absolute right-1 top-1/2 -translate-y-1/2 p-2 rounded-input text-muted hover:text-ink transition-colors"
                  >
                    {reveal ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                </div>

                {error && (
                  <p className="flex items-start gap-2 m-0 text-xs text-danger" role="alert">
                    <AlertCircle size={14} className="mt-0.5 shrink-0" />
                    <span>{error}</span>
                  </p>
                )}

                <button
                  type="submit"
                  disabled={busy || !username.trim() || !password}
                  className="mt-2 btn-primary w-full"
                >
                  {busy ? <Loader2 size={17} className="animate-spin" /> : <span>unlock studio</span>}
                  {!busy && <ArrowRight size={16} />}
                </button>
              </form>

              <div className="flex items-center gap-2 pt-5 mt-6 text-[11px] border-t border-rule text-muted">
                <span className="w-1.5 h-1.5 rounded-full bg-ok shrink-0" aria-hidden="true" />
                Stays signed in on this device for 30 days.
              </div>
            </div>

            <p className="mt-6 text-[11px] leading-relaxed text-center text-muted">
              Set <code className="px-1 py-0.5 border rounded border-rule text-ink2">APP_LOCK_PASSWORD</code> in
              {' '}<code className="px-1 py-0.5 border rounded border-rule text-ink2">.env</code> to change this password.
            </p>
          </div>
        </section>
      </div>
    </div>
  );
}
