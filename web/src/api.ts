import { useCallback, useEffect, useRef, useState } from "react";

export class Refused extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** Called when the server no longer knows us, so that the page can go back to signing in. */
export const session = { ended: () => {} };

export async function ask<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  let answer: Response;
  try {
    answer = await fetch(`/api${path}`, {
      method,
      headers: { "X-Billops": "page", ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Refused(0, "The server does not answer. Check that it is running, then try again.");
  }
  const content = await answer.json().catch(() => ({}));
  if (!answer.ok) {
    if (answer.status === 401 && path !== "/session") session.ended();
    const detail = typeof content.detail === "string" ? content.detail : "The server did not accept this.";
    throw new Refused(answer.status, detail);
  }
  return content as T;
}

/** Asks again and again. Keeps the last good answer while the server is away. */
export function useLive<T>(path: string | null, every = 1500): { data: T | null; error: string; again: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const last = useRef("");
  const load = useCallback(async () => {
    if (!path) return;
    try {
      const fresh = await ask<T>(path);
      const text = JSON.stringify(fresh);
      if (text !== last.current) {
        last.current = text;
        setData(fresh);
      }
      setError("");
    } catch (problem) {
      setError((problem as Error).message);
    }
  }, [path]);
  useEffect(() => {
    last.current = "";
    setData(null);
    void load();
    const timer = setInterval(() => void load(), every);
    return () => clearInterval(timer);
  }, [load, every]);
  return { data, error, again: () => void load() };
}
