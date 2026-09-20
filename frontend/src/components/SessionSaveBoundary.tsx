"use client";
import { useEffect } from "react";
import { saveSession, SessionSaveError } from "@/lib/api";
import { hydrateSessionDrafts, useSessionSaveStore } from "@/lib/sessionSaveState";

/** All pipeline screens share the same failure surface, including background saves. */
export default function SessionSaveBoundary({ children }: { children: React.ReactNode }) {
  const { errors, drafts, pending, durable } = useSessionSaveStore();
  const blocked = pending > 0 || Object.keys(errors).length > 0;
  useEffect(() => {
    hydrateSessionDrafts();
    // React event handlers may omit catch. The shared alert owns these expected
    // errors; leave unrelated unhandled exceptions to the normal error surface.
    const onRejected = (event: PromiseRejectionEvent) => {
      if (event.reason instanceof SessionSaveError) event.preventDefault();
    };
    window.addEventListener("unhandledrejection", onRejected);
    return () => window.removeEventListener("unhandledrejection", onRejected);
  }, []);
  useEffect(() => {
    if (!blocked) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [blocked]);

  function download(sid: string) {
    const url = URL.createObjectURL(new Blob([JSON.stringify(drafts[sid], null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${sid}-unsaved.json`;
    link.click();
    URL.revokeObjectURL(url);
  }
  return (
    <div className="flex flex-col h-screen">
      {blocked && <section aria-label="세션 저장 상태" className="shrink-0 max-h-[50vh] overflow-y-auto p-4 bg-white text-stone-900 border-b border-stone-300">
        {pending > 0 && <p role="status">저장 중입니다. 저장이 끝나면 계속 진행할 수 있습니다.</p>}
        {Object.entries(errors).map(([sid, error]) => <div key={sid}>
          <p role="alert">{sid}: {error.message}</p>
          <p>저장이 완료될 때까지 단계 이동을 멈췄습니다.</p>
          {!durable && <p role="alert">브라우저에 사본을 보관하지 못했습니다. 이 탭을 닫기 전에 입력 내용을 내려받아 주세요.</p>}
          <div className="flex flex-wrap gap-3 mt-2">
            <button className="underline p-2" onClick={() => download(sid)}>입력 내용 내려받기</button>
            <button className="underline p-2" disabled={pending > 0} onClick={() => {
              const draft = drafts[sid];
              if (draft) void saveSession(sid, draft.data);
            }}>{error.code === "storage_conflict" ? "현재 입력으로 다시 저장" : "다시 저장"}</button>
          </div>
        </div>)}
      </section>}
      <div inert={blocked} aria-busy={pending > 0} className="flex-1 min-h-0 overflow-hidden">{children}</div>
    </div>
  );
}
