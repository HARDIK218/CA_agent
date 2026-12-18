import { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Download,
  ExternalLink,
  FileWarning,
  MessageSquare,
  PhoneCall,
  RefreshCw,
  Send,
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
import { Progress } from "@/components/ui/progress";
import { Select } from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  type DashboardSummaryResponse,
  type RequestRowSummary,
  syncRequest,
} from "@/lib/api";

interface TrafficLightOverviewProps {
  summary: DashboardSummaryResponse;
  selectedClientId: string;
  selectedPeriod: string;
  onClientFilterChange: (clientId: string) => void;
  onPeriodFilterChange: (period: string) => void;
  onOpenReview: (requestId: string) => void;
  onRefresh: () => void;
}

type TrafficFilter = "ALL" | "GREEN" | "YELLOW" | "RED" | "PENDING";

function renderTrafficBadge(row: RequestRowSummary) {
  if (row.status === "VERIFIED") {
    return (
      <Badge variant="success">
        <CheckCircle2 className="h-3 w-3" /> VERIFIED
      </Badge>
    );
  }
  if (row.status === "SYNCED") {
    return (
      <Badge variant="info">
        <CheckCircle2 className="h-3 w-3" /> SYNCED (DRAFT)
      </Badge>
    );
  }
  if (row.status === "NEEDS_REVIEW") {
    return (
      <Badge variant="warning">
        <AlertTriangle className="h-3 w-3" /> NEEDS REVIEW
      </Badge>
    );
  }
  if (row.status === "ESCALATED") {
    return (
      <Badge variant="destructive">
        <PhoneCall className="h-3 w-3" /> ESCALATED
      </Badge>
    );
  }
  return (
    <Badge variant="outline">
      <Clock className="h-3 w-3" /> {row.status}
    </Badge>
  );
}

