import { StrictMode, useState, useEffect, lazy, Suspense } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import Landing from './Landing.jsx'
import { AuthProvider, useAuth } from './contexts/AuthContext'
import { capture as captureAttribution } from './lib/attribution'
import PricingPage from './components/PricingPage'
import AccountPage from './components/AccountPage'
import LoginModal from './components/LoginModal'
import { readPendingPlan } from './lib/pendingPlan'
import { readLockToken, verifyLockToken } from './lib/appLock'
import { track } from './lib/analytics'
import { applyConsent } from './lib/consent'
import CookieBanner from './components/CookieBanner'

const App = lazy(() => import('./App.jsx'))
const Legal = lazy(() => import('./Legal.jsx'))
const OAuthConsent = lazy(() => import('./components/OAuthConsent'))
const AppLockGate = lazy(() => import('./components/AppLockGate'))

// The screen the app sits on before it has anything to show: the /api/config
// round trip and the lazy chunk for the first view. A request that stalls
// (rather than failing) never rejects, and a browser an extension has pointed
// at a dead proxy never fires `error` either, so both used to wait behind a
// bare wordmark forever with nothing saying why. After a while, say so and
// offer the one action that helps.
const SLOW_BOOT_MS = 12000;

function BootScreen({ label = 'loading…' }) {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), SLOW_BOOT_MS);
    return () => clearTimeout(timer);
  }, []);
  return (
    <div className="min-h-screen bg-paper flex flex-col items-center justify-center gap-4 px-6 text-center">
      <span className="font-display text-lg text-ink opacity-70">SNIPZY <span className="text-brass">AI</span></span>
      <span className="text-sm lowercase text-muted">{label}</span>
      {slow && (
        <div className="max-w-sm space-y-3">
          <p className="m-0 text-xs leading-relaxed text-muted">
            This is taking much longer than usual. The app could not load its files
            or reach its server, so there is nothing to show yet.
          </p>
          <button type="button" onClick={() => window.location.reload()} className="btn-ghost px-4 py-2 text-sm">
            reload
          </button>
        </div>
      )}
    </div>
  );
}

function PageShell({ title, children }) {
  return (
    <div className="min-h-screen bg-paper text-ink2">
      <header className="h-14 sm:h-16 border-b border-rule bg-paper flex items-center justify-between gap-3 px-4 sm:px-6 sticky top-0 z-20">
        <a href="#app" className="font-display text-lg text-ink truncate">SNIPZY <span className="text-brass">AI</span></a>
        <a href="#app" className="text-sm lowercase text-muted hover:text-ink transition-colors shrink-0">← <span className="hidden sm:inline">Back to app</span><span className="sm:hidden">back</span></a>
      </header>
      <main className="p-4 sm:p-6 md:p-8 pb-[max(2rem,env(safe-area-inset-bottom))]">
        {title && <h1 className="font-display lowercase text-2xl sm:text-3xl text-ink text-center mb-6 sm:mb-10">{title}</h1>}
        {children}
      </main>
    </div>
  );
}

function PricingView() {
  const { isSignedIn, loading } = useAuth();
  // A plan picked on the landing while signed out lands here: ask for the
  // sign-in straight away instead of a second click on the same plan.
  const [showLogin, setShowLogin] = useState(false);
  // Back from Stripe without paying (cancel_url of a checkout opened here):
  // straight to the plans, not the top of the page, and the query dropped so
  // a reload does not count it twice.
  useEffect(() => {
    if (!window.location.hash.includes('checkout=cancel')) { window.scrollTo(0, 0); return; }
    track('CheckoutCanceled', { props: { back_to: 'pricing' } });
    try { window.history.replaceState(null, '', '#/pricing'); } catch (_) { /* ignore */ }
    requestAnimationFrame(() => document.getElementById('pricing-plans')?.scrollIntoView());
  }, []);
  useEffect(() => {
    if (!loading && !isSignedIn && readPendingPlan()) setShowLogin(true);
  }, [loading, isSignedIn]);
  return (
    <PageShell>
      <PricingPage onRequireLogin={() => setShowLogin(true)} />
      {showLogin && <LoginModal onClose={() => setShowLogin(false)} />}
    </PageShell>
  );
}

function AccountView() {
  const { isSignedIn, loading } = useAuth();
  useEffect(() => {
    if (!loading && !isSignedIn) window.location.hash = '#/pricing';
  }, [loading, isSignedIn]);
  return <PageShell><AccountPage /></PageShell>;
}

// Direct sign-in page (#/login), the URL handed to app-directory reviewers:
// the sign-in form opens straight away and a signed-in visitor goes to the app.
function LoginView() {
  const { isSignedIn, loading } = useAuth();
  const toApp = () => { window.location.hash = '#app'; };
  useEffect(() => {
    if (!loading && isSignedIn) toApp();
  }, [loading, isSignedIn]);
  return (
    <PageShell>
      {!loading && !isSignedIn && <LoginModal onClose={toApp} />}
    </PageShell>
  );
}

