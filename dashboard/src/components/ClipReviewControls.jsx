import React, { useState } from 'react';
import { Check, Clock3, Loader2, X } from 'lucide-react';
import { apiJson } from '../lib/api';

const STATUS_LABELS = {
    PENDING: 'Pending review',
    APPROVED: 'Approved',
    REJECTED: 'Rejected',
};

export default function ClipReviewControls({ clip, jobId, onUpdated }) {
    const approval = STATUS_LABELS[clip.approval_status] ? clip.approval_status : 'PENDING';
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');

    const send = async (path, options) => {
        setBusy(true);
        setError('');
        try {
            const result = await apiJson(path, options);
            onUpdated?.(result.clip);
        } catch (e) {
            setError(e.detail || 'Could not save clip review. Try again.');
        } finally {
            setBusy(false);
        }
    };

    const setApproval = (status) => {
        // clip_index in the approval API is really the render_index; fall back to the
        // review response's clip_index and then the array position, same as clipPosting.js.
        const rawIndex = clip?.render_index ?? clip?.clip_index ?? 0;
        return send(
            `/api/clips/${encodeURIComponent(jobId)}/${rawIndex}/approval`,
            { method: 'PUT', body: { status } });
    };

    const badgeClass = approval === 'APPROVED'
        ? 'text-ok border-ok/30 bg-ok/10'
        : approval === 'REJECTED'
            ? 'text-danger border-danger/30 bg-danger/10'
            : 'text-brass border-brass/30 bg-brass/10';

    return (
        <section className="card p-4 sm:p-5 space-y-4" aria-label="Clip review">
            <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                    <span className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs ${badgeClass}`}>
                        {approval === 'APPROVED' ? <Check size={13} />
                            : approval === 'REJECTED' ? <X size={13} /> : <Clock3 size={13} />}
                        {STATUS_LABELS[approval]}
                    </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <button type="button" onClick={() => setApproval('APPROVED')}
                        disabled={busy || approval === 'APPROVED'} className="btn-quiet px-3 py-2 text-xs disabled:opacity-45">
                        <Check size={14} /> approve
                    </button>
                    <button type="button" onClick={() => setApproval('REJECTED')}
                        disabled={busy || approval === 'REJECTED'} className="btn-quiet px-3 py-2 text-xs disabled:opacity-45">
                        <X size={14} /> reject
                    </button>
                </div>
            </div>

            {clip.transcript_excerpt && (
                <p className="border-l-2 border-rule2 pl-3 text-xs leading-relaxed text-muted">
                    {clip.transcript_excerpt}
                </p>
            )}

            {error && <p role="alert" className="text-xs text-danger">{error}</p>}
        </section>
    );
}
