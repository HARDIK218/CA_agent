export const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";

export interface ErrorCodeItem {
  code: string;
  row_index: number | null;
  message: string;
  field?: string | null;
  expected?: string | null;
  actual?: string | null;
}

export interface ClientSummary {
  id: string;
  name: string;
  gstin: string | null;
  pan: string | null;
  tier: string;
  total_requests: number;
  counts_by_status: Record<string, number>;
  progress_percent: number;
}

export interface RequestRowSummary {
  id: string;
  client_id: string;
  client_name: string;
  parent_request_id: string | null;
  filing_period: string;
  doc_type: string;
  internal_due_date: string;
  status: string;
  reminder_count: number;
  error_codes: ErrorCodeItem[];
  archived_file_url: string | null;
  has_new_vendor: boolean;
  source_channel?: "whatsapp" | "email" | "manual";
  provider_message_id?: string | null;
  updated_at: string | null;
}

export interface DemoSampleItem {
  filename: string;
  size_bytes: number;
  title: string;
  highlight: string;
  download_url: string;
}

export interface WhatsAppPipelineResult {
  request_id: string;
  filename: string;
  doc_type: string;
  status: string;
  is_pdf_unlocked: boolean;
  halt: boolean;
  halt_reason: string | null;
  errors: ErrorCodeItem[];
  has_unresolved_new_vendor: boolean;
  child_requests: Array<{
    request_id: string;
    doc_type: string;
    status: string;
    has_unresolved_new_vendor?: boolean;
  }>;
  audit_events: Array<{
    action: string;
    actor: string;
    details: Record<string, unknown>;
  }>;
  bot_reply: string;
}

export interface WhatsAppSimulateResponse {
  status: string;
  provider_message_id: string;
  from_phone: string;
  filename: string;
  webhook_payload: Record<string, unknown>;
  pipeline_results: WhatsAppPipelineResult[];
  burst_ack?: string;
}

export interface DashboardSummaryResponse {
  clients: ClientSummary[];
  filing_periods: string[];
  totals: Record<string, number>;
  requests: RequestRowSummary[];
}

export interface ClientLedger {
  id: string;
  ledger_name: string;
  ledger_group: string;
  gstin: string | null;
}

export interface ExtractedTransactionItem {
  id: string;
  txn_hash: string;
  canonical_json: Record<string, unknown>;
  mapped_ledger_id: string | null;
  is_new_vendor: boolean;
}

export interface RequestDetailResponse {
  request: {
    id: string;
    client_id: string;
    client_name: string;
    client_gstin: string | null;
    client_tier: string;
    filing_period: string;
    doc_type: string;
    internal_due_date: string;
    status: string;
    reminder_count: number;
    raw_file_uri: string | null;
    unlocked_file_uri: string | null;
    archived_file_url: string | null;
    canonical_payload: Record<string, unknown>;
  };
  error_codes: ErrorCodeItem[];
  extracted_transactions: ExtractedTransactionItem[];
  pdf_preview_url: string;
  client_ledgers: ClientLedger[];
}

export interface QuickCreateLedgerInput {
  ledger_name: string;
  ledger_group: string;
  gstin?: string | null;
  assign_to_txn_id?: string | null;
}

export interface RevalidateApprovePayload {
  canonical_payload: Record<string, unknown>;
  ledger_assignments: Record<string, string>;
  new_ledgers: QuickCreateLedgerInput[];
  actor?: string;
}

export interface SyncResponse {
  status: string;
  target: "tally" | "zoho";
  archived_file_url: string;
  filename?: string;
  xml_content?: string;
  zoho_response?: Record<string, unknown>;
}

export function resolveApiUrl(path: string): string {
  if (path.startsWith("http://") || path.startsWith("https://")) {
    return path;
  }
  return `${API_BASE_URL}${path.startsWith("/") ? "" : "/"}${path}`;
}

export async function fetchDashboardSummary(params?: {
  clientId?: string;
  filingPeriod?: string;
}): Promise<DashboardSummaryResponse> {
  const qs = new URLSearchParams();
  if (params?.clientId) qs.set("client_id", params.clientId);
  if (params?.filingPeriod) qs.set("filing_period", params.filingPeriod);
  const query = qs.toString();
  const res = await fetch(
    `${API_BASE_URL}/api/dashboard/summary${query ? `?${query}` : ""}`
  );
  if (!res.ok) {
    throw new Error(`Failed to fetch dashboard summary (${res.status})`);
  }
  return res.json();
}

export async function fetchRequestDetail(
  requestId: string
): Promise<RequestDetailResponse> {
  const res = await fetch(`${API_BASE_URL}/api/requests/${requestId}`);
  if (!res.ok) {
    throw new Error(`Failed to fetch request detail (${res.status})`);
  }
  return res.json();
}

export async function revalidateAndApprove(
  requestId: string,
  payload: RevalidateApprovePayload
): Promise<{
  approved: boolean;
  status: string;
  promoted_aliases: number;
}> {
  const res = await fetch(
    `${API_BASE_URL}/api/requests/${requestId}/revalidate-and-approve`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }
  );
  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail;
    const err = new Error(detail?.message || detail || "Validation failed") as Error & {
      errors?: ErrorCodeItem[];
    };
    err.errors = detail?.errors || [];
    throw err;
  }
  return data;
}

export async function syncRequest(
  requestId: string,
  target: "tally" | "zoho"
): Promise<SyncResponse> {
  const res = await fetch(`${API_BASE_URL}/api/requests/${requestId}/sync`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target }),
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data?.detail || `Sync failed (${res.status})`);
  }
  return data;
}

export async function fetchClientLedgers(
  clientId: string
): Promise<{ client_id: string; ledgers: ClientLedger[] }> {
  const res = await fetch(`${API_BASE_URL}/api/clients/${clientId}/ledgers`);
  if (!res.ok) {
    throw new Error(`Failed to fetch client ledgers (${res.status})`);
  }
  return res.json();
}

export async function importClientLedgers(
  clientId: string,
  file: File
): Promise<{
  imported_count: number;
  updated_count: number;
  ledgers: ClientLedger[];
}> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(
    `${API_BASE_URL}/api/clients/${clientId}/ledgers/import`,
    {
      method: "POST",
      body: form,
    }
  );
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data?.detail || `Ledger import failed (${res.status})`);
  }
  return data;
}

export async function fetchDemoSamples(): Promise<{ samples: DemoSampleItem[] }> {
  const res = await fetch(`${API_BASE_URL}/api/demo/samples`);
  if (!res.ok) {
    throw new Error(`Failed to fetch demo samples (${res.status})`);
  }
  return res.json();
}

export async function simulateWhatsAppUpload(params: {
  clientId: string;
  filingPeriod: string;
  file?: File;
  sampleFilename?: string;
}): Promise<WhatsAppSimulateResponse> {
  const form = new FormData();
  form.append("client_id", params.clientId);
  form.append("filing_period", params.filingPeriod);
  if (params.file) {
    form.append("file", params.file);
  } else if (params.sampleFilename) {
    form.append("sample_filename", params.sampleFilename);
  }
  const res = await fetch(`${API_BASE_URL}/api/demo/whatsapp-upload`, {
    method: "POST",
    body: form,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data?.detail || `WhatsApp simulation failed (${res.status})`);
  }
  return data;
}
