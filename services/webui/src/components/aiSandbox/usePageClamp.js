import { useEffect } from 'react';

/** When the last page disappears (its rows were removed), move to the new last page instead of showing an empty page. */
export default function usePageClamp(page, pages, ready, setPage) {
  useEffect(() => {
    if (ready && page > pages) setPage(Math.max(1, pages));
  }, [ready, page, pages, setPage]);
}
