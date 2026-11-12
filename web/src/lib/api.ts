import type { AccountInfo, Config, Job, MarketSnapshot, Schema, Snapshot, Status } from "@/types"

// ---- 访问 token（绑定非本机地址时后端会要求）----
function readToken(): string {
  const fromUrl = new URLSearchParams(window.location.search).get("token")
  if (fromUrl) {
    localStorage.setItem("ih_token", fromUrl)
    return fromUrl
  }
  return localStorage.getItem("ih_token") || ""
}

export const TOKEN = readToken()

export function withToken(path: string): string {
  if (!TOKEN) return path
  return path + (path.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(TOKEN)
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(withToken(path), {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(TOKEN ? { "X-Token": TOKEN } : {}),
      ...(init?.headers || {}),
    },
  })
  const text = await res.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = text
  }
  if (!res.ok) {
    const msg = (data as { error?: string })?.error || `HTTP ${res.status}`
    throw new Error(msg)
  }
  return data as T
}

export const api = {
  status: () => req<Status>("/api/status"),
  schema: () => req<Schema>("/api/schema"),
  market: (force = false) => req<MarketSnapshot>(`/api/market${force ? "?force=1" : ""}`),
  verify: () => req<AccountInfo>("/api/verify"),
  config: () => req<Config>("/api/config"),
  saveConfig: (patch: Partial<Config>) =>
    req<{ applied: Record<string, unknown>; rejected: string[]; config: Config }>("/api/config", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),
  snapshot: () => req<Snapshot>("/api/snapshot"),
  run: (opts: { live?: boolean; dry?: boolean } = {}) =>
    req<{ started: boolean; job: Job }>("/api/run", { method: "POST", body: JSON.stringify(opts) }),
  job: () => req<Job>("/api/job"),
  setAuto: (enabled: boolean) =>
    req<Status>("/api/auto", { method: "POST", body: JSON.stringify({ enabled }) }),
  ask: (p: { slug: string; uuid: string; pctOff: number; force?: boolean }) =>
    req<{ ok: boolean; applied: boolean; pctOff: number; dry_run: boolean }>("/api/ask", {
      method: "POST",
      body: JSON.stringify(p),
    }),
}

/** 决策原因码 -> 中文说明（与 inferhub_pricer.decide.Reason 一一对应） */
export const REASON_LABEL: Record<string, string> = {
  no_competition_raise: "无竞品 · 按设定价",
  no_competition_enter: "无竞品 · 上架",
  hold_no_competition: "无竞品 · 不动",
  already_cheapest_raise: "已最便宜 · 涨价",
  match_rival_balanced: "数量差不多 · 同价",
  undercut_rival_heavy: "对手明显更多 · 让一格",
  enter_market_match_floor: "新上架 · 同价",
  hold_suspicious_floor: "疑似砸价 · 不跟",
  hold_low_quota_no_undercut: "额度不足 · 不让价",
  hold_no_model_capacity: "本模型没挂出去 · 不追价",
  park_no_supply: "没挂出去 · 停在最低价下一格",
  probe_slot: "校准我的账号数 · 下探一格",
  hold_within_deadband: "价差太小 · 不动",
  hold_at_threshold: "已达折扣上限 · 不能更便宜",
  hold_cooldown: "冷却中 · 待下发",
  hold_write_cap: "本轮额度满 · 顺延",
  hold_no_change: "无需调整",
  hold_step_too_small: "走不动一格",
  skip_not_listed: "未上架",
  skip_no_official_price: "缺官方价",
}

export function reasonLabel(reason: string): string {
  return REASON_LABEL[reason] || reason
}

export function reasonTone(
  reason: string,
  capped = false
): "success" | "warning" | "destructive" | "secondary" | "default" {
  if (reason.startsWith("hold_suspicious")) return "destructive"
  if (capped || reason === "hold_at_threshold") return "warning"
  if (reason === "hold_cooldown" || reason === "hold_write_cap" ||
      reason === "hold_no_model_capacity" || reason === "park_no_supply") return "warning"
  if (reason.startsWith("undercut") || reason === "already_cheapest_raise" ||
      reason === "probe_slot" ||
      reason.startsWith("no_competition")) return "default"
  if (reason === "match_rival_balanced" || reason === "enter_market_match_floor") return "success"
  return "secondary"
}
