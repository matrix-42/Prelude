"use client";

// FAQ dashboard (docs/FAQ_DESIGN.md §10, v1): rolling-window rankings + the
// full cluster table with a pin toggle. Reads the backend through the normal
// /api proxy (single-ingress catch-all). Rankings are a human view; the
// skill's entry point is the synced FAQ_INDEX page, not this UI.
import { use, useCallback, useEffect, useState } from "react";

type Cluster = {
  cluster_id: string; slug: string; canonical: string; status: string;
  pinned: boolean; freshness: number; uniq_sessions_100d: number;
  rank_7d: number | null; rank_30d: number | null; rank_100d: number | null;
  score_7d: number; score_30d: number; score_100d: number;
  answer_source: string | null; cited_files: string[];
  regen_reasons: string[]; page_written_at: string | null;
  last_seen: string; page_id: string | null;
};

const WINDOWS: Array<[string, string]> = [
  ["7d", "Last 7 days"], ["30d", "Last 30 days"], ["100d", "Last 100 days"],
];

export default function FaqPage({ params }: { params: Promise<{ key: string }> }) {
  const { key } = use(params);
  const [clusters, setClusters] = useState<Cluster[]>([]);
  const [windows, setWindows] = useState<Record<string, Cluster[]>>({});
  const [unanswered, setUnanswered] = useState<Cluster[]>([]);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const ok = async (x: Response) => {
        if (!x.ok) throw new Error(`HTTP ${x.status}`);
        return x.json();
      };
      const [c, r] = await Promise.all([
        fetch(`/api/faq/${encodeURIComponent(key)}`).then(ok),
        fetch(`/api/faq/${encodeURIComponent(key)}/rankings`).then(ok),
      ]);
      setClusters(c.clusters ?? []);
      setWindows(r.windows ?? {});
      setUnanswered(r.unanswered ?? []);
      setError(null);
    } catch (e) {
      setError(String(e));
    }
  }, [key]);

  useEffect(() => { void load(); }, [load]);

  const togglePin = async (c: Cluster) => {
    await fetch(`/api/faq/${encodeURIComponent(key)}/pin`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cluster_id: c.cluster_id, pinned: !c.pinned }),
    });
    void load();
  };

  return (
    /* U14L-001: the inset pane is overflow-hidden — this route owns its scroll. */
    <div className="min-h-0 flex-1 overflow-y-auto">
    <div className="mx-auto max-w-5xl p-6 text-base" data-testid="faq-page">
      <h1 className="mb-1 text-2xl font-bold">FAQ — {decodeURIComponent(key)}</h1>
      <p className="mb-6 text-sm opacity-70">
        Usage-driven question cache: rankings show what agents asked; served
        entries have source-verified pages shipped to skills.
      </p>
      {error && <div className="mb-4 text-[color:var(--danger-fg)]">{error}</div>}

      <div className="mb-8 grid gap-4 md:grid-cols-3" data-testid="faq-rankings">
        {WINDOWS.map(([wk, title]) => (
          <div key={wk} className="rounded border border-[color:var(--border-subtle)] p-3">
            <h2 className="mb-2 font-semibold">{title}</h2>
            {(windows[wk] ?? []).length === 0 ? (
              <div className="text-sm opacity-60">No published FAQs in this window yet.</div>
            ) : (
              <ol className="list-decimal pl-5 text-sm">
                {(windows[wk] ?? []).map((c) => (
                  <li key={c.cluster_id} className="mb-1">
                    {c.page_id ? (
                      <a className="underline" target="_blank"
                         href={`/api/wiki/lookup/page/${encodeURIComponent(key)}/${c.page_id}`}>
                        {c.canonical}
                      </a>
                    ) : c.canonical}
                  </li>
                ))}
              </ol>
            )}
          </div>
        ))}
      </div>

      {unanswered.length > 0 && (
        <div className="mb-8 rounded border border-dashed border-[color:var(--border-subtle)] p-3">
          <h2 className="mb-2 font-semibold">Hot questions awaiting answers</h2>
          <ul className="list-disc pl-5 text-sm opacity-80">
            {unanswered.map((c) => (
              <li key={c.cluster_id}>{c.canonical}</li>
            ))}
          </ul>
        </div>
      )}

      <h2 className="mb-2 text-xl font-semibold">All clusters</h2>
      <div className="overflow-x-auto">
        <table className="w-full text-sm" data-testid="faq-clusters">
          <thead>
            <tr className="border-b text-left">
              <th className="p-2">Question</th><th className="p-2">Status</th>
              <th className="p-2 text-right">Freshness</th>
              <th className="p-2 text-right">7d/30d/100d</th>
              <th className="p-2">Written</th><th className="p-2">Pin</th>
            </tr>
          </thead>
          <tbody>
            {[...clusters].sort((a, b) => {
              const ap = a.status === "served" ? 0 : 1;
              const bp = b.status === "served" ? 0 : 1;
              return ap - bp || b.freshness - a.freshness;   // pages first
            }).map((c) => (
              <tr key={c.cluster_id} className="border-b align-top">
                <td className="p-2">
                  {c.page_id ? (
                    <a className="underline" target="_blank"
                       href={`/api/wiki/lookup/page/${encodeURIComponent(key)}/${c.page_id}`}>
                      {c.canonical}
                    </a>
                  ) : c.canonical}
                </td>
                <td className="p-2">{c.status}{c.pinned ? " 📌" : ""}</td>
                <td className="p-2 text-right">{c.freshness.toFixed(1)}</td>
                <td className="p-2 text-right">
                  {c.rank_7d ?? "–"}/{c.rank_30d ?? "–"}/{c.rank_100d ?? "–"}
                </td>
                <td className="p-2">{c.page_written_at?.slice(0, 10) ?? "—"}</td>
                <td className="p-2">
                  <button className="underline" onClick={() => togglePin(c)}>
                    {c.pinned ? "unpin" : "pin"}
                  </button>
                </td>
              </tr>
            ))}
            {clusters.length === 0 && (
              <tr><td className="p-2 opacity-60" colSpan={6}>No FAQ clusters yet.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
    </div>
  );
}
