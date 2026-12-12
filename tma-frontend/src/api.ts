import type {
  FccCommute, FccCommuteEvaluation, FccCommuteOfferBody, FccCommuteRouteBody, FccCommuteSettingsBody, FccCommuteTripBody, FccConsumption, FccLoanSchedulePreview, FccRefinance, FccRefinanceBody, FundingPlan, FundingRequestBody, ProjectsResponse, DashboardResponse, LeadsResponse, LeadDetail, ActivityResponse, ApprovalsResponse, FinancePulse, AssetsResponse, Asset, SystemHealth, GameToday, GameCheckin, CheckinTask, OwnerControlCenter, AuthResponse, Venture, VenturesResponse, MarketingStatusResponse, CommandCenterResponse, MyWorkResponse, NewTaskInput, FccOverview, FccAccountsView, FccNetWorth, FccCashflow, FccImportPreview, FccImportRun, FccClassifyView, FccRuleView, FccAccountsForecast, FccForecastParams, FccScenarios, FccTurn, PortfolioLabParams, PortfolioLabView, PaceParams, PaceView, StressParams, StressView } from "./types";
import { wakeFetch } from "./lib/wakeFetch";

const BASE = (import.meta.env.VITE_API_URL as string) ?? "";
const DEV_ID = (import.meta.env.VITE_DEV_TELEGRAM_ID as string) ?? "";

declare global {
  interface Window {
    Telegram?: { WebApp?: { initData?: string; ready?: () => void; platform?: string; version?: string } };
  }
}

function authHeaders(): Record<string, string> {
  const platform = window.Telegram?.WebApp?.platform;
  const platformHeader: Record<string, string> = platform ? { "X-TMA-Platform": platform } : {};

  if (DEV_ID) {
    return { "X-Dev-Telegram-Id": DEV_ID, ...platformHeader };
  }
  const raw = window.Telegram?.WebApp?.initData ?? "";
  if (raw) return { "X-Telegram-Init-Data": raw, ...platformHeader };
  return { ...platformHeader };
}

async function throwApiError(r: Response, fallback: string): Promise<never> {
  let message = fallback || `API ${r.status}`;
  try {
    const data = await r.json() as { error?: string; message?: string; valid?: string[] };
    const detail = data.error || data.message;
    message = detail ? `${detail}` : message;
    if (data.valid?.length) message += ` (${data.valid.join(", ")})`;
  } catch {
    try {
      const text = await r.text();
      if (text) message = text;
    } catch {
      // Keep the fallback.
    }
  }
  throw new Error(message);
}

