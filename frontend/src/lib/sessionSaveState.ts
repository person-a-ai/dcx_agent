"use client";
import { create } from "zustand";

const KEY = "dcx_session_drafts";
export interface SessionDraft {
  sid: string;
  data: Record<string, unknown>;
  route: string;
  revision: number;
  error?: SaveError;
}
interface SaveError { message: string; code?: string }
interface SaveState {
  drafts: Record<string, SessionDraft>;
  errors: Record<string, SaveError>;
  pending: number;
  durable: boolean;
}
export const useSessionSaveStore = create<SaveState>(() => ({ drafts: {}, errors: {}, pending: 0, durable: true }));
let revision = 0;
function storedDrafts(): Record<string, SessionDraft> {
  try { return JSON.parse(localStorage.getItem(KEY) || "{}"); } catch { return {}; }
}
function persist() {
  try {
    localStorage.setItem(KEY, JSON.stringify(useSessionSaveStore.getState().drafts));
    useSessionSaveStore.setState({ durable: true });
  } catch { useSessionSaveStore.setState({ durable: false }); }
}
export function getSessionDraft(sid: string) {
  return useSessionSaveStore.getState().drafts[sid] || storedDrafts()[sid];
}
export function hydrateSessionDrafts() {
  const drafts = { ...storedDrafts(), ...useSessionSaveStore.getState().drafts };
  const errors = { ...useSessionSaveStore.getState().errors };
  for (const sid of Object.keys(drafts)) errors[sid] ||= drafts[sid].error || { message: "저장을 완료하지 못한 내용이 있습니다. 내용을 내려받거나 다시 저장해 주세요." };
  useSessionSaveStore.setState({ drafts, errors });
}
export function beginSessionSave(sid: string, data: Record<string, unknown>) {
  const draft = { sid, data: JSON.parse(JSON.stringify(data)), revision: ++revision,
    route: typeof window === "undefined" ? "" : window.location.pathname };
  const state = useSessionSaveStore.getState();
  useSessionSaveStore.setState({ drafts: { ...storedDrafts(), ...state.drafts, [sid]: draft }, pending: state.pending + 1 });
  persist();
  return draft;
}
export function finishSessionSave(draft: SessionDraft, error?: SaveError) {
  const state = useSessionSaveStore.getState();
  const drafts = { ...state.drafts }, errors = { ...state.errors };
  if (error) {
    errors[draft.sid] = error;
    if (drafts[draft.sid]) drafts[draft.sid] = { ...drafts[draft.sid], error };
  }
  else if (drafts[draft.sid]?.revision === draft.revision) {
    delete drafts[draft.sid];
    delete errors[draft.sid];
  }
  useSessionSaveStore.setState({ drafts, errors, pending: state.pending - 1 });
  persist();
}
