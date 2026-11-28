'use client';

import { useEffect, useRef, useState } from 'react';

import {
  api,
  friendlyError,
  type DoctorReportInput,
  type DoctorReportState,
  type FinalDraft,
  type FinalFinding,
  type FollowUp,
} from '@/lib/api';
import { PatientSummaryView } from './PatientSummaryView';
import { ReviewStatusBadge } from './ReviewStatusBadge';

const FOLLOW_UPS: { value: FollowUp; label: string }[] = [
  { value: 'none', label: 'No follow-up needed' },
  { value: 'routine', label: 'Routine follow-up' },
  { value: 'soon', label: 'See again soon' },
  { value: 'urgent', label: 'Urgent: contact today' },
];

const EMPTY: DoctorReportInput = {
  impression: '',
  findings_text: '',
  recommendations: '',
  patient_findings: [],
  follow_up: 'none',
  follow_up_weeks: null,
  patient_note: null,
  sign: false,
};

function FindingChips({ confirmed, rejected }: { confirmed: FinalFinding[]; rejected: FinalFinding[] }) {
  if (confirmed.length === 0 && rejected.length === 0) {
    return <p className="text-xs text-slate-500">No findings decided yet.</p>;
  }
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap gap-1.5">
        <span className="text-xs font-medium text-slate-500">Confirmed:</span>
        {confirmed.length === 0 ? (
          <span className="text-xs text-slate-500">none (normal study)</span>
        ) : (
          confirmed.map((f) => (
            <span
              key={f.label}
              className="rounded-full bg-orange-100 px-2 py-0.5 text-xs text-orange-900 dark:bg-orange-950 dark:text-orange-200"
            >
              {f.label}
              {f.added_by_doctor && <span className="ml-1 text-[10px] opacity-75">(added)</span>}
            </span>
          ))
        )}
      </div>
      {rejected.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          <span className="text-xs font-medium text-slate-500">Ruled out:</span>
          {rejected.map((f) => (
            <span
              key={f.label}
              className="rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-600 line-through dark:bg-slate-800 dark:text-slate-300"
            >
              {f.label}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * Doctor view, step 2: generate the final report from the findings confirmed
 * in step 1, edit it if needed, then approve and sign it.
 *
 * Approval is refused (here and on the server) until every finding the AI
 * flagged has a Present/Absent verdict. Signing releases the final report to
 * the patient; editing afterwards creates an amendment that withdraws it from
 * the patient until it is signed again. Every save is a new version.
 */
export function DoctorReportPanel({
  scanId,
  labels,
  hasPatient,
  refreshKey = 0,
  onSaved,
  onStatus,
}: {
  scanId: number;
  labels: string[];
  hasPatient: boolean;
  /** Bumped when step 1 saves verdicts, so the generated report follows them. */
  refreshKey?: number;
  onSaved?: () => void;
  onStatus?: (status: DoctorReportState['status']) => void;
}) {
  const [state, setState] = useState<DoctorReportState | null>(null);
  const [draft, setDraft] = useState<FinalDraft | null>(null);
  const [form, setForm] = useState<DoctorReportInput>(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [summaryKey, setSummaryKey] = useState(0);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [savedNote, setSavedNote] = useState<string | null>(null);
  // Once the doctor types, regenerating is their call, never automatic.
  const touched = useRef(false);
  // Before the first saved version, the form follows step 1 automatically.
  const hasVersion = useRef(false);

  function fromDraft(d: FinalDraft, keep: DoctorReportInput): DoctorReportInput {
    return {
      ...keep,
      impression: d.impression,
      findings_text: d.findings_text,
      recommendations: d.recommendations,
      patient_findings: d.patient_findings,
    };
  }

  function fill(s: DoctorReportState, d: FinalDraft | null) {
    const src = s.latest;
    hasVersion.current = !!src;
    if (src) {
      setForm({
        impression: src.impression,
        findings_text: src.findings_text,
        recommendations: src.recommendations,
        patient_findings: src.patient_findings,
        follow_up: src.follow_up,
        follow_up_weeks: src.follow_up_weeks,
        patient_note: src.patient_note,
        sign: false,
      });
    } else if (d) {
      setForm(fromDraft(d, EMPTY));
    }
  }

  // Report state: on open and after saving.
  useEffect(() => {
    setState(null);
    setDraft(null);
    setError(null);
    setLoadError(null);
    setSavedNote(null);
    touched.current = false;
    Promise.all([api.doctorReport(scanId), api.finalDraft(scanId)])
      .then(([s, d]) => {
        setState(s);
        setDraft(d);
        fill(s, d);
        onStatus?.(s.status);
      })
      .catch((err) => setLoadError(friendlyError(err, 'Could not load the report.')));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scanId, attempt]);

  // Generated report: follows the verdicts saved in step 1.
  useEffect(() => {
    if (refreshKey === 0) return;
    api
      .finalDraft(scanId)
      .then((d) => {
        setDraft(d);
        if (!hasVersion.current && !touched.current) setForm((f) => fromDraft(d, f));
      })
      .catch(() => undefined);
  }, [scanId, refreshKey]);

  async function save(sign: boolean) {
    if (!form.impression.trim()) {
      setError('Write an impression first.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const s = await api.saveDoctorReport(scanId, { ...form, sign });
      setState(s);
      fill(s, draft);
      touched.current = false;
      setSummaryKey((k) => k + 1);
      setSavedNote(
        sign
          ? hasPatient
            ? `✓ Approved and signed. The patient can now see their final report${
                form.follow_up_weeks
                  ? `, and a follow-up reminder was added for ${form.follow_up_weeks} week${form.follow_up_weeks === 1 ? '' : 's'}`
                  : ''
              }.`
            : '✓ Approved and signed.'
          : s.review_status === 'in_review' && state?.status === 'signed'
            ? '✓ Amendment saved. The patient no longer sees the report until you sign it again.'
            : '✓ Draft saved. Approve it when you are ready.',
      );
      onStatus?.(s.status);
      onSaved?.();
    } catch (err) {
      setError(friendlyError(err, 'Could not save the report.'));
    } finally {
      setBusy(false);
    }
  }

  function regenerate() {
    if (!draft) return;
    touched.current = false;
    setForm((f) => fromDraft(draft, f));
  }

  function edit(patch: Partial<DoctorReportInput>) {
    touched.current = true;
    setForm((f) => ({ ...f, ...patch }));
  }

  const toggleFinding = (label: string) =>
    edit({
      patient_findings: form.patient_findings.includes(label)
        ? form.patient_findings.filter((l) => l !== label)
        : [...form.patient_findings, label],
    });

  if (loadError) {
    return (
      <div className="card">
        <h2 className="text-sm font-semibold">Step 2 · Final report</h2>
        <p className="mt-2 rounded-lg bg-red-50 p-3 text-xs text-red-800 dark:bg-red-950 dark:text-red-300">
          {loadError}
        </p>
        <button className="btn-ghost mt-3" onClick={() => setAttempt((n) => n + 1)}>
          Try again
        </button>
      </div>
    );
  }
  if (!state || !draft) return <div className="card text-sm text-slate-500">Loading report…</div>;

  const latest = state.latest;
  const ready = draft.review.complete;
  const signedFindings = latest?.signed_at ? latest.final_findings : [];

  return (
    <div className="card space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          Step 2 · Final report <ReviewStatusBadge status={state.review_status} />
        </h2>
        {latest && (
          <span className="text-xs text-slate-500">
            v{latest.version} by @{latest.author_username} ·{' '}
            {latest.signed_at
              ? `approved ${new Date(latest.signed_at).toLocaleString()}`
              : `saved ${new Date(latest.created_at).toLocaleString()}`}{' '}
            · changed {Math.round(latest.edit_ratio * 100)}% of AI draft
          </span>
        )}
      </div>

      {!ready && (
        <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          <strong>Finish step 1 to approve.</strong> Mark each finding the AI flagged as present or
          absent. Still to decide: {draft.review.outstanding.join(', ')}.
        </div>
      )}

      {signedFindings.length > 0 && (
        <div className="rounded-lg border border-green-200 bg-green-50 p-3 dark:border-green-900 dark:bg-green-950">
          <p className="mb-1.5 text-xs font-semibold text-green-800 dark:text-green-300">
            In the approved report
          </p>
          <FindingChips
            confirmed={signedFindings.filter((f) => f.decision === 'confirmed')}
            rejected={signedFindings.filter((f) => f.decision === 'rejected')}
          />
        </div>
      )}

      <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-700">
        <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs font-semibold text-slate-600 dark:text-slate-300">
            Your decisions from step 1
          </p>
          <button type="button" className="text-xs underline" onClick={regenerate}>
            Generate report from confirmed findings
          </button>
        </div>
        <FindingChips confirmed={draft.confirmed} rejected={draft.rejected} />
      </div>

      <p className="text-xs text-slate-500">
        The text below is written from the findings you confirmed. Edit anything you want, then
        approve. Approving records your name and the time and releases the report to the patient;
        editing afterwards creates an amendment you approve again.
      </p>

      {(
        [
          ['impression', 'Impression', 3],
          ['findings_text', 'Findings', 4],
          ['recommendations', 'Recommendations', 3],
        ] as const
      ).map(([key, label, rows]) => (
        <div key={key}>
          <label className="label" htmlFor={`dr-${key}`}>
            {label}
          </label>
          <textarea
            id={`dr-${key}`}
            className="input font-normal"
            rows={rows}
            value={form[key]}
            onChange={(e) => edit({ [key]: e.target.value } as Partial<DoctorReportInput>)}
          />
        </div>
      ))}

      {hasPatient && (
        <fieldset className="rounded-lg border border-slate-200 p-3 dark:border-slate-700">
          <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-slate-500">
            For the patient
          </legend>
          <p className="mb-2 text-xs text-slate-500">
            The patient&apos;s plain-language summary (English, Hindi, Marathi) explains the findings
            ticked here. They start as the findings you confirmed.
          </p>
          <div className="mb-3 flex flex-wrap gap-1.5">
            {labels
              .filter((l) => l !== 'No Finding')
              .map((l) => (
                <label
                  key={l}
                  className={`cursor-pointer rounded-full border px-2 py-0.5 text-xs ${
                    form.patient_findings.includes(l)
                      ? 'border-slate-900 bg-slate-900 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-900'
                      : 'border-slate-300 dark:border-slate-700'
                  }`}
                >
                  <input
                    type="checkbox"
                    className="sr-only"
                    checked={form.patient_findings.includes(l)}
                    onChange={() => toggleFinding(l)}
                  />
                  {l}
                </label>
              ))}
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div>
              <label className="label" htmlFor="dr-follow">
                Follow-up
              </label>
              <select
                id="dr-follow"
                className="input"
                value={form.follow_up}
                onChange={(e) => edit({ follow_up: e.target.value as FollowUp })}
              >
                {FOLLOW_UPS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="label" htmlFor="dr-weeks">
                Repeat in (weeks)
              </label>
              <input
                id="dr-weeks"
                type="number"
                min={1}
                max={104}
                className="input"
                placeholder="e.g. 6"
                value={form.follow_up_weeks ?? ''}
                onChange={(e) =>
                  edit({ follow_up_weeks: e.target.value ? Number(e.target.value) : null })
                }
              />
            </div>
          </div>
          <label className="label mt-2" htmlFor="dr-note">
            Note to the patient (shown as you write it)
          </label>
          <textarea
            id="dr-note"
            className="input"
            rows={2}
            value={form.patient_note ?? ''}
            onChange={(e) => edit({ patient_note: e.target.value || null })}
          />
          {form.follow_up_weeks && (
            <p className="mt-1 text-xs text-slate-500">
              Approving adds a reminder to the patient&apos;s account for {form.follow_up_weeks}{' '}
              week{form.follow_up_weeks === 1 ? '' : 's'} from today.
            </p>
          )}
        </fieldset>
      )}

      {error && (
        <p role="alert" className="rounded-lg bg-red-50 p-2 text-xs text-red-800 dark:bg-red-950 dark:text-red-300">
          {error}
        </p>
      )}
      {savedNote && !error && (
        <p role="status" className="text-xs text-green-700 dark:text-green-400">
          {savedNote}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <button className="btn-ghost" disabled={busy} onClick={() => save(false)}>
          Save draft
        </button>
        <button
          className="btn-primary"
          disabled={busy || !ready}
          title={ready ? undefined : 'Decide every flagged finding in step 1 first'}
          onClick={() => save(true)}
        >
          {busy
            ? 'Saving…'
            : state.status === 'signed'
              ? 'Approve amendment'
              : 'Approve & sign final report'}
        </button>
        <button className="btn-ghost" type="button" onClick={() => api.downloadPdf(scanId)}>
          Download PDF
        </button>
      </div>

      {state.status === 'signed' && hasPatient && (
        <details className="rounded-lg border border-slate-200 p-3 dark:border-slate-700">
          <summary className="cursor-pointer text-xs font-semibold text-slate-600 dark:text-slate-300">
            Preview what the patient sees
          </summary>
          <div className="mt-3">
            <PatientSummaryView
              scanId={scanId}
              refreshKey={summaryKey}
              urgent={latest?.follow_up === 'urgent'}
            />
          </div>
        </details>
      )}

      {state.history.length > 1 && (
        <div>
          <button className="text-xs text-slate-500 underline" onClick={() => setShowHistory((v) => !v)}>
            {showHistory ? 'Hide' : 'Show'} version history ({state.history.length})
          </button>
          {showHistory && (
            <ol className="mt-2 space-y-1 text-xs text-slate-500">
              {state.history.map((v) => (
                <li key={v.version}>
                  v{v.version} · @{v.author_username} · {new Date(v.created_at).toLocaleString()} ·{' '}
                  {v.signed_at ? 'approved' : 'draft'} · changed {Math.round(v.edit_ratio * 100)}%
                </li>
              ))}
            </ol>
          )}
        </div>
      )}
    </div>
  );
}
