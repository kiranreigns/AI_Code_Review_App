/** The API sends UTC times without a zone marker ("2026-12-20T18:10:50"). Read them as UTC. */
export function parseApiTime(value: string): Date {
  return new Date(/(Z|[+-]\d\d:?\d\d)$/.test(value) ? value : `${value}Z`);
}

const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ["day", 86_400],
  ["hour", 3_600],
  ["minute", 60],
];

/** "5 minutes ago", "yesterday", or the date once it is more than a month old. */
export function timeAgo(value: string | null | undefined, now: Date = new Date()): string {
  if (!value) return "never";
  const then = parseApiTime(value);
  const seconds = Math.round((then.getTime() - now.getTime()) / 1000);
  if (Math.abs(seconds) > 30 * 86_400) return then.toLocaleDateString(undefined, { dateStyle: "medium" });
  const formatter = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  for (const [unit, size] of UNITS) {
    if (Math.abs(seconds) >= size) return formatter.format(Math.trunc(seconds / size), unit);
  }
  return "just now";
}
