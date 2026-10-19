"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import { useAuth } from "@/contexts/AuthContext";
import { BrandMark } from "@/components/BrandMark";

/** Landing page for the backend's /auth/kc/callback redirect. The session
 * token arrives in the URL fragment, which is read here and then wiped from
 * the address bar. Lives outside (products) so a failed sign-in shows its
 * error here instead of bouncing straight back into Keycloak. */
export default function AuthCallbackPage() {
  const router = useRouter();
  const { completeSsoSignIn, signInWithKeycloak } = useAuth();
  const [error, setError] = useState<string | null>(null);
  const handledRef = useRef(false);

  useEffect(() => {
    // The fragment is wiped on first read, so a second run would see nothing.
    if (handledRef.current) return;
    handledRef.current = true;
    const params = new URLSearchParams(window.location.hash.slice(1));
    window.history.replaceState(null, "", window.location.pathname);

    const token = params.get("token");
    const email = params.get("email");
    if (!token || !email) {
      setError(params.get("error") || "Sign-in didn't complete. Please try again.");
      return;
    }
    completeSsoSignIn(
      { email, name: params.get("name") || null, picture: null },
      Number(params.get("count")) || 0,
      token,
    );
    const next = params.get("next") || "/";
    router.replace(next.startsWith("/") && !next.startsWith("//") ? next : "/");
  }, [completeSsoSignIn, router]);

  return (
    <div className="min-h-screen bg-zinc-50 flex items-center justify-center px-6 py-20">
      {error ? (
        <div className="w-full max-w-sm text-center bg-white rounded-2xl shadow-sm border border-zinc-200 px-8 py-10">
          <BrandMark className="mx-auto mb-5 w-11 h-11" />
          <h1 className="text-lg font-semibold text-zinc-900 mb-1.5">Couldn&apos;t sign you in</h1>
          <p className="text-sm text-zinc-500 mb-7 leading-relaxed">{error}</p>
          <button
            type="button"
            onClick={() => signInWithKeycloak("/")}
            className="inline-flex h-9 items-center rounded-md bg-zinc-900 px-4 text-sm font-medium text-white hover:bg-zinc-800 cursor-pointer"
          >
            Try again
          </button>
        </div>
      ) : (
        <div className="flex items-center gap-2 text-sm text-zinc-500">
          <Loader2 className="w-4 h-4 animate-spin" /> Signing you in…
        </div>
      )}
    </div>
  );
}
