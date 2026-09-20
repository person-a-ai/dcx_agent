"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import SessionList from "@/components/SessionList";
import { useSessionStore } from "@/stores/useSessionStore";
import { saveSession } from "@/lib/api";
import { restoreSessionToStore } from "@/lib/sessionPersist";

const AGES = ["주부", "직장인", "1인가구", "신혼부부", "육아맘", "시니어", "대학생", "자영업"];
const RANGES = ["20대", "30대", "40대", "50대+"];
const GENDERS = ["남성", "여성"];

function createInsightId(existingIds: Set<string>) {
  let id: string;
  do {
    const bytes = crypto.getRandomValues(new Uint8Array(8));
    id = `ki_${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
  } while (existingIds.has(id));
  return id;
}

function restoreInsights(value: unknown) {
  const rows = Array.isArray(value) ? value.filter(
    (item): item is { id: string; text: string } =>
      item !== null && typeof item === "object" &&
      typeof item.id === "string" && typeof item.text === "string",
  ).map((item) => ({ ...item })) : [];
  if (!rows.length) rows.push({ id: createInsightId(new Set()), text: "" });
  return rows;
}

export default function StartPage() {
  const router = useRouter();
  const store = useSessionStore();
  const [bk, setBk] = useState("");
  const [pd, setPd] = useState("");
  const [ages, setAges] = useState<string[]>([]);
  const [ar, setAr] = useState<string[]>([]);
  const [gens, setGens] = useState<string[]>([]);
  const sourceInsights = store.sd?.known_insights;
  const [insightSource, setInsightSource] = useState({ sid: store.sid, rows: sourceInsights });
  const [knownInsights, setKnownInsights] = useState(() => restoreInsights(sourceInsights));
  // Restore on session load as well as mount; unrelated store updates keep edits.
  if (insightSource.sid !== store.sid || insightSource.rows !== sourceInsights) {
    setInsightSource({ sid: store.sid, rows: sourceInsights });
    setKnownInsights(restoreInsights(sourceInsights));
  }
  const insightCount = knownInsights.filter((item) => item.text.trim()).length;

  const addInsight = () => {
    // Client IDs are hints; the server is authoritative and normalizes on save.
    setKnownInsights((items) => [
      ...items,
      { id: createInsightId(new Set(items.map((item) => item.id))), text: "" },
    ]);
  };

  const toggle = (arr: string[], val: string, setter: (v: string[]) => void) => {
    setter(arr.includes(val) ? arr.filter((x) => x !== val) : [...arr, val]);
  };

  const handleNew = async () => {
    if (!bk.trim()) return alert("키워드 입력");
    if (!pd.trim()) return alert("문제정의 입력");
    const sid = "s" + Date.now();
    const known_insights = knownInsights
      .map((item) => ({ ...item, text: item.text.trim() }))
      .filter((item) => item.text);
    const sd = { bk, problemDef: pd, ages, ageRange: ar, gens, allKw: [], sid, step: "r1", known_insights };
    store.setSession({ sid, bk, pd, ages, ar, gens, kw: [], step: "r1", sd });
    const result = await saveSession(sid, sd) as {
      status?: string; warnings?: { code: string }[];
    };
    if (result.status !== "saved") {
      alert("새 세션을 시작하지 못했습니다. 잠시 후 다시 시도해 주세요.");
      return;
    }
    if (result.warnings?.some((warning) =>
      warning.code === "registry_snapshot_missing"
    )) {
      alert("세션은 저장됐지만 이 세션의 설정은 고정되지 않았습니다. 설정이 필요한 작업을 진행하려면 새 세션을 시작해 주세요.");
    } else if (result.warnings?.some((warning) => warning.code === "registry_snapshot_unavailable")) {
      alert("진행 내용은 저장됐지만 기존 세션의 설정 고정 여부를 확인하지 못했습니다.");
    }
    router.push("/pipeline/keywords");
  };

  const handleLoad = async (sid: string) => {
    try {
      const step = await restoreSessionToStore(sid, store);
      const routeMap: Record<string, string> = {
        start: "/pipeline/start", r1: "/pipeline/keywords", r2: "/pipeline/keywords",
        r3: "/pipeline/keywords", "r3-expand": "/pipeline/keywords", final: "/pipeline/keywords",
        "crawl-setup": "/pipeline/crawling", "crawl-start": "/pipeline/crawling",
        "preprocess-setup": "/pipeline/preprocess", "preprocess-start": "/pipeline/preprocess",
        labeling: "/pipeline/labeling", "labeling-done": "/pipeline/labeling",
        "train-start": "/pipeline/training", "train-check": "/pipeline/training",
        clustering: "/pipeline/clustering", "cluster-start": "/pipeline/clustering",
        "cluster-check": "/pipeline/clustering", "cluster-refine": "/pipeline/clustering",
        persona: "/pipeline/personas", "persona-start": "/pipeline/personas",
        "persona-check": "/pipeline/personas", "embed-start": "/pipeline/personas",
        "embed-check": "/pipeline/personas", done: "/pipeline/personas",
      };
      router.push(routeMap[step] || "/pipeline/start");
    } catch {
      alert("세션 로드 실패");
    }
  };

  return (
    <div>
      <SessionList onSelect={handleLoad} />
      <div className="bg-white/80 backdrop-blur-sm rounded-2xl p-6 shadow-[0_1px_3px_rgba(0,0,0,0.04)] border border-white/40">
        <h3 className="text-lg font-semibold text-stone-800 tracking-tight">새로 시작</h3>
        <div className="mt-5 space-y-4">
          <div>
            <label className="block text-sm font-medium text-stone-700 mb-1.5">메인 키워드</label>
            <input className="w-full border border-stone-200 rounded-xl px-4 py-2.5 text-sm bg-white/70 placeholder:text-stone-400" placeholder="예: 에어컨" value={bk} onChange={(e) => setBk(e.target.value)} />
          </div>
          <div>
            <label className="block text-sm font-medium text-stone-700 mb-1.5">문제정의</label>
            <textarea className="w-full border border-stone-200 rounded-xl px-4 py-2.5 text-sm bg-white/70 placeholder:text-stone-400" rows={3} placeholder="예: 에어컨 구매 시 소비자 고민 파악" value={pd} onChange={(e) => setPd(e.target.value)} />
          </div>
          <div>
            <label className="block text-sm font-medium text-stone-700 mb-1.5">타겟</label>
            <div className="flex flex-wrap gap-2">
              {AGES.map((v) => (
                <span key={v} onClick={() => toggle(ages, v, setAges)} className={`px-3.5 py-1.5 rounded-full text-xs font-medium cursor-pointer border transition-all ${ages.includes(v) ? "bg-indigo-500 text-white border-indigo-500 shadow-sm" : "bg-white text-stone-600 border-stone-200 hover:border-stone-300 hover:bg-stone-50"}`}>{v}</span>
              ))}
            </div>
          </div>
          <div>
            <label className="block text-sm font-medium text-stone-700 mb-1.5">나이대</label>
            <div className="flex flex-wrap gap-2">
              {RANGES.map((v) => (
                <span key={v} onClick={() => toggle(ar, v, setAr)} className={`px-3.5 py-1.5 rounded-full text-xs font-medium cursor-pointer border transition-all ${ar.includes(v) ? "bg-indigo-500 text-white border-indigo-500 shadow-sm" : "bg-white text-stone-600 border-stone-200 hover:border-stone-300 hover:bg-stone-50"}`}>{v}</span>
              ))}
            </div>
          </div>
          <div>
            <label className="block text-sm font-medium text-stone-700 mb-1.5">성별</label>
            <div className="flex flex-wrap gap-2">
              {GENDERS.map((v) => (
                <span key={v} onClick={() => toggle(gens, v, setGens)} className={`px-3.5 py-1.5 rounded-full text-xs font-medium cursor-pointer border transition-all ${gens.includes(v) ? "bg-indigo-500 text-white border-indigo-500 shadow-sm" : "bg-white text-stone-600 border-stone-200 hover:border-stone-300 hover:bg-stone-50"}`}>{v}</span>
              ))}
            </div>
          </div>
          <section className="known-insights" aria-labelledby="known-insights-heading">
            <h4 id="known-insights-heading" className="font-semibold">이미 알고 있는 사실</h4>
            <p id="known-insights-hint">5~10문장을 권장합니다. 이미 알고 있는 사실을 한 줄에 한 문장씩 적어 주세요.</p>
            <div className="grid gap-4 lg:grid-cols-2">
              <div className="space-y-2 min-w-0">
                {knownInsights.map((item, index) => (
                  <div key={item.id} className="flex gap-2">
                    <input
                      className="min-w-0 flex-1"
                      aria-label={`이미 알고 있는 사실 ${index + 1}`}
                      aria-describedby="known-insights-hint"
                      placeholder="예: 러너는 심박을 보려고 워치를 추가로 착용한다"
                      value={item.text}
                      onChange={(e) => setKnownInsights((items) => items.map((row) => row.id === item.id ? { ...row, text: e.target.value } : row))}
                    />
                    <button type="button" aria-label={`이미 알고 있는 사실 ${index + 1} 삭제`} onClick={() => setKnownInsights((items) => items.filter((row) => row.id !== item.id))}>삭제</button>
                  </div>
                ))}
                <button type="button" onClick={addInsight}>문장 추가</button>
                <p role="status" className="tabular-nums">
                  {insightCount}문장 입력됨{insightCount < 5 || insightCount > 10 ? " · 권장 범위 밖이어도 저장할 수 있습니다." : ""}
                </p>
              </div>
              <div className="space-y-2 min-w-0">
                <p>여기 적힌 사실과 겹치는 문서는 STEP 09 리랭킹에서 감점됩니다.</p>
                <p>감점 항: 1 − α × max_sim_to_known</p>
                <p>입력하지 않으면 감점 항이 비활성화되어, 이미 아는 이야기가 근거로 다시 제시될 수 있습니다.</p>
              </div>
            </div>
          </section>
          <button onClick={handleNew} className="w-full bg-indigo-500 text-white py-3 rounded-xl text-sm font-semibold hover:bg-indigo-600 active:scale-[0.99] shadow-sm transition-all mt-2">시작</button>
        </div>
      </div>
      <style jsx>{`
        /* Local Person A tokens; shared stylesheet migration belongs to T13. */
        .known-insights {
          --ink: #1c1e22;
          --ink-secondary: #55585f;
          --ink-subtle: #6a6e76;
          --surface-raised: #ffffff;
          --line: #e1e4e8;
          --line-strong: #7f838b;
          --action: #0a73b5;
          --action-soft: #e8f4fc;
          --space-2: 0.5rem;
          --space-3: 0.75rem;
          --space-4: 1rem;
          --radius-sm: 0.375rem;
          color: var(--ink);
          background: var(--surface-raised);
          border-top: 1px solid var(--line);
          padding-top: var(--space-4);
          font-size: 0.875rem;
          line-height: 1.25rem;
        }
        .known-insights p { color: var(--ink-secondary); margin-block: var(--space-2); }
        .known-insights input, .known-insights button {
          color: var(--ink);
          background: var(--surface-raised);
          border: 1px solid var(--line-strong);
          border-radius: var(--radius-sm);
          padding: var(--space-2) var(--space-3);
        }
        .known-insights input::placeholder { color: var(--ink-subtle); }
        .known-insights button:hover { background: var(--action-soft); }
        .known-insights input:focus, .known-insights button:focus-visible {
          outline: 2px solid var(--action);
          outline-offset: 2px;
          border-color: var(--action);
          box-shadow: none;
        }
      `}</style>
    </div>
  );
}
