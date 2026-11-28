'use client';

import { useEffect, useState } from 'react';

import { api, type PatientListItem } from '@/lib/api';

/** Doctor view: every registered patient, those with studies awaiting review first. */
export function PatientsPanel({
  onOpen,
  selectedId,
  refreshKey = 0,
}: {
  onOpen: (patientId: number) => void;
  selectedId: number | null;
  refreshKey?: number;
}) {
  const [patients, setPatients] = useState<PatientListItem[] | null>(null);
  const [query, setQuery] = useState('');

  useEffect(() => {
    // Small debounce: the directory is searched as the doctor types.
    const t = setTimeout(() => {
      api
        .patients(query.trim() || undefined)
        .then(setPatients)
        .catch(() => setPatients([]));
    }, 250);
    return () => clearTimeout(t);
  }, [query, refreshKey]);

  return (
    <div className="card">
      <h2 className="text-sm font-semibold">All patients</h2>
      <input
        className="input mt-2"
        placeholder="Search by name or username"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        aria-label="Search patients"
        autoComplete="off"
      />
      {patients === null ? (
        <p className="mt-2 text-sm text-slate-500">Loading…</p>
      ) : patients.length === 0 ? (
        <p className="mt-2 text-sm text-slate-500">
          {query ? 'No patient matches that search.' : 'No patients have registered yet.'}
        </p>
      ) : (
        <ul className="mt-2 max-h-80 divide-y divide-slate-100 overflow-y-auto text-sm dark:divide-slate-800">
          {patients.map((p) => (
            <li key={p.id}>
              <button
                className={`flex w-full items-center gap-2 py-2 text-left ${
                  selectedId === p.id ? 'font-semibold' : ''
                }`}
                onClick={() => onOpen(p.id)}
              >
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{p.full_name || p.username}</span>
                  <span className="text-xs font-normal text-slate-400">
                    @{p.username} · {p.scans} {p.scans === 1 ? 'study' : 'studies'}
                    {p.last_scan_at && ` · last ${new Date(p.last_scan_at).toLocaleDateString()}`}
                  </span>
                </span>
                {p.pending_review > 0 && (
                  <span className="shrink-0 rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-300">
                    {p.pending_review} to review
                  </span>
                )}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
