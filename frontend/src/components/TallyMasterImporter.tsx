import { useEffect, useState } from "react";
import { FileSpreadsheet, UploadCloud } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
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
  type ClientSummary,
  fetchClientLedgers,
  importClientLedgers,
} from "@/lib/api";

interface TallyMasterImporterProps {
  clients: ClientSummary[];
}

export function TallyMasterImporter({ clients }: TallyMasterImporterProps) {
  const [selectedClientId, setSelectedClientId] = useState<string>(
    clients[0]?.id || ""
  );
  const [ledgers, setLedgers] = useState<ClientLedger[]>([]);
  const [dragActive, setDragActive] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [statusMsg, setStatusMsg] = useState<{
    kind: "success" | "destructive";
    text: string;
  } | null>(null);

  useEffect(() => {
    if (!selectedClientId && clients[0]?.id) {
      setSelectedClientId(clients[0].id);
    }
  }, [clients, selectedClientId]);

  useEffect(() => {
    if (!selectedClientId) return;
    let active = true;
    fetchClientLedgers(selectedClientId)
      .then((res) => {
        if (active) setLedgers(res.ledgers);
      })
      .catch((err) => {
        if (active) {
          setStatusMsg({
            kind: "destructive",
            text: err instanceof Error ? err.message : "Failed to load ledgers",
          });
        }
      });
    return () => {
      active = false;
    };
  }, [selectedClientId]);

  async function handleFileUpload(file: File) {
    if (!selectedClientId) return;
    setUploading(true);
    setStatusMsg(null);
    try {
      const resp = await importClientLedgers(selectedClientId, file);
      setLedgers(resp.ledgers);
      setStatusMsg({
        kind: "success",
        text: `Imported ${resp.imported_count} new ledger(s) and updated ${resp.updated_count} existing ledger(s) from ${file.name}.`,
      });
    } catch (err) {
      setStatusMsg({
        kind: "destructive",
        text: err instanceof Error ? err.message : "Ledger import failed",
      });
    } finally {
      setUploading(false);
    }
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <FileSpreadsheet className="h-5 w-5 text-slate-700" />
            TallyPrime / Zoho Ledger Master Importer
          </CardTitle>
          <CardDescription>
            Upload a client&apos;s Tally Master XML or CSV chart of accounts so Draft XML exports use exact master ledger names
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="max-w-sm">
            <label className="mb-1 block text-xs font-medium text-slate-500">
              Select Client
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

          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragActive(true);
            }}
            onDragLeave={() => setDragActive(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragActive(false);
              const file = e.dataTransfer.files?.[0];
              if (file) handleFileUpload(file);
            }}
            className={`flex flex-col items-center justify-center rounded-xl border-2 border-dashed p-8 text-center transition-colors ${
              dragActive
                ? "border-slate-900 bg-slate-100"
                : "border-slate-300 bg-slate-50/70"
            }`}
          >
            <UploadCloud className="mb-2 h-8 w-8 text-slate-500" />
            <p className="text-sm font-medium text-slate-700">
              {uploading
                ? "Importing ledgers..."
                : "Drag and drop Tally Master XML or CSV here"}
            </p>
            <p className="mt-1 text-xs text-slate-500">
              CSV columns: ledger_name, ledger_group, gstin · or TallyPrime XML (&lt;LEDGER&gt;)
            </p>
            <label className="mt-4 inline-flex cursor-pointer items-center rounded-md border border-slate-300 bg-white px-4 py-1.5 text-xs font-medium text-slate-800 shadow-2xs hover:bg-slate-50">
              Browse File
              <input
                type="file"
                accept=".csv,.xml"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) handleFileUpload(f);
                }}
              />
            </label>
          </div>

          {statusMsg && (
            <Alert variant={statusMsg.kind}>
              <div className="font-medium">{statusMsg.text}</div>
            </Alert>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Synced Client Ledgers ({ledgers.length})</CardTitle>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Ledger Name</TableHead>
                <TableHead>Ledger Group</TableHead>
                <TableHead>GSTIN</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {ledgers.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={3}
                    className="py-6 text-center text-slate-500"
                  >
                    No ledgers imported yet for this client.
                  </TableCell>
                </TableRow>
              ) : (
                ledgers.map((l) => (
                  <TableRow key={l.id}>
                    <TableCell className="font-medium">{l.ledger_name}</TableCell>
                    <TableCell>
                      <Badge variant="secondary">{l.ledger_group}</Badge>
                    </TableCell>
                    <TableCell className="font-mono text-xs">
                      {l.gstin || "—"}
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