function triggerBrowserXmlDownload(filename: string, xmlContent: string) {
  const blob = new Blob([xmlContent], { type: "application/xml;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export function TrafficLightOverview({
  summary,
  selectedClientId,
  selectedPeriod,
  onClientFilterChange,
  onPeriodFilterChange,
  onOpenReview,
  onRefresh,
}: TrafficLightOverviewProps) {
  const [trafficFilter, setTrafficFilter] = useState<TrafficFilter>("ALL");
  const [syncingId, setSyncingId] = useState<string | null>(null);
  const [syncMessage, setSyncMessage] = useState<{
    kind: "success" | "destructive";
    text: string;
  } | null>(null);

  const greenCount =
    (summary.totals.VERIFIED || 0) + (summary.totals.SYNCED || 0);
  const yellowCount = summary.totals.NEEDS_REVIEW || 0;
  const redCount = summary.totals.ESCALATED || 0;
  const totalCount = summary.totals.total || 0;

  const filteredRequests = summary.requests.filter((row) => {
    if (trafficFilter === "GREEN") {
      return row.status === "VERIFIED" || row.status === "SYNCED";
    }
    if (trafficFilter === "YELLOW") return row.status === "NEEDS_REVIEW";
    if (trafficFilter === "RED") return row.status === "ESCALATED";
    if (trafficFilter === "PENDING") {
      return row.status === "PENDING" || row.status === "RECEIVED";
    }
    return true;
  });

  async function handleSync(row: RequestRowSummary, target: "tally" | "zoho") {
    setSyncingId(row.id);
    setSyncMessage(null);
    try {
      const resp = await syncRequest(row.id, target);
      if (target === "tally" && resp.xml_content) {
        const fname =
          resp.filename || `${row.filing_period}_${row.client_name}_TallyDraft.xml`;
        triggerBrowserXmlDownload(fname, resp.xml_content);
        setSyncMessage({
          kind: "success",
          text: `Downloaded TallyPrime Draft XML (${fname}) and archived PDF at ${resp.archived_file_url}.`,
        });
      } else {
        setSyncMessage({
          kind: "success",
          text: `Pushed draft entry to Zoho Books and archived PDF at ${resp.archived_file_url}.`,
        });
      }
      onRefresh();
    } catch (err) {
      setSyncMessage({
        kind: "destructive",
        text: err instanceof Error ? err.message : "Sync failed",
      });
    } finally {
      setSyncingId(null);
    }
  }

  return (
    <div className="space-y-6">
      {/* Filter Bar */}
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-4 pt-5">
          <div className="flex flex-wrap items-center gap-3">
            <div className="w-60">
              <label className="mb-1 block text-xs font-medium text-slate-500">
                Client
              </label>
              <Select
                value={selectedClientId}
                onChange={(e) => onClientFilterChange(e.target.value)}
              >
                <option value="">All Clients</option>
                {summary.clients.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </Select>
            </div>
            <div className="w-44">
              <label className="mb-1 block text-xs font-medium text-slate-500">
                Filing Period
              </label>
              <Select
                value={selectedPeriod}
                onChange={(e) => onPeriodFilterChange(e.target.value)}
              >
                <option value="">All Periods</option>
                {summary.filing_periods.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </Select>
            </div>
          </div>

          <Button variant="outline" size="sm" onClick={onRefresh}>
            <RefreshCw className="h-3.5 w-3.5" /> Refresh Board
          </Button>
        </CardContent>
      </Card>

      {/* Summary KPI Cards */}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <CardHeader className="pb-2">
            <CardDescription>Total Compliance Docs</CardDescription>
            <CardTitle className="text-3xl font-bold">{totalCount}</CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-xs text-slate-500">
              {summary.totals.completion_percent || 0}% ready/synced
            </p>
          </CardContent>
        </Card>

        <Card className="border-emerald-200 bg-emerald-50/30">
          <CardHeader className="pb-2">
            <CardDescription className="text-emerald-700">
              Green — Verified & Synced
            </CardDescription>
            <CardTitle className="text-3xl font-bold text-emerald-700">
              {greenCount}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-xs text-emerald-700">
              {summary.totals.VERIFIED || 0} ready for draft sync ·{" "}
              {summary.totals.SYNCED || 0} synced
            </p>
          </CardContent>
        </Card>

        <Card className="border-amber-200 bg-amber-50/30">
          <CardHeader className="pb-2">
            <CardDescription className="text-amber-800">
              Yellow — Needs Review
            </CardDescription>
            <CardTitle className="text-3xl font-bold text-amber-700">
              {yellowCount}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-xs text-amber-700">
              Math, GST, or new-vendor suspense exceptions
            </p>
          </CardContent>
        </Card>

        <Card className="border-rose-200 bg-rose-50/30">
          <CardHeader className="pb-2">
            <CardDescription className="text-rose-700">
              Red — Escalated (Day 10)
            </CardDescription>
            <CardTitle className="text-3xl font-bold text-rose-700">
              {redCount}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-xs text-rose-700">
              Automated chase stopped · human call required
            </p>
          </CardContent>
        </Card>
      </div>

      {/* Per-Client Completion Progress */}
      {summary.clients.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>Client Filing Readiness</CardTitle>
            <CardDescription>
              Progress across verified and draft-synced documents per client
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {summary.clients.map((client) => (
              <div key={client.id} className="space-y-1.5">
                <div className="flex items-center justify-between text-sm">
                  <div className="font-medium text-slate-900">
                    {client.name}{" "}
                    {client.gstin && (
                      <span className="ml-2 font-mono text-xs text-slate-500">
                        {client.gstin}
                      </span>
                    )}
                  </div>
                  <div className="text-xs text-slate-600">
                    {client.progress_percent}% ({client.total_requests} docs)
                  </div>
                </div>
                <Progress value={client.progress_percent} />
              </div>
            ))}
          </CardContent>
        </Card>
      )}

      {syncMessage && (
        <Alert variant={syncMessage.kind}>
          <div className="font-medium">{syncMessage.text}</div>
        </Alert>
      )}

      {/* Traffic-Light Request Queue */}
      <Card>
        <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <CardTitle>Maker-Checker Queue</CardTitle>
            <CardDescription>
              Inspect exceptions side-by-side or trigger one-click draft sync
            </CardDescription>
          </div>
          <TabsList>
            <TabsTrigger
              active={trafficFilter === "ALL"}
              onClick={() => setTrafficFilter("ALL")}
            >
              All ({totalCount})
            </TabsTrigger>
            <TabsTrigger
              active={trafficFilter === "GREEN"}
              onClick={() => setTrafficFilter("GREEN")}
            >
              Green ({greenCount})
            </TabsTrigger>
            <TabsTrigger
              active={trafficFilter === "YELLOW"}
              onClick={() => setTrafficFilter("YELLOW")}
            >
              Yellow ({yellowCount})
            </TabsTrigger>
            <TabsTrigger
              active={trafficFilter === "RED"}
              onClick={() => setTrafficFilter("RED")}
            >
              Red ({redCount})
            </TabsTrigger>
            <TabsTrigger
              active={trafficFilter === "PENDING"}
              onClick={() => setTrafficFilter("PENDING")}
            >
              Pending
            </TabsTrigger>
          </TabsList>
        </CardHeader>

        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Client</TableHead>
                <TableHead>Period</TableHead>
                <TableHead>Document Type</TableHead>
                <TableHead>Due Date</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Details</TableHead>
                <TableHead className="text-right">Action</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredRequests.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={7}
                    className="py-8 text-center text-slate-500"
                  >
                    No document requests match the selected filters.
                  </TableCell>
                </TableRow>
              ) : (
                filteredRequests.map((row) => (
                  <TableRow key={row.id}>
                    <TableCell className="font-medium">{row.client_name}</TableCell>
                    <TableCell className="font-mono text-xs">
                      {row.filing_period}
                    </TableCell>
                    <TableCell>{row.doc_type}</TableCell>
                    <TableCell className="font-mono text-xs">
                      {row.internal_due_date}
                    </TableCell>
                    <TableCell>{renderTrafficBadge(row)}</TableCell>
                    <TableCell>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {row.source_channel === "whatsapp" && (
                          <Badge
                            variant="success"
                            title={row.provider_message_id || "WhatsApp Webhook"}
                          >
                            <MessageSquare className="h-3 w-3" /> via WhatsApp
                          </Badge>
                        )}
                        {row.error_codes.length > 0 && (
                          <Badge variant="warning">
                            <FileWarning className="h-3 w-3" />
                            {row.error_codes.length} issue(s)
                          </Badge>
                        )}
                        {row.has_new_vendor && (
                          <Badge variant="warning">New Vendor Suspense</Badge>
                        )}
                        {row.status === "ESCALATED" && (
                          <span className="text-xs text-rose-700">
                            {row.reminder_count} reminders sent — call client
                          </span>
                        )}
                        {row.archived_file_url && (
                          <span className="inline-flex items-center gap-1 text-xs text-slate-500">
                            <ExternalLink className="h-3 w-3" /> Archived
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="text-right">
                      <div className="flex justify-end gap-2">
                        {row.status === "NEEDS_REVIEW" && (
                          <Button
                            size="sm"
                            variant="warning"
                            onClick={() => onOpenReview(row.id)}
                          >
                            Review & Fix
                          </Button>
                        )}
                        {(row.status === "VERIFIED" || row.status === "SYNCED") && (
                          <>
                            <Button
                              size="sm"
                              variant="success"
                              disabled={syncingId === row.id}
                              onClick={() => handleSync(row, "tally")}
                            >
                              <Download className="h-3.5 w-3.5" />
                              {syncingId === row.id
                                ? "Syncing..."
                                : "Tally Draft XML"}
                            </Button>
                            <Button
                              size="sm"
                              variant="outline"
                              disabled={syncingId === row.id}
                              onClick={() => handleSync(row, "zoho")}
                            >
                              <Send className="h-3.5 w-3.5" /> Zoho Draft
                            </Button>
                          </>
                        )}
                      </div>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
