"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  AUTH_EXPIRED_EVENT,
  clearStoredSession,
  loadStoredSession,
  saveStoredSession,
  type AuthUser,
} from "@/lib/auth";
import { getApiBaseUrl } from "@/lib/apiConfig";

const API_URL = getApiBaseUrl();
export const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || "";

// Single kill switch for the whole login feature. /auth/google issues a
// real JWT enforced by the backend on every protected route (see
// api/deps.py::get_current_user), so this must stay on in any deployed
// environment — off here while the backend enforces auth would just mean a
// signed-out visitor sees raw 401s instead of the sign-in prompt.
// NEXT_PUBLIC_AUTH_GATE_ENABLED=false (build time) hides it — only for a
// deploy whose backend runs ENVIRONMENT=development, which accepts tokenless
// requests as the dev admin user.
export const AUTH_GATE_ENABLED = process.env.NEXT_PUBLIC_AUTH_GATE_ENABLED !== "false";

// OpenEyes Keycloak SSO (shared with Board and the other internal tools).
// Build-time switch; when on, the sign-in wall sends the visitor straight to
// Keycloak instead of showing the Google button.
export const KEYCLOAK_ENABLED = process.env.NEXT_PUBLIC_KEYCLOAK_ENABLED === "true";

const GSI_SCRIPT_SRC = "https://accounts.google.com/gsi/client";

// When the backend refuses a stored session we sign in again automatically,
// but only once in this window: a session refused right after sign-in means
// something other than expiry is wrong, and looping through SSO would hide it.
const REAUTH_KEY = "agenticflow:reauth-at";
const REAUTH_WINDOW_MS = 2 * 60 * 1000;
const SESSION_REFUSED_MESSAGE =
  "Fin AI could not accept your sign-in. Please sign in again, or ask an admin to check your Fin AI access.";

function recentlyReauthenticated(): boolean {
  try {
    const at = Number(window.sessionStorage.getItem(REAUTH_KEY) || 0);
    return Date.now() - at < REAUTH_WINDOW_MS;
  } catch {
    return false;
  }
}

export type AuthStatus = "loading" | "signed-out" | "signed-in" | "error";