export async function fetchProjects(): Promise<ProjectsResponse> {
  const r = await wakeFetch(`${BASE}/api/projects`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<ProjectsResponse>;
}

export async function fetchMarketingStatus(): Promise<MarketingStatusResponse> {
  const r = await wakeFetch(`${BASE}/api/marketing/demands`, { headers: authHeaders() });
  if (!r.ok) await throwApiError(r, `API ${r.status}`);
  return r.json() as Promise<MarketingStatusResponse>;
}

export async function fetchTmaAuth(): Promise<AuthResponse | null> {
  const initData = window.Telegram?.WebApp?.initData ?? "";
  if (!initData) return null;
  const r = await wakeFetch(`${BASE}/api/tma/auth`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ initData }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<AuthResponse>;
}

export async function fetchDashboard(slug: string): Promise<DashboardResponse> {
  const r = await wakeFetch(`${BASE}/api/projects/${slug}/dashboard`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<DashboardResponse>;
}

export async function fetchLeads(
  domain: string,
  opts?: {
    view?: string; search?: string; status?: string; source?: string;
    next_action?: string; temperature?: string; experience_status?: string; date_range?: string;
  },
): Promise<LeadsResponse> {
  const params = new URLSearchParams();
  if (domain) params.set("domain", domain);
  if (opts?.view) params.set("view", opts.view);
  if (opts?.search) params.set("search", opts.search);
  if (opts?.status) params.set("status", opts.status);
  if (opts?.source) params.set("source", opts.source);
  if (opts?.next_action) params.set("next_action", opts.next_action);
  if (opts?.temperature) params.set("temperature", opts.temperature);
  if (opts?.experience_status) params.set("experience_status", opts.experience_status);
  if (opts?.date_range && opts.date_range !== "all") params.set("date_range", opts.date_range);
  const qs = params.toString();
  const r = await wakeFetch(`${BASE}/api/leads${qs ? `?${qs}` : ""}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<LeadsResponse>;
}

export async function fetchLead(leadId: string): Promise<LeadDetail> {
  const r = await wakeFetch(`${BASE}/api/leads/${encodeURIComponent(leadId)}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<LeadDetail>;
}

export async function askAI(contextId: string, question: string): Promise<string> {
  const r = await wakeFetch(`${BASE}/api/ai/ask`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ context: "lead_card", context_id: contextId, question }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
  const data = await r.json() as { answer: string };
  return data.answer;
}

export async function createFollowup(leadId: string, note: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/followup`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ lead_id: leadId, note }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
}

export async function fetchApprovals(): Promise<ApprovalsResponse> {
  const r = await wakeFetch(`${BASE}/api/approvals`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<ApprovalsResponse>;
}

export async function actOnApproval(
  approvalId: string,
  action: "approve" | "reject",
  note?: string,
): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/approvals/${encodeURIComponent(approvalId)}`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ action, note: note ?? "" }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
}

export async function bulkApprove(): Promise<{ approved: number; skipped: number }> {
  const r = await wakeFetch(`${BASE}/api/approvals/bulk`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<{ approved: number; skipped: number }>;
}

export async function fetchAssets(): Promise<AssetsResponse> {
  const r = await wakeFetch(`${BASE}/api/assets`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<AssetsResponse>;
}

export async function fetchAsset(assetId: string): Promise<Asset> {
  const r = await wakeFetch(`${BASE}/api/assets/${encodeURIComponent(assetId)}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<Asset>;
}

export async function updateAsset(
  assetId: string,
  fields: Partial<{
    "Current Value": number;
    "Mortgage Balance": number;
    "Monthly Income": number;
    "Status": string;
    "Ownership %": number;
  }>,
): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/assets/${encodeURIComponent(assetId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
}

export async function fetchFinancePulse(): Promise<FinancePulse> {
  const r = await wakeFetch(`${BASE}/api/finance/pulse`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<FinancePulse>;
}

export async function fetchActivity(domain?: string): Promise<ActivityResponse> {
  const params = domain ? `?domain=${encodeURIComponent(domain)}` : "";
  const r = await wakeFetch(`${BASE}/api/activity${params}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<ActivityResponse>;
}

export async function fetchHealth(): Promise<SystemHealth> {
  const r = await wakeFetch(`${BASE}/api/health`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<SystemHealth>;
}

export async function fetchOwnerControlCenter(): Promise<OwnerControlCenter> {
  const r = await wakeFetch(`${BASE}/api/owner/control-center`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<OwnerControlCenter>;
}

export async function fetchCommandCenter(): Promise<CommandCenterResponse> {
  const r = await wakeFetch(`${BASE}/api/owner/command-center`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<CommandCenterResponse>;
}

export async function fetchMyWork(): Promise<MyWorkResponse> {
  const r = await wakeFetch(`${BASE}/api/owner/my-work`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<MyWorkResponse>;
}

export async function updateTaskStatus(taskId: string, status: "done"): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/tasks/${encodeURIComponent(taskId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
  if (!r.ok) await throwApiError(r, `Task update failed (${r.status})`);
}

export async function extendTaskDeadline(taskId: string, dueDate: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/tasks/${encodeURIComponent(taskId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ due_date: dueDate }),
  });
  if (!r.ok) await throwApiError(r, `Task extend failed (${r.status})`);
}

export async function createOwnerTask(input: NewTaskInput): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/owner/my-work`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!r.ok) await throwApiError(r, `Task create failed (${r.status})`);
}

export async function emergencyStop(action: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/health/emergency`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ action }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
}

/** Thrown by emergencyClear() on HTTP 409 — the flag's operation_id moved
 * since this screen last loaded (someone/something else changed it).
 * Distinguished from a generic Error so the caller can refresh + prompt
 * instead of showing a raw "API 409" message. */
export class EmergencyClearConflictError extends Error {
  constructor() {
    super("emergency-clear-conflict");
  }
}

export async function emergencyClear(action: string, expectedOperationId: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/health/emergency/clear`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ action, expected_operation_id: expectedOperationId }),
  });
  if (r.status === 409) throw new EmergencyClearConflictError();
  if (!r.ok) throw new Error(`API ${r.status}`);
}

export async function fetchGameToday(): Promise<GameToday> {
  const r = await wakeFetch(`${BASE}/api/game/today`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<GameToday>;
}

export async function completeTask(taskId: string): Promise<{ ok: boolean; coins_awarded: number }> {
  const r = await wakeFetch(`${BASE}/api/game/tasks/${encodeURIComponent(taskId)}/done`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<{ ok: boolean; coins_awarded: number }>;
}

export async function updateCheckinTaskStatus(taskId: string, status: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/game/checkin/tasks/${encodeURIComponent(taskId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
}

export async function fetchGameCheckin(): Promise<GameCheckin> {
  const r = await wakeFetch(`${BASE}/api/game/checkin`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<GameCheckin>;
}

export async function saveGameCheckin(
  tasks: CheckinTask[]
): Promise<{ ok: boolean; total_xp: number; updated_at: string; updated_by: string }> {
  const r = await wakeFetch(`${BASE}/api/game/checkin`, {
    method: "PUT",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ tasks }),
  });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json();
}

/** Mirrors the ActionGateway response shape from _queue_or_owner_execute:
 * status "executed" (200) means the write already happened — callers should
 * refetch to show the true persisted state. status "pending_approval" (202)
 * means a Manager's request is queued — callers must NOT optimistically
 * show the change as live (PIPELINE-1 remediation item 4 — no false success). */
export interface PatchLeadResult {
  status: "executed" | "pending_approval" | string;
  [key: string]: unknown;
}

export async function patchLead(
  leadId: string,
  fields: Partial<{
    status: string;
    score: number;
    outcome: string;
    next_followup: string;
    owner: string[];      // Airtable multipleRecordLinks — must be array of record IDs
    next_step: string;
    experience_status: string;
  }>,
): Promise<PatchLeadResult> {
  const r = await wakeFetch(`${BASE}/api/leads/${encodeURIComponent(leadId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  });
  if (!r.ok) await throwApiError(r, `Lead update failed (${r.status})`);
  return r.json() as Promise<PatchLeadResult>;
}

export async function setLeadOutcome(leadId: string, outcome: string): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/leads/${encodeURIComponent(leadId)}/outcome`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ outcome }),
  });
  if (!r.ok) await throwApiError(r, `Outcome update failed (${r.status})`);
}

export async function createLeadTask(
  leadId: string,
  task: { title: string; due_date?: string; notes?: string },
): Promise<{ id: string }> {
  const r = await wakeFetch(`${BASE}/api/leads/${encodeURIComponent(leadId)}/task`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(task),
  });
  if (!r.ok) await throwApiError(r, `Task creation failed (${r.status})`);
  return r.json() as Promise<{ id: string }>;
}

export async function fetchVentures(stage?: string): Promise<VenturesResponse> {
  const params = stage ? `?stage=${encodeURIComponent(stage)}` : "";
  const r = await wakeFetch(`${BASE}/api/ventures${params}`, { headers: authHeaders() });
  if (!r.ok) await throwApiError(r, `API ${r.status}`);
  return r.json() as Promise<VenturesResponse>;
}

export async function fetchVenture(ventureId: string): Promise<Venture> {
  const r = await wakeFetch(`${BASE}/api/ventures/${encodeURIComponent(ventureId)}`, { headers: authHeaders() });
  if (!r.ok) await throwApiError(r, `API ${r.status}`);
  return r.json() as Promise<Venture>;
}

export async function createVenture(
  fields: Partial<{
    name: string;
    stage: string;
    domain: string;
    conviction: string;
    estimated_potential: number;
    target_decision_date: string;
    decision_log: string;
    next_action: string;
    notes: string;
  }>,
): Promise<Venture> {
  const r = await wakeFetch(`${BASE}/api/ventures`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  });
  if (!r.ok) await throwApiError(r, `Venture creation failed (${r.status})`);
  return r.json() as Promise<Venture>;
}

export async function updateVenture(
  ventureId: string,
  fields: Partial<{
    name: string;
    stage: string;
    domain: string;
    conviction: string;
    estimated_potential: number;
    target_decision_date: string;
    decision_log: string;
    next_action: string;
    notes: string;
  }>,
): Promise<void> {
  const r = await wakeFetch(`${BASE}/api/ventures/${encodeURIComponent(ventureId)}`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  });
  if (!r.ok) await throwApiError(r, `Venture update failed (${r.status})`);
}

export async function fetchFccOverview(): Promise<FccOverview> {
  const r = await wakeFetch(`${BASE}/api/fcc/overview`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccOverview>;
}

/** Financial accounts + consolidated value (read-only; owner-only, same gate as the FCC). Errors carry the HTTP status. */
export async function fetchFccAccounts(): Promise<FccAccountsView> {
  const r = await wakeFetch(`${BASE}/api/fcc/accounts`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccAccountsView>;
}

/** Unified net worth (read-only; owner-only, same gate as the FCC). Every number is the server's. Errors carry the HTTP status. */
export async function fetchFccNetWorth(): Promise<FccNetWorth> {
  const r = await wakeFetch(`${BASE}/api/fcc/net-worth`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccNetWorth>;
}

/** Monthly cashflow: income by source vs expenses by category (read-only; owner-only, same gate as the FCC). Errors carry the HTTP status. */
export async function fetchFccCashflow(months = 6): Promise<FccCashflow> {
  const r = await wakeFetch(`${BASE}/api/fcc/cashflow?months=${encodeURIComponent(String(months))}`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccCashflow>;
}

/** Statement import — multipart: the file never leaves the server's memory and is re-sent with each step (the server rebuilds the writes from it). */
async function importCall<T>(path: string, form: FormData): Promise<T> {
  const r = await wakeFetch(`${BASE}${path}`, { method: "POST", headers: authHeaders(), body: form });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) {
    const error = new Error((body as { error?: string; message?: string }).error ?? (body as { message?: string }).message ?? `API ${r.status}`) as Error & { status?: number; body?: unknown };
    error.status = r.status;
    error.body = body;
    throw error;
  }
  return body as T;
}
export const postFccImportPreview = (form: FormData): Promise<FccImportPreview> => importCall<FccImportPreview>("/api/fcc/import/preview", form);
/** Refinance simulation for ONE typed offer (read-only; owner only). The server validates every number. */
export async function postFccRefinance(body: FccRefinanceBody): Promise<FccRefinance> {
  const r = await wakeFetch(`${BASE}/api/fcc/loans/refinance`, { method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(body) });
  const data = (await r.json().catch(() => ({}))) as FccRefinance & { error?: string };
  if (!r.ok) throw new Error(data.error ?? `API ${r.status}`);
  return data;
}
export const postFccLoanSchedule = (form: FormData): Promise<FccLoanSchedulePreview> => importCall<FccLoanSchedulePreview>("/api/fcc/loans/schedule", form);
export const postFccImportRun = (form: FormData): Promise<FccImportRun> => importCall<FccImportRun>("/api/fcc/import/run", form);

/** One-by-one classification of imported expenses without a category. The client names a record and a category; the server chooses the table and the field. */
export async function fetchFccClassify(skip: string[] = []): Promise<FccClassifyView> {
  const q = skip.length ? `?skip=${encodeURIComponent(skip.slice(0, 60).join(","))}` : "";
  const r = await wakeFetch(`${BASE}/api/fcc/classify${q}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<FccClassifyView>;
}
export async function postFccClassify(body: { event_id: string; category: string; apply_same: boolean }): Promise<FccClassifyView> {
  const r = await wakeFetch(`${BASE}/api/fcc/classify`, { method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(body) });
  const data = (await r.json().catch(() => ({}))) as FccClassifyView & { message?: string; error?: string };
  if (!r.ok) throw new Error(data.message || data.error || `API ${r.status}`);
  return data;
}

/** Descriptions (rows of the owner's rules table) waiting for a category: the client names a rule and a category; the server chooses the table and the fields. */
export async function fetchFccRules(skip: string[] = []): Promise<FccRuleView> {
  const q = skip.length ? `?skip=${encodeURIComponent(skip.slice(0, 60).join(","))}` : "";
  const r = await wakeFetch(`${BASE}/api/fcc/classify-rules${q}`, { headers: authHeaders() });
  if (!r.ok) throw new Error(`API ${r.status}`);
  return r.json() as Promise<FccRuleView>;
}
export async function postFccRule(body: { rule_id: string; category: string }): Promise<FccRuleView> {
  const r = await wakeFetch(`${BASE}/api/fcc/classify-rules`, { method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(body) });
  const data = (await r.json().catch(() => ({}))) as FccRuleView & { message?: string; error?: string };
  if (!r.ok) throw new Error(data.message || data.error || `API ${r.status}`);
  return data;
}

/** Per-account + consolidated forecast. The body carries only the assumptions typed on the screen; starting values come from the server. */
export async function postFccAccountsForecast(params: FccForecastParams): Promise<FccAccountsForecast> {
  const r = await wakeFetch(`${BASE}/api/fcc/accounts/forecast`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(params),
  });
  const data = (await r.json().catch(() => ({}))) as FccAccountsForecast & { error?: string };
  if (!r.ok) {
    const error = new Error(data.error || `API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return data;
}

/** Funding planner step 2: the SAME request as the comparison + the option ids to keep. The server recomputes the plan from its own data and opens
 *  a draft (nothing is written); the owner then reviews and confirms through postFccWrite("אשר"). */
export async function postFccFundingSave(body: FundingRequestBody, selected: string[]): Promise<FccTurn> {
  const r = await wakeFetch(`${BASE}/api/fcc/funding/plan/save`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ ...body, selected }),
  });
  const data = (await r.json().catch(() => ({}))) as FccTurn & { error?: string };
  if (!r.ok && !data.state) throw new Error(data.error || `API ${r.status}`);
  return data;
}

/** Funding planner step 4: a follow-up TASK for one option of the goal's SAVED plan. Only ids/type go up (the title is fixed on the server); the
 *  server opens the existing follow-up draft and the owner confirms through postFccWrite("אשר"). */
export async function postFccFundingFollowup(goalId: string, optionType: string): Promise<FccTurn> {
  const r = await wakeFetch(`${BASE}/api/fcc/funding/plan/followup`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ goal_id: goalId, option_type: optionType }),
  });
  const data = (await r.json().catch(() => ({}))) as FccTurn & { error?: string };
  if (!r.ok && !data.state) throw new Error(data.error || `API ${r.status}`);
  return data;
}

/** Goal Funding Planner (step 1b): typed options -> POST /api/fcc/funding/plan. Read-only on the server; the page shows only what comes back. */
export async function postFccFundingPlan(body: FundingRequestBody): Promise<FundingPlan> {
  const r = await wakeFetch(`${BASE}/api/fcc/funding/plan`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  const data = (await r.json().catch(() => ({}))) as FundingPlan & { error?: string };
  if (!r.ok) {
    const error = new Error(data.error || `API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return data;
}

/** The ONE FCC conversation endpoint (shared with chat): the server keeps the draft and replies with the
 *  next question / review / receipt. No client-side parsing; "אשר" / "ערוך" / "בטל" are just text. */
export async function fetchFccLoanScenario(budget: number): Promise<FccScenarios> {
  const r = await wakeFetch(`${BASE}/api/fcc/loans/scenario?budget=${encodeURIComponent(String(budget))}`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccScenarios>;
}

/** The ONE structured entry of the contextual composer (chips / card actions). Opens a draft with the intent's fixed
 *  fields only — nothing is written; the owner then confirms through postFccWrite("אשר"). */
export async function postFccIntent(intent: string, entityId?: string): Promise<FccTurn> {
  const r = await wakeFetch(`${BASE}/api/fcc/intent/start`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ intent, ...(entityId ? { entity_id: entityId } : {}) }),
  });
  const data = (await r.json().catch(() => ({}))) as FccTurn & { error?: string };
  if (!r.ok && !data.state) throw new Error(data.error || `API ${r.status}`);
  return data;
}

export async function postFccWrite(body: { text: string; goal_id?: string; scope?: string }): Promise<FccTurn> {
  const r = await wakeFetch(`${BASE}/api/fcc/write`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  const data = (await r.json().catch(() => ({}))) as FccTurn & { error?: string };
  if (!r.ok && !data.state) throw new Error(data.error || `API ${r.status}`);
  return data;
}

/** "מעבדת העתיד": read-only simulation (server runs portfolio_lab; FCC flag + canary + owner). Nothing is stored or written. */
export async function postPortfolioLabSimulate(params: PortfolioLabParams): Promise<PortfolioLabView> {
  const r = await wakeFetch(`${BASE}/api/portfolio-lab/simulate`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(params),
  });
  const data = (await r.json().catch(() => ({}))) as PortfolioLabView & { error?: string };
  if (!r.ok) {
    const error = new Error(data.error || `API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return data;
}

/** E1d: liquidity stress test (read-only; FCC flag + canary + owner). The body carries only the assumptions typed on the screen. */
export async function postLiquidityStress(params: StressParams): Promise<StressView> {
  const r = await wakeFetch(`${BASE}/api/portfolio-lab/liquidity-stress`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(params),
  });
  const data = (await r.json().catch(() => ({}))) as StressView & { error?: string };
  if (!r.ok) {
    const error = new Error(data.error || `API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return data;
}

/** C4: actual accumulation pace vs the plan. The body carries only the assumptions typed on the screen; every balance, deposit and number is the server's. */
export async function postFccPace(params: PaceParams): Promise<PaceView> {
  const r = await wakeFetch(`${BASE}/api/fcc/pace`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(params),
  });
  const data = (await r.json().catch(() => ({}))) as PaceView & { error?: string };
  if (!r.ok) {
    const error = new Error(data.error || `API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return data;
}

/** Consumption by month: expenses by category by the day of the purchase (read-only; owner-only, same gate as the FCC). Errors carry the HTTP status. */
export async function fetchFccConsumption(months = 6): Promise<FccConsumption> {
  const r = await wakeFetch(`${BASE}/api/fcc/consumption?months=${encodeURIComponent(String(months))}`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccConsumption>;
}

/** Commute income: the owner's paid recurring rides (routes, the answerable days, the month's income, the trips table). Owner only. */
export async function fetchFccCommute(): Promise<FccCommute> {
  const r = await wakeFetch(`${BASE}/api/fcc/commute`, { headers: authHeaders() });
  if (!r.ok) {
    const error = new Error(`API ${r.status}`) as Error & { status?: number };
    error.status = r.status;
    throw error;
  }
  return r.json() as Promise<FccCommute>;
}
async function commutePost(path: string, body: unknown): Promise<FccCommute> {
  const r = await wakeFetch(`${BASE}${path}`, { method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(body) });
  const data = (await r.json().catch(() => ({}))) as FccCommute & { message?: string; error?: string };
  if (!r.ok) throw new Error(data.message ?? data.error ?? `API ${r.status}`);
  return data;
}
/** One day's answer for one route: no ride, or a ride with 2 / 3 stops. The server picks the table, the fields and the price. */
export const postFccCommuteDay = (body: { route_id: string; date: string; outcome: "yes" | "no"; stops?: number; start_time?: string; minutes_one_way?: number; return_start_time?: string; return_minutes?: number }): Promise<FccCommute> => commutePost("/api/fcc/commute/day", body);
export const postFccCommuteRoute = (body: FccCommuteRouteBody): Promise<FccCommute> => commutePost("/api/fcc/commute/route", body);
export const postFccCommuteTrip = (body: FccCommuteTripBody): Promise<FccCommute> => commutePost("/api/fcc/commute/trip", body);
export const postFccCommuteSettings = (body: FccCommuteSettingsBody): Promise<FccCommute> => commutePost("/api/fcc/commute/settings", body);
/** A ride offer priced BEFORE it is taken — read-only on the server (nothing is saved). */
export async function postFccCommuteEvaluate(body: FccCommuteOfferBody): Promise<FccCommuteEvaluation> {
  const r = await wakeFetch(`${BASE}/api/fcc/commute/evaluate`, { method: "POST", headers: { "Content-Type": "application/json", ...authHeaders() }, body: JSON.stringify(body) });
  const data = (await r.json().catch(() => ({}))) as FccCommuteEvaluation & { error?: string };
  if (!r.ok) throw new Error(data.error ?? `API ${r.status}`);
  return data;
}
