import { cn } from "@/lib/utils";

export const HORSE =
  "M11.5 27c0-4.6 5.4-6 6.2-10.2-1.900.2-3.300.7-4.500 1.9-.9.9-1.800 1.4-3.100 1.100l-1.800-.500c-1.200-.300-1.800-1.400-1.500-2.600 1-3.900 3.400-7.4 6.4-9.100L15 4l2.300 3.600C23.7 9.7 25.5 16 25.5 27Z";

/** CodeHorse's mark: a horse's head, cut like the knight on a chessboard. */
export function Logo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true" className={cn("size-6", className)}>
      <rect width="32" height="32" rx="7" className="fill-brand" />
      <path
        className="fill-background"
        d={HORSE}
      />
      <circle cx="16" cy="12" r="1.25" className="fill-brand" />
    </svg>
  );
}
