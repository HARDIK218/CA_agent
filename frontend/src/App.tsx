import { useCallback, useEffect, useState } from "react";
import {
  FileSpreadsheet,
  MessageSquare,
  ShieldCheck,
  TrafficCone,
} from "lucide-react";

import { ExceptionReviewView } from "@/components/ExceptionReviewView";
import { TallyMasterImporter } from "@/components/TallyMasterImporter";
import { TrafficLightOverview } from "@/components/TrafficLightOverview";
import { WhatsAppSimulator } from "@/components/WhatsAppSimulator";
import { Alert } from "@/components/ui/alert";
import { TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  type DashboardSummaryResponse,
  fetchDashboardSummary,
} from "@/lib/api";

type ActiveTab = "overview" | "whatsapp" | "importer";

export function App() {
  const [activeTab, setActiveTab] = useState<ActiveTab>("overview");
  const [selectedClientId, setSelectedClientId] = useState("");
  const [selectedPeriod, setSelectedPeriod] = useState("");
  const [reviewRequestId, setReviewRequestId] = useState<string | null>(null);
  const [summary, setSummary] = useState<DashboardSummaryResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadSummary = useCallback(async () => {
    try {
      setError(null);
      const data = await fetchDashboardSummary({
        clientId: selectedClientId || undefined,
        filingPeriod: selectedPeriod || undefined,
      });
      setSummary(data);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Unable to connect to FastAPI backend"
      );
    }
  }, [selectedClientId, selectedPeriod]);

  useEffect(() => {
    loadSummary();
  }, [loadSummary]);

  return (
    <div className="min-h-screen bg-slate-50">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-900 text-white">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-base font-bold text-slate-950">
                OrvixFlo CA · Pre-Filing Extraction & Maker-Checker Cockpit
              </h1>
              <p className="text-xs text-slate-500">
                Deterministic 5-Layer Decimal & GST Validation · Draft-Only TallyPrime & Zoho Sync
              </p>
            </div>
          </div>

          <TabsList>
            <TabsTrigger
              active={activeTab === "overview"}
              onClick={() => {
                setActiveTab("overview");
                setReviewRequestId(null);
              }}
            >
              <TrafficCone className="h-4 w-4" /> Traffic-Light Board
            </TabsTrigger>
            <TabsTrigger
              active={activeTab === "whatsapp"}
              onClick={() => {
                setActiveTab("whatsapp");
                setReviewRequestId(null);
              }}
            >
              <MessageSquare className="h-4 w-4" /> WhatsApp Inbound Demo
            </TabsTrigger>
            <TabsTrigger
              active={activeTab === "importer"}
              onClick={() => {
                setActiveTab("importer");
                setReviewRequestId(null);
              }}
            >
              <FileSpreadsheet className="h-4 w-4" /> Tally Master Importer
            </TabsTrigger>
          </TabsList>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-6 py-6">
        {error && (
          <Alert variant="destructive" className="mb-6">
            <div className="font-medium">{error}</div>
          </Alert>
        )}

        {reviewRequestId ? (
          <ExceptionReviewView
            requestId={reviewRequestId}
            onBack={() => setReviewRequestId(null)}
            onApproved={() => {
              setReviewRequestId(null);
              loadSummary();
            }}
          />
        ) : activeTab === "whatsapp" ? (
          <WhatsAppSimulator
            clients={summary?.clients || []}
            onGoToBoard={() => {
              setActiveTab("overview");
              loadSummary();
            }}
          />
        ) : activeTab === "importer" ? (
          <TallyMasterImporter clients={summary?.clients || []} />
        ) : summary ? (
          <TrafficLightOverview
            summary={summary}
            selectedClientId={selectedClientId}
            selectedPeriod={selectedPeriod}
            onClientFilterChange={setSelectedClientId}
            onPeriodFilterChange={setSelectedPeriod}
            onOpenReview={(id) => setReviewRequestId(id)}
            onRefresh={loadSummary}
          />
        ) : (
          <div className="py-12 text-center text-sm text-slate-500">
            Loading compliance board...
          </div>
        )}
      </main>
    </div>
  );
}

export default App;
