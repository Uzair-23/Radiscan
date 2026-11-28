'use client';

import { useEffect, useState } from 'react';

import { api, friendlyError, type DoctorReportState, type Scan } from '@/lib/api';
import { PatientSummaryView } from './PatientSummaryView';
import { ReviewStatusBadge } from './ReviewStatusBadge';

/**
 * Patient view of one study.
 *
 * Patients never see the raw AI output. Until a doctor approves the report,
 * this says the study is waiting for review. Once approved, it shows the final
 * report: the findings the doctor confirmed, the doctor's impression and
 * recommendations, a plain-language summary, and the PDF.
 */
export function PatientReportPanel({ scan }: { scan: Scan }) {
  const [state, setState] = useState<DoctorReportState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pdfError, setPdfError] = useState<string | null>(null);

  useEffect(() => {
    setState(null);
    setError(null);
    setPdfError(null);
    if (scan.status !== 'completed') return;
    api
      .doctorReport(scan.id)
      .then(setState)
      .catch((err) => setError(friendlyError(err, 'Could not load your report.')));
  }, [scan.id, scan.status]);

  const header = (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="min-w-0">
        <h2 className="truncate text-sm font-semibold">{scan.filename}</h2>
        <p className="text-xs text-slate-500">
          Uploaded {new Date(scan.created_at).toLocaleString()}
        </p>
      </div>
      <ReviewStatusBadge status={state?.review_status ?? scan.review_status} />
    </div>
  );

  if (scan.status === 'failed') {
    return (
      <div className="card space-y-3">
        {header}
        <p className="rounded-lg bg-red-50 p-3 text-sm text-red-900 dark:bg-red-950 dark:text-red-200">
          This image could not be analysed. Please upload it again, or ask your doctor.
        </p>
      </div>
    );
  }
  if (scan.status !== 'completed') {
    return (
      <div className="card space-y-3">
        {header}
        <p className="text-sm text-slate-500">Your X-ray is being analysed…</p>
      </div>
    );
  }
  if (error) {
    return (
      <div className="card space-y-3">
        {header}
        <p className="text-sm text-red-600">{error}</p>
      </div>
    );
  }
  if (!state) return <div className="card h-32 animate-pulse" />;

  if (state.status !== 'signed' || !state.latest) {
    return (
      <div className="card space-y-3">
        {header}
        <div className="rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          <strong>Waiting for a doctor&apos;s review.</strong> Your X-ray has been analysed. A
          doctor now checks the analysis and confirms the findings. Your final report will appear
          here as soon as they approve it.
        </div>
      </div>
    );
  }

  const r = state.latest;
  const confirmed = r.final_findings.filter(
    (f) => f.decision === 'confirmed' && f.label !== 'No Finding',
  );
  const ruledOut = r.final_findings.filter((f) => f.decision === 'rejected');

  async function pdf() {
    setPdfError(null);
    try {
      await api.downloadPdf(scan.id);
    } catch (err) {
      setPdfError(friendlyError(err, 'Could not download the report.'));
    }
  }

  return (
    <div className="card space-y-4">
      {header}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-green-50 px-3 py-2 dark:bg-green-950">
        <span className="text-sm font-semibold text-green-900 dark:text-green-200">
          Final report · approved by {r.author_name || `@${r.author_username}`}
        </span>
        <span className="text-xs text-green-800 dark:text-green-300">
          {r.signed_at && new Date(r.signed_at).toLocaleString()}
        </span>
      </div>

      <section>
        <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">
          Findings confirmed by your doctor
        </h3>
        {confirmed.length === 0 ? (
          <p className="text-sm">No significant abnormality was confirmed on this X-ray.</p>
        ) : (
          <ul className="flex flex-wrap gap-1.5">
            {confirmed.map((f) => (
              <li
                key={f.label}
                className="rounded-full bg-orange-100 px-2.5 py-0.5 text-sm text-orange-900 dark:bg-orange-950 dark:text-orange-200"
              >
                {f.label}
              </li>
            ))}
          </ul>
        )}
        {ruledOut.length > 0 && (
          <p className="mt-1 text-xs text-slate-500">
            Checked and ruled out: {ruledOut.map((f) => f.label).join(', ')}.
          </p>
        )}
      </section>

      <div className="space-y-2 whitespace-pre-line text-sm">
        <p>
          <strong>Impression.</strong> {r.impression}
        </p>
        {r.findings_text && (
          <p>
            <strong>Findings.</strong> {r.findings_text}
          </p>
        )}
        {r.recommendations && (
          <p>
            <strong>Recommendations.</strong> {r.recommendations}
          </p>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <button className="btn-primary" onClick={pdf}>
          Download final report (PDF)
        </button>
        {pdfError && <span className="text-xs text-red-600">{pdfError}</span>}
      </div>

      <details open>
        <summary className="cursor-pointer text-xs font-semibold text-slate-600 dark:text-slate-300">
          In plain language
        </summary>
        <div className="mt-3">
          <PatientSummaryView scanId={scan.id} urgent={r.follow_up === 'urgent'} />
        </div>
      </details>
    </div>
  );
}
