/**
 * Application API Configuration
 * 
 * Dynamically resolves the backend base URL across client and server runtimes:
 * - When NEXT_PUBLIC_API_URL is configured (e.g., in Vercel environment settings), uses it directly.
 * - In local browser dev (localhost / 127.0.0.1), defaults to http://localhost:8000.
 * - In deployed browser environments (e.g. *.vercel.app), defaults to relative path "" so requests
 *   route through Next.js server-side rewrites. This avoids browser mixed-content (HTTPS -> HTTP)
 *   blocking and eliminates localhost connection refused errors.
 */

export function getApiBaseUrl(): string {
  if (process.env.NEXT_PUBLIC_API_URL) {
    const configured = process.env.NEXT_PUBLIC_API_URL.replace(/\/+$/, "");
    return sameOriginIfSecure(configured);
  }

  // Browser environment
  if (typeof window !== "undefined") {
    const host = window.location.hostname;
    if (host === "localhost" || host === "127.0.0.1") {
      return "http://localhost:8000";
    }
    // Deployed domain: relative URL routes through Next.js rewrites proxy
    return "";
  }

  // Server-side / SSR environment
  return (
    process.env.BACKEND_URL ||
    (process.env.NODE_ENV === "production"
      ? "http://44.201.3.194:8000"
      : "http://localhost:8000")
  );
}

/**
 * A page served over HTTPS cannot call an http:// API or open a ws:// socket
 * (mixed content), and camera / microphone / screen sharing only work on
 * HTTPS. So when the page is HTTPS but the configured API is plain HTTP, use
 * the page's own origin with the configured path (e.g. "/finai"): the same
 * nginx serves both. On HTTP pages, and on the server, nothing changes.
 */
export function sameOriginIfSecure(configured: string): string {
  if (typeof window === "undefined" || window.location.protocol !== "https:") return configured;
  try {
    const url = new URL(configured);
    if (url.protocol !== "http:") return configured;
    return `${window.location.origin}${url.pathname.replace(/\/+$/, "")}`;
  } catch {
    return configured; // relative or unusual value: leave it alone
  }
}
