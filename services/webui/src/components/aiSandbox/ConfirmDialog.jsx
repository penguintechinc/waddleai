import Dialog from './Dialog';

/** Yes/no confirmation. Escape and Cancel close it without running the action, unless a request is running. */
export default function ConfirmDialog({
  title,
  children,
  confirmLabel,
  cancelLabel = 'Cancel',
  onConfirm,
  onCancel,
  busy = false,
  error = '',
}) {
  return (
    <Dialog title={title} onClose={onCancel} busy={busy}>
      <div className="ai-dialog-body">{children}</div>
      {error ? <p role="alert" className="alert-error">{error}</p> : null}
      <div className="form-actions">
        <button type="button" className="btn-secondary" onClick={onCancel} disabled={busy}>
          {cancelLabel}
        </button>
        <button type="button" className="btn-primary" onClick={onConfirm} disabled={busy}>
          {confirmLabel}
        </button>
      </div>
    </Dialog>
  );
}
