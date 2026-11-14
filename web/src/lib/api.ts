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
  /** 手动解除熔断：给模型名只解这些，不给就一键全解 */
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
  /** 校准「我挂出了几家」。models 为空 = 全部模型一起量（贵）；给一两个模型名 = 只量这些 */
  calibrate: (opts: { live?: boolean; dry?: boolean; models?: string[] } = {}) =>
    req<CalibrateResult>("/api/calibrate", { method: "POST", body: JSON.stringify(opts) }),

  // ---- 让平台重新检查账号（账号/额度更新后必须做，否则不生效）----
  recheck: (p: { slug?: string; target?: string } = {}) =>
    req<RecheckResult>("/api/recheck", { method: "POST", body: JSON.stringify(p) }),

  // ---- 单模型最高折扣（单独设，覆盖全局值）----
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
  /** 清完之后剩下哪些模型单独设了最高折扣（空对象 = 全部回落全局值） */
  model_max_pct_off: Record<string, number>
  /** 全局最高折扣 */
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

/** 原因分类 -> 徽章颜色。分类由后端下发（reasonKind），前端不再认原因码。 */
export function reasonTone(
  kind: string | null | undefined,
  capped = false,
  deltaPp: number | null = null
): "success" | "warning" | "destructive" | "secondary" | "default" {
  if (kind === "safety" || kind === "paused") return "destructive"
  if (kind === "capped" || capped) return "warning"
  if (kind === "action") {
    // deltaPp = 我的折扣 − 目标折扣：> 0 = 折扣变小 = 抬价（安全，绿）；
    // < 0 = 折扣变大 = 让价（有风险，黄）
    return (deltaPp ?? 0) > 0 ? "success" : "warning"
  }
  return "secondary"
}
