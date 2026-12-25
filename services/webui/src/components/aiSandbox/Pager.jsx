/** Previous/next paging for API lists. The parent resets to page 1 whenever a filter changes. */
export default function Pager({ page, pages, onChange, disabled = false }) {
  return (
    <nav className="ai-pager" aria-label="Pagination">
      <button type="button" className="btn-sm btn-secondary" disabled={disabled || page <= 1} onClick={() => onChange(page - 1)}>
        Previous page
      </button>
      <span>Page {page} of {pages}</span>
      <button type="button" className="btn-sm btn-secondary" disabled={disabled || page >= pages} onClick={() => onChange(page + 1)}>
        Next page
      </button>
    </nav>
  );
}
