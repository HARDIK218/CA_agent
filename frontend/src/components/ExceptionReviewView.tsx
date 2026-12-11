import { useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Code2,
  ExternalLink,
  Plus,
  Table2,
} from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Dialog, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  type ClientLedger,
  type ErrorCodeItem,
  type QuickCreateLedgerInput,
  type RequestDetailResponse,
  fetchRequestDetail,
  resolveApiUrl,
  revalidateAndApprove,
} from "@/lib/api";

interface ExceptionReviewViewProps {
  requestId: string;
  onBack: () => void;
  onApproved: () => void;
}

export function ExceptionReviewView({
  requestId,
  onBack,
  onApproved,
}: ExceptionReviewViewProps) {
  const [detail, setDetail] = useState<RequestDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [canonicalPayload, setCanonicalPayload] = useState<Record<string, unknown>>({});
  const [rawJsonMode, setRawJsonMode] = useState(false);
  const [rawJsonText, setRawJsonText] = useState("");
  const [errors, setErrors] = useState<ErrorCodeItem[]>([]);
  const [ledgers, setLedgers] = useState<ClientLedger[]>([]);
  const [ledgerAssignments, setLedgerAssignments] = useState<Record<string, string>>({});
  const [pendingNewLedgers, setPendingNewLedgers] = useState<QuickCreateLedgerInput[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [feedback, setFeedback] = useState<{
    kind: "success" | "destructive";
    text: string;
  } | null>(null);

  // Quick-Create Ledger modal state
  const [ledgerModalOpen, setLedgerModalOpen] = useState(false);
  const [newLedgerName, setNewLedgerName] = useState("");
  const [newLedgerGroup, setNewLedgerGroup] = useState("Sundry Creditors");
  const [newLedgerGstin, setNewLedgerGstin] = useState("");
  const [assignTargetKey, setAssignTargetKey] = useState("default");

  useEffect(() => {
    let active = true;
    async function load() {
      setLoading(true);
      try {
        const resp = await fetchRequestDetail(requestId);
        if (!active) return;
        setDetail(resp);
        setCanonicalPayload(resp.request.canonical_payload || {});
        setRawJsonText(JSON.stringify(resp.request.canonical_payload || {}, null, 2));
        setErrors(resp.error_codes || []);
        setLedgers(resp.client_ledgers || []);

        const initialAssign: Record<string, string> = {};
        resp.extracted_transactions.forEach((t, idx) => {
          if (t.mapped_ledger_id) {
            initialAssign[`row_${idx}`] = t.mapped_ledger_id;
            if (idx === 0) initialAssign.default = t.mapped_ledger_id;
          }
        });
        setLedgerAssignments(initialAssign);
      } catch (err) {
        if (!active) return;
        setFeedback({
          kind: "destructive",
          text: err instanceof Error ? err.message : "Failed to load request",
        });
      } finally {
        if (active) setLoading(false);
      }
    }
    load();
    return () => {
      active = false;
    };
  }, [requestId]);

  if (loading || !detail) {
    return (
      <Card>
        <CardContent className="py-12 text-center text-slate-500">
          Loading document review workspace...
        </CardContent>
      </Card>
    );
  }

  const failingRowIndices = new Set<number>(
    errors
      .map((e) => e.row_index)
      .filter((idx): idx is number => typeof idx === "number")
  );

  const isBankStatement = detail.request.doc_type === "BANK_STATEMENT";
  const bankTxns = Array.isArray(canonicalPayload.transactions)
    ? (canonicalPayload.transactions as Record<string, unknown>[])
    : [];

  function updateBankTxnField(rowIdx: number, field: string, value: string) {
    const nextTxns = bankTxns.map((row, idx) =>
      idx === rowIdx ? { ...row, [field]: value } : row
    );
    const nextPayload = { ...canonicalPayload, transactions: nextTxns };
    setCanonicalPayload(nextPayload);
    setRawJsonText(JSON.stringify(nextPayload, null, 2));
  }

  function updateTopField(field: string, value: string) {
    const nextPayload = { ...canonicalPayload, [field]: value };
    setCanonicalPayload(nextPayload);
    setRawJsonText(JSON.stringify(nextPayload, null, 2));
  }

  function handleToggleJsonMode() {
    if (rawJsonMode) {
      try {
        const parsed = JSON.parse(rawJsonText) as Record<string, unknown>;
        setCanonicalPayload(parsed);
        setFeedback(null);
      } catch {
        setFeedback({
          kind: "destructive",
          text: "Invalid JSON syntax. Fix JSON before switching back to table view.",
        });
        return;
      }
    } else {
      setRawJsonText(JSON.stringify(canonicalPayload, null, 2));
    }
    setRawJsonMode(!rawJsonMode);
  }

  function handleQuickCreateLedger() {
    if (!newLedgerName.trim()) return;
    const tempId = `pending:${newLedgerName.trim()}`;
    const created: QuickCreateLedgerInput = {
      ledger_name: newLedgerName.trim(),
      ledger_group: newLedgerGroup.trim() || "Sundry Creditors",
      gstin: newLedgerGstin.trim().toUpperCase() || null,
      assign_to_txn_id: assignTargetKey,
    };
    setPendingNewLedgers((prev) => [...prev, created]);
    setLedgers((prev) => [
      ...prev,
      {
        id: tempId,
        ledger_name: created.ledger_name,
        ledger_group: created.ledger_group,
        gstin: created.gstin || null,
      },
    ]);
    setLedgerAssignments((prev) => ({
      ...prev,
      [assignTargetKey]: tempId,
    }));
    setNewLedgerName("");
    setNewLedgerGstin("");
    setLedgerModalOpen(false);
  }

  async function handleRevalidateAndApprove() {
    setSubmitting(true);
    setFeedback(null);
    let payloadToSend = canonicalPayload;
    if (rawJsonMode) {
      try {
        payloadToSend = JSON.parse(rawJsonText) as Record<string, unknown>;
      } catch {
        setFeedback({
          kind: "destructive",
          text: "Cannot submit invalid JSON.",
        });
        setSubmitting(false);
        return;
      }
    }

    // Filter out temp `pending:...` IDs from ledger_assignments since `new_ledgers` carries assign_to_txn_id
    const cleanAssignments: Record<string, string> = {};
    for (const [k, v] of Object.entries(ledgerAssignments)) {
      if (v && !v.startsWith("pending:")) {
        cleanAssignments[k] = v;
      }
    }

    try {
      const resp = await revalidateAndApprove(requestId, {
        canonical_payload: payloadToSend,
        ledger_assignments: cleanAssignments,
        new_ledgers: pendingNewLedgers,
      });
      setErrors([]);
      setFeedback({
        kind: "success",
        text: `Approved (${resp.status}). Promoted ${resp.promoted_aliases} learned column aliases.`,
      });
      setTimeout(() => onApproved(), 700);
    } catch (err) {
      const typed = err as Error & { errors?: ErrorCodeItem[] };
      if (typed.errors && typed.errors.length > 0) {
        setErrors(typed.errors);
      }
      setFeedback({
        kind: "destructive",
        text: typed.message || "Re-validation failed",
      });
    } finally {
      setSubmitting(false);
    }
  }

  const pdfUrl = resolveApiUrl(detail.pdf_preview_url);
  const needsNewVendor = detail.extracted_transactions.some((t) => t.is_new_vendor);

  return (
    <div className="space-y-4">
      {/* Header Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <Button variant="outline" size="sm" onClick={onBack}>
            <ArrowLeft className="h-4 w-4" /> Back to Board
          </Button>
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              {detail.request.client_name} · {detail.request.doc_type}
            </h2>
            <p className="text-xs text-slate-500">
              Period {detail.request.filing_period} · Request ID {detail.request.id}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={handleToggleJsonMode}>
            {rawJsonMode ? (
              <>
                <Table2 className="h-3.5 w-3.5" /> Table View
              </>
            ) : (
              <>
                <Code2 className="h-3.5 w-3.5" /> Edit Raw JSON
              </>
            )}
          </Button>
          <Button
            variant="success"
            disabled={submitting}
            onClick={handleRevalidateAndApprove}
          >
            <CheckCircle2 className="h-4 w-4" />
            {submitting ? "Validating..." : "Re-Run Math Check & Approve"}
          </Button>
        </div>
      </div>

      {feedback && (
        <Alert variant={feedback.kind}>
          <div className="font-medium">{feedback.text}</div>
        </Alert>
      )}

      {/* Side-by-Side Workspace */}
      <div className="grid gap-5 lg:grid-cols-12">
        {/* Left Pane: Embedded PDF Viewer */}
        <Card className="lg:col-span-5">
          <CardHeader className="flex flex-row items-center justify-between pb-3">
            <div>
              <CardTitle>Original Source Document</CardTitle>
              <CardDescription>Verify extracted fields against source PDF</CardDescription>
            </div>
            <a
              href={pdfUrl}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-xs font-medium text-sky-700 hover:underline"
            >
              Open / Download <ExternalLink className="h-3 w-3" />
            </a>
          </CardHeader>
          <CardContent>
            <iframe
              src={pdfUrl}
              title="Source PDF Preview"
              className="h-[640px] w-full rounded-lg border border-slate-200 bg-slate-100"
            />
          </CardContent>
        </Card>

        {/* Right Pane: Errors + Editable Canonical Data + Ledger Mapping */}
        <div className="space-y-4 lg:col-span-7">
          {/* Structured Error Alerts */}
          {errors.length > 0 && (
            <Alert variant="destructive" className="space-y-2">
              <div className="flex items-center gap-2 font-semibold">
                <AlertTriangle className="h-4 w-4" />
                {errors.length} Deterministic Validation Error(s)
              </div>
              <ul className="space-y-1 text-xs">
                {errors.map((err, i) => (
                  <li key={`${err.code}-${i}`} className="font-mono">
                    <strong>[{err.code}]</strong>
                    {err.row_index !== null && err.row_index !== undefined
                      ? ` Row ${err.row_index}: `
                      : " "}
                    {err.message}
                  </li>
                ))}
              </ul>
            </Alert>
          )}

          {/* New Vendor Ledger Assignment Card */}
          <Card className={needsNewVendor ? "border-amber-300 bg-amber-50/30" : ""}>
            <CardHeader className="flex flex-row items-center justify-between pb-3">
              <div>
                <CardTitle className="flex items-center gap-2">
                  Vendor / Party Ledger Assignment
                  {needsNewVendor && <Badge variant="warning">Suspense / New Vendor</Badge>}
                </CardTitle>
                <CardDescription>
                  Map counterparty to an exact Tally/Zoho ledger before draft sync
                </CardDescription>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  setAssignTargetKey("default");
                  setNewLedgerName(
                    String(canonicalPayload.vendor_name || canonicalPayload.merchant_name || "")
                  );
                  setNewLedgerGstin(String(canonicalPayload.vendor_gstin || ""));
                  setLedgerModalOpen(true);
                }}
              >
                <Plus className="h-3.5 w-3.5" /> Quick-Create Ledger
              </Button>
            </CardHeader>
            <CardContent>
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">
                    Assign New Vendor Ledger
                  </label>
                  <Select
                    value={ledgerAssignments.default || ""}
                    onChange={(e) =>
                      setLedgerAssignments((prev) => ({
                        ...prev,
                        default: e.target.value,
                        row_0: e.target.value,
                      }))
                    }
                  >
                    <option value="">-- Select Client Ledger --</option>
                    {ledgers.map((l) => (
                      <option key={l.id} value={l.id}>
                        {l.ledger_name} ({l.ledger_group}
                        {l.gstin ? ` · ${l.gstin}` : ""})
                      </option>
                    ))}
                  </Select>
                </div>
                <div className="text-xs text-slate-600 flex flex-col justify-end pb-1">
                  <span>
                    Extracted Party:{" "}
                    <strong>
                      {String(
                        canonicalPayload.vendor_name ||
                          canonicalPayload.merchant_name ||
                          canonicalPayload.bank_name ||
                          "—"
                      )}
                    </strong>
                  </span>
                  {Boolean(canonicalPayload.vendor_gstin) && (
                    <span className="font-mono">
                      GSTIN: {String(canonicalPayload.vendor_gstin)}
                    </span>
                  )}
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Editable Data Card */}
          <Card>
            <CardHeader>
              <CardTitle>
                {rawJsonMode ? "Canonical JSON Editor" : "Editable Canonical Fields"}
              </CardTitle>
              <CardDescription>
                Highlighted rows indicate exact deterministic math mismatches
              </CardDescription>
            </CardHeader>
            <CardContent>
              {rawJsonMode ? (
                <textarea
                  value={rawJsonText}
                  onChange={(e) => setRawJsonText(e.target.value)}
                  className="h-[420px] w-full rounded-md border border-slate-300 bg-slate-950 p-3 font-mono text-xs text-emerald-300 focus:outline-none focus:ring-2 focus:ring-slate-400"
                />
              ) : isBankStatement ? (
                <div className="space-y-4">
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label className="mb-1 block text-xs font-medium text-slate-500">
                        Opening Balance
                      </label>
                      <Input
                        value={String(canonicalPayload.opening_balance ?? "")}
                        onChange={(e) =>
                          updateTopField("opening_balance", e.target.value)
                        }
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-xs font-medium text-slate-500">
                        Closing Balance
                      </label>
                      <Input
                        value={String(canonicalPayload.closing_balance ?? "")}
                        onChange={(e) =>
                          updateTopField("closing_balance", e.target.value)
                        }
                      />
                    </div>
                  </div>

                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>#</TableHead>
                        <TableHead>Date</TableHead>
                        <TableHead>Description</TableHead>
                        <TableHead>Debit</TableHead>
                        <TableHead>Credit</TableHead>
                        <TableHead>Balance</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {bankTxns.map((row, idx) => {
                        const rIdx = Number(row.row_index ?? idx);
                        const isFailing = failingRowIndices.has(rIdx);
                        return (
                          <TableRow
                            key={rIdx}
                            className={
                              isFailing
                                ? "bg-rose-50 hover:bg-rose-100/80"
                                : undefined
                            }
                          >
                            <TableCell className="font-mono text-xs font-semibold">
                              {rIdx}
                              {isFailing && (
                                <Badge variant="destructive" className="ml-1">
                                  ERR
                                </Badge>
                              )}
                            </TableCell>
                            <TableCell>
                              <Input
                                value={String(row.txn_date ?? "")}
                                onChange={(e) =>
                                  updateBankTxnField(idx, "txn_date", e.target.value)
                                }
                                className="w-28 font-mono text-xs"
                              />
                            </TableCell>
                            <TableCell>
                              <Input
                                value={String(row.description ?? "")}
                                onChange={(e) =>
                                  updateBankTxnField(idx, "description", e.target.value)
                                }
                                className="min-w-40 text-xs"
                              />
                            </TableCell>
                            <TableCell>
                              <Input
                                value={String(row.debit ?? "0.00")}
                                onChange={(e) =>
                                  updateBankTxnField(idx, "debit", e.target.value)
                                }
                                className="w-24 font-mono text-xs"
                              />
                            </TableCell>
                            <TableCell>
                              <Input
                                value={String(row.credit ?? "0.00")}
                                onChange={(e) =>
                                  updateBankTxnField(idx, "credit", e.target.value)
                                }
                                className="w-24 font-mono text-xs"
                              />
                            </TableCell>
                            <TableCell>
                              <Input
                                value={String(row.balance ?? "0.00")}
                                onChange={(e) =>
                                  updateBankTxnField(idx, "balance", e.target.value)
                                }
                                className={
                                  isFailing
                                    ? "w-28 border-rose-400 bg-white font-mono text-xs ring-1 ring-rose-300"
                                    : "w-28 font-mono text-xs"
                                }
                              />
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                </div>
              ) : (
                <div className="grid gap-3 sm:grid-cols-2">
                  {[
                    ["invoice_no", "Invoice No"],
                    ["invoice_date", "Invoice Date"],
                    ["vendor_name", "Vendor Name"],
                    ["vendor_gstin", "Vendor GSTIN"],
                    ["taxable_value", "Taxable Value"],
                    ["cgst_amount", "CGST"],
                    ["sgst_amount", "SGST"],
                    ["igst_amount", "IGST"],
                    ["round_off", "Round Off"],
                    ["grand_total", "Grand Total"],
                  ].map(([fieldKey, label]) => (
                    <div key={fieldKey}>
                      <label className="mb-1 block text-xs font-medium text-slate-500">
                        {label}
                      </label>
                      <Input
                        value={String(canonicalPayload[fieldKey] ?? "")}
                        onChange={(e) => updateTopField(fieldKey, e.target.value)}
                        className="font-mono text-xs"
                      />
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>

      {/* Quick-Create Ledger Dialog */}
      <Dialog open={ledgerModalOpen} onOpenChange={setLedgerModalOpen}>
        <DialogHeader>
          <DialogTitle>Quick-Create Client Ledger</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div>
            <label className="mb-1 block text-xs font-medium text-slate-600">
              Exact Tally / Zoho Ledger Name
            </label>
            <Input
              value={newLedgerName}
              onChange={(e) => setNewLedgerName(e.target.value)}
              placeholder="e.g. Kaveri Cloud Tech Pvt Ltd"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-slate-600">
              Ledger Group
            </label>
            <Select
              value={newLedgerGroup}
              onChange={(e) => setNewLedgerGroup(e.target.value)}
            >
              <option value="Sundry Creditors">Sundry Creditors</option>
              <option value="Sundry Debtors">Sundry Debtors</option>
              <option value="Indirect Expenses">Indirect Expenses</option>
              <option value="Direct Expenses">Direct Expenses</option>
              <option value="Duties & Taxes">Duties & Taxes</option>
              <option value="Bank Accounts">Bank Accounts</option>
            </Select>
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-slate-600">
              GSTIN (Optional)
            </label>
            <Input
              value={newLedgerGstin}
              onChange={(e) => setNewLedgerGstin(e.target.value)}
              placeholder="15-character GSTIN"
            />
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button
              variant="outline"
              onClick={() => setLedgerModalOpen(false)}
            >
              Cancel
            </Button>
            <Button onClick={handleQuickCreateLedger}>Create & Assign</Button>
          </div>
        </div>
      </Dialog>
    </div>
  );
}
