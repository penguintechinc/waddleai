import { useEffect, useId, useRef } from 'react';

const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select, textarea, [tabindex="0"]';

/**
 * Modal dialog. Focus stays inside it, including after a focused button is disabled while a request
 * runs (the browser then drops focus to the page). Escape closes it, except while ``busy``.
 * Focus returns to the opener when it closes.
 */
export default function Dialog({ title, onClose, busy = false, children }) {
  const panel = useRef(null);
  const titleId = useId();
  const closeRef = useRef(onClose);
  const busyRef = useRef(busy);
  closeRef.current = onClose;
  busyRef.current = busy;

  // One effect owns the focus trap. Its cleanup removes the listeners before it focuses the opener, so
  // the focus move cannot be pulled back into the dialog. StrictMode runs effects twice, so the opener
  // is captured again on the second run, when focus has already returned to it.
  useEffect(() => {
    const opener = document.activeElement;
    function onKeyDown(event) {
      if (!panel.current) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        if (!busyRef.current) closeRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const items = [...panel.current.querySelectorAll(FOCUSABLE)];
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (!panel.current.contains(document.activeElement)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      } else if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    function onFocusIn(event) {
      if (panel.current && !panel.current.contains(event.target)) {
        (panel.current.querySelector(FOCUSABLE) ?? panel.current).focus();
      }
    }
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('focusin', onFocusIn);
    const first = panel.current?.querySelector(FOCUSABLE);
    (first ?? panel.current)?.focus();
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('focusin', onFocusIn);
      if (opener && typeof opener.focus === 'function') opener.focus();
    };
  }, []);

  return (
    <div className="ai-backdrop">
      <div
        ref={panel}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="ai-dialog ai-wrap"
        tabIndex={-1}
      >
        <h2 id={titleId} className="ai-dialog-title">{title}</h2>
        {children}
      </div>
    </div>
  );
}
