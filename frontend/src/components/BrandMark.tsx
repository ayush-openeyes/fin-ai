import Image from "next/image";
import logo from "@/assets/logo.png";

/** Fin AI logomark, rendered everywhere the brand mark appears (main nav,
 * footer, RAG workspace nav, recruitment header). `variant` is kept for the
 * existing call sites ("dark" for light backgrounds, "light" for the dark
 * footer); the round logo reads on both, so it only adjusts the ring. */
export function BrandMark({
  variant = "dark",
  className = "",
}: {
  variant?: "dark" | "light";
  className?: string;
}) {
  const ring = variant === "dark" ? "ring-zinc-200" : "ring-white/20";

  return (
    <Image
      src={logo}
      alt="Fin AI logo"
      width={32}
      height={32}
      priority
      className={`w-8 h-8 rounded-full ring-1 ${ring} shadow-sm shrink-0 group-hover:scale-105 transition-transform ${className}`}
    />
  );
}
