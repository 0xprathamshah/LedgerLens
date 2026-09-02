"use client";

import { useEffect, useState } from "react";

/**
 * Trailing-edge debounce, used to keep a search box from firing a query per
 * keystroke. Every one of those is a `%pattern%` scan on the backend.
 */
export function useDebounced<T>(value: T, delayMs = 300): T {
  const [debounced, setDebounced] = useState(value);

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);

  return debounced;
}
