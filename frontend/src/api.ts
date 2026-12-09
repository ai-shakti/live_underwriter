import type { Review, SampleApplicant, UnderwriteResponse, UploadedDoc } from "./types";

const BASE = "/api";

/**
 * API-key handling.
 *
 * The key is NEVER baked into the bundle (no VITE_* variable: those are public).
 * The user types it once per browser session; it lives in sessionStorage only,
 * so it is gone when the tab closes and is not shared across tabs/origins.
 */
const KEY_STORAGE = "lu.apiKey";

export const apiKey = {
  get: (): string => sessionStorage.getItem(KEY_STORAGE) ?? "",
  set: (key: string) => sessionStorage.setItem(KEY_STORAGE, key.trim()),
  clear: () => sessionStorage.removeItem(KEY_STORAGE),
};

/** Thrown when the server rejects (or requires) credentials. */
export class AuthError extends Error {
  constructor(message = "A valid API key is required") {
    super(message);
    this.name = "AuthError";
  }
}

/** Turn a failed response into a short, safe message (never dump raw bodies). */
async function failure(resp: Response, what: string): Promise<Error> {
  if (resp.status === 401) return new AuthError();
  let detail = "";
  try {
    const body = await resp.json();
    if (typeof body?.detail === "string") detail = body.detail;
    else if (Array.isArray(body?.detail)) detail = body.detail.map((d: { msg?: string }) => d.msg).join("; ");
  } catch {
    /* non-JSON error body: ignore */
  }
  if (resp.status === 429) detail = "Too many requests — slow down and retry shortly";
  return new Error(`${what} failed (${resp.status})${detail ? `: ${detail}` : ""}`);
}

async function request(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  const key = apiKey.get();
  if (key) headers.set("X-API-Key", key);
  return fetch(`${BASE}${path}`, { ...init, headers });
}

/** Fetch curated sample applicants for testing. */
export async function fetchSamples(): Promise<SampleApplicant[]> {
  const resp = await request("/samples");
  if (!resp.ok) throw await failure(resp, "Fetch samples");
  return resp.json();
}

/** Run the underwriting graph on a transcript (optionally with uploaded docs). */
export async function runUnderwrite(
  transcript: string,
  documents: UploadedDoc[] = []
): Promise<UnderwriteResponse> {
  const resp = await request("/underwrite", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ transcript, documents }),
  });
  if (!resp.ok) throw await failure(resp, "Underwrite");
  return resp.json();
}

/** Upload a document (PDF) and extract its text. */
export async function uploadDocument(file: File): Promise<{ filename: string; content: string }> {
  const form = new FormData();
  form.append("file", file);
  const resp = await request("/documents/upload", { method: "POST", body: form });
  if (!resp.ok) throw await failure(resp, "Upload");
  const data = await resp.json();
  return { filename: data.filename, content: data.content };
}

/** List reviews (optionally pending only). */
export async function listReviews(pendingOnly = false): Promise<Review[]> {
  const resp = await request(`/reviews?pending_only=${pendingOnly}`);
  if (!resp.ok) throw await failure(resp, "List reviews");
  return resp.json();
}

/** Approve or decline a review (requires a key with the reviewer role). */
export async function resolveReview(
  id: number,
  status: "approved" | "declined",
  reviewerNote?: string
): Promise<Review> {
  const resp = await request(`/reviews/${id}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, reviewer_note: reviewerNote }),
  });
  if (resp.status === 403) throw new Error("Your key is not allowed to approve or decline reviews (reviewer role required)");
  if (!resp.ok) throw await failure(resp, "Resolve review");
  return resp.json();
}

/** Transcribe an audio blob (live voice intake). */
export async function transcribeAudio(blob: Blob): Promise<{ transcript: string }> {
  const form = new FormData();
  form.append("file", blob, "recording.wav");
  const resp = await request("/transcribe", { method: "POST", body: form });
  if (!resp.ok) throw await failure(resp, "Transcription");
  return resp.json();
}

export interface HealthInfo {
  status: string;
  version: string;
  llm_mode: "local" | "remote" | "demo";
  auth_required: boolean;
}

/** Health check (public). */
export async function health(): Promise<HealthInfo> {
  const resp = await request("/health");
  if (!resp.ok) throw await failure(resp, "Health check");
  return resp.json();
}
