import type {
  AccountInfo,
  Analysis,
  AnalysisTimeline,
  AnalysisWindow,
  Config,
  Job,
  MarketSnapshot,
  Schema,
  MineSnapshot,
  Snapshot,
  Status,
} from "@/types"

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
  /** 立刻读一次"我自己的数据"（余额 / 收益 / 我的报价），顺带推进收入速率 */
  mine: () => req<MineSnapshot>(`/api/mine`),
  /** 分析面板：平台按模型给的四窗口销量/收入/单价 + 30 天日收入（服务端缓存 60 秒） */
  analysis: (window: AnalysisWindow, force = false, upstream = "") =>
    req<Analysis>(
      `/api/analysis?window=${window}${force ? "&force=1" : ""}${
        upstream ? `&upstream=${encodeURIComponent(upstream)}` : ""
      }`
    ),
  /** 时间线：直接读决策日志（model 为空 = 该平台所有模型合计） */
  timeline: (model: string, hours: number, upstream = "") =>
    req<AnalysisTimeline>(
      `/api/analysis/timeline?hours=${hours}${model ? `&model=${encodeURIComponent(model)}` : ""}${
        upstream ? `&upstream=${encodeURIComponent(upstream)}` : ""
      }`
    ),
  verify: () => req<AccountInfo>("/api/verify"),
  config: () => req<Config>("/api/config"),
  saveConfig: (patch: Partial<Config>) =>
    req<{ applied: Record<string, unknown>; rejected: string[]; config: Config }>("/api/config", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),
  /** rev = 前端已知的版本号：服务端没变化就回 304（省掉 26KB 与整棵表格重渲染） */
  /** 停售 / 恢复竞价。models 为空 = 一键全部；minutes = 停多久（0 = 等我手动恢复）
   *
   * 后端现在起的是**后台任务**：立刻返回 `{started, job, total}`（进度看 job.done），
   * 不再同步返回 `{done: string[]}` —— 一键全部是 N 次请求，同步会把浏览器挂住。
   * 老字段保留在类型里，只为兼容慢一拍的部署。 */
  setSell: (models: string[], enabled: boolean, minutes?: number) =>
    req<{
      ok?: boolean
      started?: boolean
      job?: Status["sell"]
      total?: number
      error?: string
      done?: string[]
      failed?: string[]
    }>("/api/sell", {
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
  /** 换卖法：给 slug = 只改这个平台（不给 = 全局）。换档位会解锁这个平台的手动价 */
  setStrategy: (value: string, slug = "") =>
    req<{ ok: boolean; slug: string | null; strategy: string; unlocked: number }>(
      "/api/strategy",
      { method: "POST", body: JSON.stringify({ value, slug }) }
    ),
  ask: (p: { slug: string; uuid: string; pctOff: number; force?: boolean }) =>
    req<{ ok: boolean; applied: boolean; pctOff: number; dry_run: boolean }>("/api/ask", {
      method: "POST",
      body: JSON.stringify(p),
    }),

  // ---- 让平台重新检查账号（账号/额度更新后必须做，否则不生效）----
  recheck: (p: { slug?: string; target?: string } = {}) =>
    req<RecheckResult>("/api/recheck", { method: "POST", body: JSON.stringify(p) }),

  // ---- 折扣范围（最低 / 最高折扣，挂单决策页统一设置）----
  rangeSet: (p: { models: string[]; min?: number | null; max?: number | null; band?: number }) =>
    req<CapsResult>("/api/range/set", { method: "POST", body: JSON.stringify(p) }),
  rangeClear: (models: string[] = []) =>
    req<CapsResult>("/api/range/clear", { method: "POST", body: JSON.stringify({ models }) }),
  capsSet: (p: { models: string[]; value: number }) =>
    req<CapsResult>("/api/caps/set", { method: "POST", body: JSON.stringify(p) }),
  capsClear: (models: string[] = []) =>
    req<CapsResult>("/api/caps/clear", { method: "POST", body: JSON.stringify({ models }) }),

  // ---- 手动锁（手动改价后 15 分钟内引擎不覆盖；这里提前解掉）----
  manualUnlock: (models: string[] = []) =>
    req<{ ok: boolean; freed: number; models: string[] }>("/api/manual/unlock", {
      method: "POST",
      body: JSON.stringify({ models }),
    }),

  // ---- AI 决策：测一下这把 key / 这个模型能不能用 ----
  aiTest: () =>
    req<{ ok: boolean; error?: string; ms?: number; reply?: string; model?: string }>(
      "/api/ai/test",
      { method: "POST", body: "{}" }
    ),
  /** 立即决策：让大模型现在就对这几个模型（空 = 全部）重新出价 */
  aiDecide: (models: string[] = []) =>
    req<{ started: boolean; models: string[]; job: { state: string; total: number } }>(
      "/api/ai/decide",
      { method: "POST", body: JSON.stringify({ models }) }
    ),

  // ---- 账号管理 ----
  accounts: (slug = "") =>
    req<AccountList>(`/api/accounts${slug ? `?slug=${encodeURIComponent(slug)}` : ""}`),
  accountAdd: (p: { slug: string; keys: string; labelPrefix?: string; acct?: string }) =>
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
  /** 这个号属于哪个平台账号（多把 key 时才有；空 = 主账号） */
  acct?: string
  enabled: boolean
  status: string | null
  /** 已用 %（按**全部额度窗口**算；没有读数时退回平台报的单窗口值） */
  usedPct: number | null
  /** 这个账号所有额度窗口的总额度（null = 没读数） */
  limit: number | null
  /** 所有额度窗口加起来还剩多少（同一个口径，和账号池统计一致） */
  remaining: number | null
  /** 参与合计的窗口个数（CodeBuddy 账号通常 19 个） */
  windows: number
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