interface AuthContextValue {
  status: AuthStatus;
  user: AuthUser | null;
  uniqueUserCount: number | null;
  /** A failed sign-in attempt — surfaced next to the button, cleared on retry. */
  errorMessage: string | null;
  /** True when NEXT_PUBLIC_GOOGLE_CLIENT_ID is missing — a setup issue, not a user-facing error. */
  notConfigured: boolean;
  gsiReady: boolean;
  signOut: () => void;
  /** Full-page redirect into Keycloak; `returnTo` is an in-app path. */
  signInWithKeycloak: (returnTo?: string) => void;
  /** Called by /auth/callback with what the backend handed back. */
  completeSsoSignIn: (user: AuthUser, uniqueUserCount: number, accessToken: string) => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

/** Loads the Google Identity Services script exactly once, however many components ask for it. */
function loadGsiScript(onReady: () => void) {
  if (typeof window === "undefined") return;
  if (window.google?.accounts?.id) {
    onReady();
    return;
  }
  const existing = document.querySelector<HTMLScriptElement>(`script[src="${GSI_SCRIPT_SRC}"]`);
  if (existing) {
    existing.addEventListener("load", onReady, { once: true });
    return;
  }
  const script = document.createElement("script");
  script.src = GSI_SCRIPT_SRC;
  script.async = true;
  script.defer = true;
  script.onload = onReady;
  document.head.appendChild(script);
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [user, setUser] = useState<AuthUser | null>(null);
  const [uniqueUserCount, setUniqueUserCount] = useState<number | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [gsiReady, setGsiReady] = useState(false);
  const notConfigured = !GOOGLE_CLIENT_ID;
  const initializedRef = useRef(false);

  const applySession = useCallback((nextUser: AuthUser, nextCount: number, accessToken: string) => {
    setUser(nextUser);
    setUniqueUserCount(nextCount);
    setStatus("signed-in");
    saveStoredSession({ user: nextUser, uniqueUserCount: nextCount, accessToken });
  }, []);

  const handleCredentialResponse = useCallback(
    async (response: { credential: string }) => {
      setStatus("loading");
      setErrorMessage(null);
      try {
        const res = await fetch(`${API_URL}/api/v1/auth/google`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id_token: response.credential }),
        });
        if (!res.ok) {
          const body = await res.json().catch(() => null);
          throw new Error(body?.detail || `Sign-in failed (${res.status})`);
        }
        const data = await res.json();
        applySession(data.user, data.unique_user_count, data.access_token);
      } catch (err) {
        console.error("Google sign-in failed", err);
        setStatus("signed-out");
        setErrorMessage(
          err instanceof Error ? err.message : "Sign-in failed. Please try again.",
        );
      }
    },
    [applySession],
  );

  // Restore whatever was signed in last session immediately (so gated pages
  // don't flash a sign-in screen on every navigation), then quietly refresh
  // the tester count in the background — it changes as other people sign in.
  useEffect(() => {
    const stored = loadStoredSession();
    if (stored) {
      setUser(stored.user);
      setUniqueUserCount(stored.uniqueUserCount);
      setStatus("signed-in");
      // The stored token may no longer be accepted (expired, or issued for a
      // different account). Check it once; on 401 drop it so the gate signs
      // in again rather than leaving every request on the page failing.
      fetch(`${API_URL}/api/v1/recruitment/me`, { headers: { Authorization: `Bearer ${stored.accessToken}` } })
        .then((res) => {
          if (res.status === 401) window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
        })
        .catch(() => {}); // offline / server down: keep the session, nothing to decide
      fetch(`${API_URL}/api/v1/auth/stats`)
        .then((res) => (res.ok ? res.json() : null))
        .then((data) => {
          if (data?.unique_user_count != null) setUniqueUserCount(data.unique_user_count);
        })
        .catch(() => {});
    } else {
      setStatus("signed-out");
    }
  }, []);

  useEffect(() => {
    if (notConfigured) return;
    loadGsiScript(() => {
      setGsiReady(true);
      if (initializedRef.current || !window.google) return;
      initializedRef.current = true;
      window.google.accounts.id.initialize({
        client_id: GOOGLE_CLIENT_ID,
        callback: handleCredentialResponse,
        auto_select: false,
        cancel_on_tap_outside: true,
      });
    });
  }, [handleCredentialResponse, notConfigured]);

  useEffect(() => {
    const onExpired = () => {
      clearStoredSession();
      setUser(null);
      setUniqueUserCount(null);
      if (recentlyReauthenticated()) {
        setErrorMessage(SESSION_REFUSED_MESSAGE);
      }
      setStatus("signed-out");
    };
    window.addEventListener(AUTH_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, onExpired);
  }, []);

  const signOut = useCallback(() => {
    window.google?.accounts.id.disableAutoSelect();
    clearStoredSession();
    setUser(null);
    setUniqueUserCount(null);
    setStatus("signed-out");
    // Also end the shared SSO session, or the gate would sign the user
    // straight back in on the next product page.
    if (KEYCLOAK_ENABLED) window.location.assign(`${API_URL}/api/v1/auth/kc/logout`);
  }, []);

  const signInWithKeycloak = useCallback((returnTo?: string) => {
    try {
      window.sessionStorage.setItem(REAUTH_KEY, String(Date.now()));
    } catch {}
    const params = new URLSearchParams({ return_to: returnTo || "/" });
    window.location.assign(`${API_URL}/api/v1/auth/kc/start?${params}`);
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      status, user, uniqueUserCount, errorMessage, notConfigured, gsiReady, signOut,
      signInWithKeycloak, completeSsoSignIn: applySession,
    }),
    [status, user, uniqueUserCount, errorMessage, notConfigured, gsiReady, signOut, signInWithKeycloak, applySession],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within an AuthProvider");
  return ctx;
}
