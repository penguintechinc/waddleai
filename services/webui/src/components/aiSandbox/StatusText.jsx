import { MACHINE_STATUS_LABELS } from './format';

/** Machine status as text and colour together, so it does not rely on colour alone. */
export default function StatusText({ status }) {
  const label = MACHINE_STATUS_LABELS[status] ?? 'Unknown';
  return <span className={`ai-status ai-status-${status ?? 'unknown'}`}>{label}</span>;
}