// Landing spot after an account is erased. Its own view because the session is
// gone: sending the user to #/account would bounce them to pricing with no
// explanation.
function DeletedView() {
  return (
    <div className="min-h-screen bg-paper text-ink2 flex items-center justify-center p-6">
      <div className="max-w-md text-center space-y-4">
        <h1 className="font-display lowercase text-2xl sm:text-3xl text-ink">Your account is deleted</h1>
        <p className="text-sm">
          Your projects, clips and transcripts are gone, any subscription is
          cancelled, and your API keys no longer work. We've emailed you a
          confirmation with the details.
        </p>
        <p className="text-sm text-muted">
          You're welcome back any time — signing up again with the same address
          starts a brand-new, empty account.
        </p>
        <a href="#landing" className="btn-ghost px-4 py-2 inline-flex">Back to openshorts.app</a>
      </div>
    </div>
  );
}

function Root() {
  const { appLockEnabled, loading: authLoading } = useAuth();
  const resolveView = () => {
    const hash = window.location.hash || '';
    if (hash.startsWith('#/auth/')) return 'auth';       // AuthContext consumes then redirects
    if (hash.startsWith('#/oauth/authorize')) return 'oauth';
    if (hash.startsWith('#/account')) return 'account';
    if (hash.startsWith('#/deleted')) return 'deleted';
    if (hash.startsWith('#/pricing')) return 'pricing';
    if (hash.startsWith('#/login')) return 'login';
    if (hash === '#legal') return 'legal';
    // This self-hosted build IS the product: a bare / (no hash at all) opens
    // the app directly, with no marketing landing in front of it. The landing
    // is still reachable on purpose at #landing.
    if (!hash || hash === '#') return 'app';
    // The app lives at #app (and #app?tab=… deep links). Everything else,
    // including the section anchors (#features, #pricing…) and #landing, is
    // the landing page.
    if (hash === '#app' || hash.startsWith('#app?') || hash === '#/app') return 'app';
    return 'landing';
  };

  const [view, setView] = useState(resolveView);

  useEffect(() => {
    if (view === 'app') document.title = 'SNIPZY AI';
  }, [view]);

  // Keep the address bar honest: / renders the app now, so put #app there
  // instead of leaving a bare path that looks like the marketing site.
  useEffect(() => {
    if (window.location.hash) return;
    window.history.replaceState(
      null, '', `${window.location.pathname}${window.location.search}#app`);
  }, []);

  useEffect(() => {
    const handleHashChange = () => setView(resolveView());
    window.addEventListener('hashchange', handleHashChange);
    return () => window.removeEventListener('hashchange', handleHashChange);
  }, []);

  // Self-hosted start gate (app_lock.py): until the backend says this browser
  // holds a valid session token, nothing but the sign-in page is rendered —
  // not the landing, not a deep-linked tab. A locked install therefore opens
  // on the password screen, which is the whole point of setting one.
  const [lockChecked, setLockChecked] = useState(false);
  const [unlocked, setUnlocked] = useState(false);
  useEffect(() => {
    if (authLoading) return undefined;   // /api/config not answered yet
    if (!appLockEnabled) { setUnlocked(true); setLockChecked(true); return undefined; }
    const token = readLockToken();
    if (!token) { setUnlocked(false); setLockChecked(true); return undefined; }
    let live = true;
    verifyLockToken(token).then((ok) => {
      if (!live) return;
      setUnlocked(ok);
      setLockChecked(true);
    });
    return () => { live = false; };
  }, [appLockEnabled, authLoading]);

  const handleLaunchApp = () => {
    window.location.hash = '#app';
    setView('app');
  };

  if (!lockChecked) {
    // Same paper and wordmark as the gate, so the half-second before /api/config
    // answers is not a white flash followed by a dark page.
    return <BootScreen label="loading your workspace…" />;
  }
  if (!unlocked) {
    return <AppLockGate onUnlocked={() => setUnlocked(true)} />;
  }

  if (view === 'legal') return <Legal />;
  if (view === 'pricing') return <PricingView />;
  if (view === 'login') return <LoginView />;
  if (view === 'account') return <AccountView />;
  if (view === 'oauth') return <OAuthConsent />;
  if (view === 'deleted') return <DeletedView />;
  if (view === 'auth') {
    return <div className="min-h-screen flex items-center justify-center bg-background text-zinc-400">Signing you in…</div>;
  }
  if (view === 'app') return <App />;
  return <Landing onLaunchApp={handleLaunchApp} />;
}

// Before React mounts: AuthContext rewrites the URL on auth redirects, which
// would destroy the referrer and any UTM params we still need to read.
captureAttribution();

// Start whatever the visitor previously agreed to. Nothing at all on a first
// visit: index.html only publishes the analytics initialiser, it never runs it.
applyConsent();

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <AuthProvider>
      <Suspense fallback={<BootScreen />}>
        <Root />
      </Suspense>
      <CookieBanner />
    </AuthProvider>
  </StrictMode>,
)
