import createClient from "openapi-fetch";
import type { components, paths } from "./schema";

export type Schemas = components["schemas"];

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

// Every call goes to this app's own /api route, which adds the session token.
export const api = createClient<paths>({ baseUrl: "/api" });

function messageFrom(error: unknown, status: number): string {
  const detail = (error as { detail?: unknown } | undefined)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length > 0) return "The request was not accepted.";
  return `The request failed (${status}).`;
}

/** Turn openapi-fetch's { data, error } into a value or a thrown ApiError, which TanStack Query understands. */
export async function unwrap<T>(
  request: Promise<{ data?: T; error?: unknown; response: Response }>,
): Promise<T> {
  const { data, error, response } = await request;
  if (response.status === 401 && typeof window !== "undefined") {
    window.location.replace("/login"); // the session ended
  }
  if (error !== undefined || data === undefined) {
    throw new ApiError(response.status, messageFrom(error, response.status));
  }
  return data;
}
