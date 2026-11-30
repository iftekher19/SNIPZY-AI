import React from 'react';
import { ArrowLeft, FileText, Shield, Landmark, Flag, RotateCcw } from 'lucide-react';

// The canonical legal documents are the static pages emitted at build time by
// vite-plugin-seo from seo/legal.js (/terms, /privacy, /legal-notice + Spanish
// versions). This in-app view is a hub with the plain-language summary and
// links, so the SPA route (#legal) and the crawlable pages never drift: the
// full text lives in exactly one place.
const LAST_UPDATED = '2026-09-04';
const SUPPORT_EMAIL = 'iftekherakash6@gmail.com';

const DOCS = [
    {
        icon: FileText,
        title: 'Terms of Service',
        desc: 'What you can do with the service, your content rights, billing, EU withdrawal, and acceptable use.',
        href: '/terms',
        es: '/terminos',
    },
    {
        icon: Shield,
        title: 'Privacy Policy',
        desc: 'What we store, for how long, which providers touch it, and your GDPR rights. Nothing non-essential loads until you accept it.',
        href: '/privacy',
        es: '/privacidad',
    },
    {
        icon: Landmark,
        title: 'Legal Notice',
        desc: 'Who operates openshorts.app: TONVI TECH SL, Málaga, Spain (LSSI-CE art. 10).',
        href: '/legal-notice',
        es: '/aviso-legal',
    },
    {
        icon: RotateCcw,
        title: 'Refund Policy',
        desc: 'Charged in the last 14 days and have not used the service since? We refund it in full, no reason needed.',
        href: '/refunds',
        es: '/reembolsos',
    },
    {
        icon: Flag,
        title: 'Report Illegal Content',
        desc: 'How to report infringing or illegal content, what we do with a notice, and how to challenge a removal (DSA arts. 16-17).',
        href: '/report-content',
        es: '/reportar-contenido',
    },
];

export default function Legal() {
    const handleBack = () => {
        window.location.hash = '';
    };

    return (
        <div className="min-h-screen bg-paper text-ink2">
            <header className="sticky top-0 z-10 border-b border-rule bg-paper">
                <div className="max-w-[65ch] mx-auto px-6 py-3 flex items-center">
                    <button onClick={handleBack} className="btn-quiet">
                        <ArrowLeft size={16} /> Back
                    </button>
                </div>
            </header>

            <main className="max-w-[65ch] mx-auto px-6 py-12">
                <h1 className="mb-3 text-3xl lowercase font-display md:text-4xl text-ink">Terms & Privacy</h1>
                <p className="mb-10 readout">Last updated: {LAST_UPDATED}</p>

                <div className="mb-10 space-y-3 text-sm leading-relaxed text-ink2">
                    <p>The short version:</p>
                    <ul className="pl-6 space-y-2 list-disc">
                        <li><strong className="text-ink">Your videos and clips are yours.</strong> We never use your content to train AI models.</li>
                        <li><strong className="text-ink">You must have the rights</strong> to every video you upload or link, and you are the publisher of what you post.</li>
                        <li><strong className="text-ink">No advertising trackers.</strong> Audience measurement is first-party and stays off until you accept it; free-plan clips are deleted after 7 days.</li>
                        <li><strong className="text-ink">Cancel anytime</strong> from your account. Charged in the last 14 days and never used it? Full refund. EU consumers keep their 14-day withdrawal right on top of that.</li>
                        <li><strong className="text-ink">Delete everything anytime.</strong> Account &rarr; Delete account erases your projects, clips and keys on the spot. No email to us, no waiting.</li>
                    </ul>
                    <p>
                        The full documents (English, with Spanish versions that prevail for consumers in Spain):
                    </p>
                </div>

                <div className="mb-12 space-y-3">
                    {DOCS.map(({ icon: Icon, title, desc, href, es }) => (
                        <a
                            key={href}
                            href={href}
                            className="flex items-start gap-4 p-4 transition-colors border border-rule rounded-card hover:border-brass"
                        >
                            <Icon size={18} className="text-brass shrink-0 mt-0.5" />
                            <span>
                                <span className="block font-medium text-ink">{title}</span>
                                <span className="block mt-1 text-sm text-muted">{desc}</span>
                                <span className="block mt-1 text-xs underline text-muted underline-offset-2">
                                    también en español: {es}
                                </span>
                            </span>
                        </a>
                    ))}
                </div>

                <p className="text-sm text-muted">
                    openshorts.app is operated by TONVI TECH SL (CIF B-19780394), Calle Puerta del Mar 18,
                    29005 Málaga, Spain. Questions:{' '}
                    <a className="underline transition-colors underline-offset-2 hover:text-brass" href={`mailto:${SUPPORT_EMAIL}`}>
                        {SUPPORT_EMAIL}
                    </a>
                    . Self-hosted instances are operated by their administrators under the MIT License; these
                    documents govern the hosted service only.
                </p>
            </main>
        </div>
    );
}
