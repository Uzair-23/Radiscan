import { REVIEW_STATUS_LABEL, type ReviewStatus } from '@/lib/api';

export const REVIEW_STATUS_STYLES: Record<ReviewStatus, string> = {
  pending_review: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  in_review: 'bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300',
  approved: 'bg-green-100 text-green-800 dark:bg-green-950 dark:text-green-300',
};

/** Where a study stands in the doctor review: awaiting review, in review, approved. */
export function ReviewStatusBadge({ status }: { status: ReviewStatus | null | undefined }) {
  if (!status) return null;
  return (
    <span
      className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${REVIEW_STATUS_STYLES[status]}`}
    >
      {REVIEW_STATUS_LABEL[status]}
    </span>
  );
}
