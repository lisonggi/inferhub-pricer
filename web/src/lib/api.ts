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
  if (res.status === 304) return null as unknown as T   // 没变化，什么都不用做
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
  /** rev = 前端已知的版本号：服务端没变化就回 304（省掉 26KB 与整棵表格重渲染） */
  /** 停售 / 恢复竞价。models 为空 = 一键全部；minutes = 停多久（0 = 等我手动恢复） */
  setSell: (models: string[], enabled: boolean, minutes?: number) =>
    req<{ ok: boolean; done: string[]; failed: string[] }>("/api/sell", {
      method: "POST",
      body: JSON.stringify({ models, enabled, minutes }),
    }),
  /** 手动解除系统停手：给模型名只解这些，不给就一键全解 */
  clearHalt: (models: string[]) =>
    req<{ ok: boolean; freed: number; models: string[] }>("/api/halt/clear", {
      method: "POST",
      body: JSON.stringify({ models }),
    }),
  snapshot: (rev?: number) =>
    req<Snapshot>(rev ? `/api/snapshot?rev=${rev}` : "/api/snapshot"),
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

  // ---- 供给实测（双向差分，会短暂改价）----
  calibrate: (opts: { live?: boolean; dry?: boolean } = {}) =>
    req<CalibrateResult>("/api/calibrate", { method: "POST", body: JSON.stringify(opts) }),

  // ---- 让平台重新检查账号（账号/额度更新后必须做，否则不生效）----
  recheck: (p: { slug?: string; target?: string } = {}) =>
    req<RecheckResult>("/api/recheck", { method: "POST", body: JSON.stringify(p) }),

  // ---- 单模型最高出价（独立折扣上限）----
  capsSet: (p: { models: string[]; value: number }) =>
    req<CapsResult>("/api/caps/set", { method: "POST", body: JSON.stringify(p) }),
  capsClear: (models: string[] = []) =>
    req<CapsResult>("/api/caps/clear", { method: "POST", body: JSON.stringify({ models }) }),

  // ---- 账号管理 ----
  accounts: (slug = "") =>
    req<AccountList>(`/api/accounts${slug ? `?slug=${encodeURIComponent(slug)}` : ""}`),
  accountAdd: (p: { slug: string; keys: string; labelPrefix?: string }) =>
    req<{ created: number; failed: number }>("/api/accounts/add", {
      method: "POST",
      body: JSON.stringify(p),
    }),
  accountUpdate: (p: { id: string; label?: string; enabled?: boolean }) =>
    req<{ ok?: boolean }>("/api/accounts/update", { method: "POST", body: JSON.stringify(p) }),
  accountModel: (p: { id: string; modelId: string; enabled: boolean }) =>
    req<{ ok?: boolean }>("/api/accounts/model", { method: "POST", body: JSON.stringify(p) }),
  accountDelete: (ids: string[]) =>
    req<{ ok?: boolean; deleted?: number }>("/api/accounts/delete", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  accountDeleteInvalid: (slug: string) =>
    req<{ deleted: number }>("/api/accounts/delete-invalid", {
      method: "POST",
      body: JSON.stringify({ slug }),
    }),
}

export interface CapsResult {
  ok: boolean
  applied?: number
  cleared?: number
  value?: number
  /** 清完之后剩下的独立上限表（空对象 = 全部回落全局值） */
  model_max_pct_off: Record<string, number>
  /** 全局上限 */
  global: number
}

export interface ProviderAccount {
  id: string
  name: string
  upstreamSlug: string
  enabled: boolean
  status: string | null
  usedPct: number | null
  window: string | null
  drainedUntil: string | null
  cooldownUntil: string | null
  modelCount: number | null
  earnings: string | null
  drained: boolean
}

export interface AccountList {
  accounts: ProviderAccount[]
  total: number
}

export interface RecheckResult {
  ok: boolean
  slug?: string
  batches?: number
  probed?: number
  recovered?: number
  error?: string
}

export interface CalibrateResult {
  ok: boolean
  live: boolean
  planned?: Record<string, { from: number; to: number }>
  models?: Record<string, { k: number | null; old: number | null; new: number | null; agree: boolean }>
  agreed?: string
  restored?: string
  error?: string
}

/** 决策原因码 -> 中文说明（与 inferhub_pricer.control.Reason 一一对应） */
export const REASON_LABEL: Record<string, string> = {
  // 主动动作
  raise_supply_tight: "产能吃满 · 涨价",
  hold_price_war: "我号不比他少 · 同价不动",
  undercut: "对手更多 · 压一格",
  hold_tier_tie: "和市场主力同价 · 守价不动",
  hold_paused: "已停售（我手动关的）",
  recover_price: "抢单没用 · 恢复到合理价格",
  cut_trial: "卖不动 · 试一格（没量就退回）",
  match: "跟到市场最低价",
  raise: "我最便宜 · 涨到仍最便宜",
  raise_market: "只被零星挂单压着 · 抬到市场主力价",
  revert_raise: "抬价后成交掉了 · 撤回原价",
  // 保护
  rollback_ineffective: "降价没用 · 回撤一格",
  hold_learning: "上次降价无效 · 暂不降",
  hold_suspicious_floor: "疑似砸价 · 不跟",
  hold_no_supply: "本模型没挂出去 · 停车",
  park_no_supply: "没挂出去 · 停到最低价下一格",
  hold_no_competition: "没有对手 · 不动",
  // 不动
  hold_no_change: "无需调整",
  hold_at_threshold: "最高出价挡住 · 不能让",
  hold_cooldown: "冷却中 · 待下发",
  hold_halted: "系统自己停手了（连续同方向改价）",
  hold_budget: "系统自己停手了（今天让价额度用完）",
  hold_absurd: "系统自己停手了（算出的价格异常）",
  // 不参与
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
  if (reason === "hold_halted" || reason === "hold_budget" ||
      reason === "hold_absurd") return "destructive"
  if (reason === "hold_suspicious_floor" || reason === "rollback_ineffective")
    return "destructive"
  if (capped || reason === "hold_at_threshold") return "warning"
  if (reason === "hold_price_war") return "success"
  if (reason === "raise_supply_tight" || reason === "raise" ||
      reason === "raise_market") return "success"
  if (reason === "revert_raise" || reason === "recover_price") return "warning"
  if (reason === "hold_cooldown" ||
      reason === "hold_no_supply" || reason === "hold_learning" ||
      reason === "park_no_supply") return "warning"
  if (reason === "hold_tier_tie") return "warning"
  if (reason === "cut_trial") return "warning"
  if (reason === "undercut" || reason === "match") return "default"
  if (reason === "match_rival_balanced" || reason === "enter_market_match_floor") return "success"
  return "secondary"
}
