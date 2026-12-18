import { useEffect, useState } from "react";
import {
  ArrowRight,
  Bot,
  CheckCircle2,
  Download,
  FileText,
  LockOpen,
  MessageSquare,
  Send,
  Sparkles,
  UploadCloud,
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
import { Select } from "@/components/ui/select";
import {
  type ClientSummary,
  type DemoSampleItem,
  type WhatsAppSimulateResponse,
  fetchDemoSamples,
  resolveApiUrl,
  simulateWhatsAppUpload,
} from "@/lib/api";

interface WhatsAppSimulatorProps {
  clients: ClientSummary[];
  onGoToBoard: () => void;
}

interface ChatMessage {
  id: string;
  sender: "bot" | "client";
  text: string;
  attachment?: string;
  timestamp: string;
  statusTag?: string;
}

export function WhatsAppSimulator({
  clients,
  onGoToBoard,
}: WhatsAppSimulatorProps) {
  const [selectedClientId, setSelectedClientId] = useState(
    clients[0]?.id || ""
  );
  const [filingPeriod, setFilingPeriod] = useState("2026-04");
  const [samples, setSamples] = useState<DemoSampleItem[]>([]);
  const [selectedSample, setSelectedSample] = useState("");
  const [customFile, setCustomFile] = useState<File | null>(null);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [latestResult, setLatestResult] =
    useState<WhatsAppSimulateResponse | null>(null);
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([
    {
      id: "init-1",
      sender: "bot",
      text: "Namaste Mehta Precision Tools Pvt Ltd, please reply here with your April 2026 (2026-04) bank statements and GST invoices.",
      timestamp: "10:00 AM IST",
    },
  ]);

  useEffect(() => {
    if (!selectedClientId && clients[0]?.id) {
      setSelectedClientId(clients[0].id);
    }
  }, [clients, selectedClientId]);

  useEffect(() => {
    fetchDemoSamples()
      .then((res) => {
        setSamples(res.samples);
        if (res.samples[0]?.filename) {
          setSelectedSample(res.samples[0].filename);
        }
      })
      .catch(() => {});
  }, []);

  async function handleSendWhatsApp(overrideSample?: string) {
    if (!selectedClientId) return;
    const sampleToUse = overrideSample || (customFile ? undefined : selectedSample);
    if (!customFile && !sampleToUse) return;

    const outgoingName = customFile ? customFile.name : sampleToUse!;
    setSending(true);
    setError(null);

    const nowTime = new Date().toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    setChatHistory((prev) => [
      ...prev,
      {
        id: `out-${Date.now()}`,
        sender: "client",
        text: "Sending compliance document for verification.",
        attachment: outgoingName,
        timestamp: nowTime,
      },
    ]);

    try {
      const resp = await simulateWhatsAppUpload({
        clientId: selectedClientId,
        filingPeriod,
        file: overrideSample ? undefined : customFile || undefined,
        sampleFilename: sampleToUse,
      });
      setLatestResult(resp);
      setCustomFile(null);

      const pRes = resp.pipeline_results?.[0];
      const botText =
        resp.status === "duplicate_ignored"
          ? "Ignored duplicate webhook delivery (provider_message_id already recorded)."
          : pRes?.bot_reply || resp.burst_ack || "Received and queued.";

      setChatHistory((prev) => [
        ...prev,
        {
          id: `in-${Date.now()}`,
          sender: "bot",
          text: botText,
          timestamp: nowTime,
          statusTag: pRes?.status || resp.status,
        },
      ]);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to simulate WhatsApp upload"
      );
    } finally {
      setSending(false);
    }
  }

  const activePipeline = latestResult?.pipeline_results?.[0];

  return (
    <div className="space-y-6">
      <div className="grid gap-6 lg:grid-cols-12">
        {/* Left: Realistic WhatsApp Mobile Chat & Upload */}
        <div className="space-y-4 lg:col-span-5">
          <Card className="overflow-hidden border-emerald-200">
            <div className="flex items-center justify-between bg-emerald-700 px-4 py-3 text-white">
              <div className="flex items-center gap-2.5">
                <div className="flex h-8 w-8 items-center justify-center rounded-full bg-emerald-600">
                  <MessageSquare className="h-4 w-4" />
                </div>
                <div>
                  <div className="text-sm font-semibold">
                    WhatsApp Cloud API · Client Chat
                  </div>
                  <div className="text-[11px] text-emerald-100">
                    +91 98200 11223 · Meta Webhook Live Simulator
                  </div>
                </div>
              </div>
              <Badge className="bg-emerald-900/60 text-emerald-100 border-emerald-500">
                24h Session Active
              </Badge>
            </div>

            <CardContent className="space-y-4 bg-[#efeae2] p-4">
              {/* Chat Messages */}
              <div className="max-h-72 space-y-2.5 overflow-y-auto pr-1">
                {chatHistory.map((m) => (
                  <div
                    key={m.id}
                    className={`flex ${
                      m.sender === "client" ? "justify-end" : "justify-start"
                    }`}
                  >
                    <div
                      className={`max-w-[85%] rounded-xl px-3 py-2 text-xs shadow-xs ${
                        m.sender === "client"
                          ? "bg-[#d9fdd3] text-slate-900"
                          : "bg-white text-slate-900"
                      }`}
                    >
                      {m.attachment && (
                        <div className="mb-1.5 flex items-center gap-1.5 rounded-md bg-black/5 px-2 py-1 font-mono text-[11px] font-medium">
                          <FileText className="h-3.5 w-3.5 text-emerald-700" />
                          {m.attachment}
                        </div>
                      )}
                      <p className="leading-relaxed">{m.text}</p>
                      <div className="mt-1 flex items-center justify-end gap-2 text-[10px] text-slate-500">
                        {m.statusTag && (
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono font-semibold text-slate-700">
                            {m.statusTag}
                          </span>
                        )}
                        <span>{m.timestamp}</span>
                      </div>
                    </div>
                  </div>
                ))}
              </div>

              {/* Controls */}
              <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-3.5">
                <div className="grid gap-2 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block text-[11px] font-medium text-slate-500">
                      Client Account
                    </label>
                    <Select
                      value={selectedClientId}
                      onChange={(e) => setSelectedClientId(e.target.value)}
                    >
                      {clients.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.name}
                        </option>
                      ))}
                    </Select>
                  </div>
                  <div>
                    <label className="mb-1 block text-[11px] font-medium text-slate-500">
                      Filing Period
                    </label>
                    <Select
                      value={filingPeriod}
                      onChange={(e) => setFilingPeriod(e.target.value)}
                    >
                      <option value="2026-04">2026-04</option>
                      <option value="2026-05">2026-05</option>
                    </Select>
                  </div>
                </div>

                <div>
                  <label className="mb-1 block text-[11px] font-medium text-slate-500">
                    Pick Demo PDF / Image OR Upload Any File From Computer
                  </label>
                  <Select
                    value={customFile ? "" : selectedSample}
                    onChange={(e) => {
                      setCustomFile(null);
                      setSelectedSample(e.target.value);
                    }}
                  >
                    {samples.map((s) => (
                      <option key={s.filename} value={s.filename}>
                        {s.filename}
                      </option>
                    ))}
                  </Select>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100">
                    <UploadCloud className="h-3.5 w-3.5" />
                    {customFile ? customFile.name : "Choose Local PDF/PNG"}
                    <input
                      type="file"
                      accept=".pdf,.png,.jpg,.jpeg"
                      className="hidden"
                      onChange={(e) => {
                        const f = e.target.files?.[0] || null;
                        setCustomFile(f);
                      }}
                    />
                  </label>

                  <Button
                    variant="success"
                    disabled={sending}
                    onClick={() => handleSendWhatsApp()}
                  >
                    <Send className="h-3.5 w-3.5" />
                    {sending ? "Running 8-Node Agent..." : "Send via WhatsApp"}
                  </Button>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Ready-to-Download Sample PDFs */}
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="text-sm">
                Ready Demo PDFs (demo_samples/)
              </CardTitle>
              <CardDescription>
                Download locally to upload manually or click Send directly
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-2">
              {samples.map((s) => (
                <div
                  key={s.filename}
                  className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 p-2.5 text-xs"
                >
                  <div className="min-w-0">
                    <div className="truncate font-semibold text-slate-900">
                      {s.title}
                    </div>
                    <div className="truncate text-[11px] text-slate-500">
                      {s.highlight}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    <a
                      href={resolveApiUrl(s.download_url)}
                      className="inline-flex h-7 items-center gap-1 rounded border border-slate-200 px-2 text-[11px] font-medium text-slate-700 hover:bg-slate-50"
                    >
                      <Download className="h-3 w-3" /> PDF
                    </a>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={sending}
                      onClick={() => {
                        setCustomFile(null);
                        setSelectedSample(s.filename);
                        handleSendWhatsApp(s.filename);
                      }}
                    >
                      Send
                    </Button>
                  </div>
                </div>
              ))}
            </CardContent>
          </Card>
        </div>

        {/* Right: Live Webhook Payload & 8-Node LangGraph Trace */}
        <div className="space-y-4 lg:col-span-7">
          {error && (
            <Alert variant="destructive">
              <div className="font-medium">{error}</div>
            </Alert>
          )}

          <Card>
            <CardHeader className="flex flex-row items-center justify-between">
              <div>
                <CardTitle className="flex items-center gap-2">
                  <Sparkles className="h-4 w-4 text-emerald-600" />
                  Live 8-Node LangGraph Execution & Provenance
                </CardTitle>
                <CardDescription>
                  Proof of Meta WhatsApp webhook receipt, PDF decryption, and deterministic validation
                </CardDescription>
              </div>
              {latestResult && (
                <Button size="sm" onClick={onGoToBoard}>
                  View on Traffic-Light Board <ArrowRight className="h-3.5 w-3.5" />
                </Button>
              )}
            </CardHeader>

            <CardContent className="space-y-4">
              {!latestResult ? (
                <div className="rounded-xl border border-dashed border-slate-200 bg-slate-50 p-10 text-center text-sm text-slate-500">
                  Select a sample document on the left (such as{" "}
                  <strong>01_hdfc_bank_statement_LOCKED_AAACM4412R.pdf</strong>) and click{" "}
                  <strong>Send via WhatsApp</strong> to watch the real Meta webhook payload and 8-node agent trace execute live.
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50/60 p-3 text-xs">
                    <Badge variant="success">
                      <MessageSquare className="h-3 w-3" /> WhatsApp Webhook 200 OK
                    </Badge>
                    <span className="font-mono text-slate-700">
                      {latestResult.provider_message_id}
                    </span>
                    <span className="text-slate-500">·</span>
                    <span className="font-mono text-slate-700">
                      From: {latestResult.from_phone}
                    </span>
                    {activePipeline?.is_pdf_unlocked && (
                      <Badge variant="info">
                        <LockOpen className="h-3 w-3" /> PDF Unlocked
                      </Badge>
                    )}
                    {activePipeline?.status && (
                      <Badge
                        variant={
                          activePipeline.status === "VERIFIED"
                            ? "success"
                            : activePipeline.status === "NEEDS_REVIEW"
                            ? "warning"
                            : "outline"
                        }
                      >
                        Routed: {activePipeline.status}
                      </Badge>
                    )}
                  </div>

                  {/* Step-by-Step Node Trace */}
                  {activePipeline && (
                    <div className="space-y-2">
                      <div className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                        LangGraph Node Trace ({activePipeline.audit_events.length} steps)
                      </div>
                      <div className="space-y-1.5">
                        {activePipeline.audit_events.map((ev, i) => (
                          <div
                            key={`${ev.action}-${i}`}
                            className="flex items-start justify-between gap-3 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs"
                          >
                            <div className="flex items-center gap-2">
                              <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
                              <span className="font-mono font-semibold text-slate-900">
                                {ev.action}
                              </span>
                              <span className="text-slate-400">({ev.actor})</span>
                            </div>
                            <span className="max-w-sm truncate font-mono text-[11px] text-slate-500">
                              {JSON.stringify(ev.details)}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Child Split Invoices (if bundled PDF was split in Node 3) */}
                  {activePipeline && activePipeline.child_requests.length > 0 && (
                    <Alert variant="warning" className="space-y-1.5">
                      <div className="flex items-center gap-1.5 font-semibold">
                        <Bot className="h-4 w-4" /> Node 3 Split Bundled PDF into{" "}
                        {activePipeline.child_requests.length} Child Invoices
                      </div>
                      <ul className="space-y-1 font-mono text-xs">
                        {activePipeline.child_requests.map((c) => (
                          <li key={c.request_id}>
                            • Child {c.request_id.slice(0, 8)}… → {c.doc_type} →{" "}
                            <strong>{c.status}</strong>
                          </li>
                        ))}
                      </ul>
                    </Alert>
                  )}

                  {/* Meta Cloud API Webhook JSON */}
                  <div>
                    <div className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">
                      Ingested Meta Cloud API Webhook Payload
                    </div>
                    <pre className="max-h-60 overflow-auto rounded-lg bg-slate-950 p-3 font-mono text-[11px] text-emerald-300">
                      {JSON.stringify(latestResult.webhook_payload, null, 2)}
                    </pre>
                  </div>
                </>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
