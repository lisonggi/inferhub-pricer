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
  StrategyRule,
  StrategySettings,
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
  /** 测一下 SOCKS5 代理（连代理 -> CONNECT 平台域名 -> TLS 握手），不发业务请求 */
  proxyTest: (proxyUrl: string) =>
    req<{ ok: boolean; proxy?: string; host?: string; port?: number; ms?: number; error?: string }>(
      "/api/proxy-test",
      { method: "POST", body: JSON.stringify({ proxy_url: proxyUrl }) }
    ),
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
  /** 换默认策略组合：给 slug = 只改这个平台（不给 = 全局）。手动价不会被解锁 */
  setStrategy: (combo: { target: string; action: string; unit: string }, slug = "") =>
    req<{ ok: boolean; slug: string | null; strategy: Record<string, string>; label: string }>(
      "/api/strategy",
      {
        method: "POST",
        body: JSON.stringify({
          target: combo.target,
          action: combo.action,
          unit: combo.unit,
          slug,
        }),
      }
    ),
  /** 条件策略（全局 / 平台 / 模型 三级）：读全部作用域 + 规则 + 冲突提示 */
  strategySettings: () => req<StrategySettings>("/api/strategies"),
  /** 保存某个作用域：inherit=true 清除这一层单独设置；combo/rules 传 null = 取消该层覆盖 */
  saveStrategyScope: (p: {
    scope: "global" | "upstream" | "model"
    slug?: string
    model?: string
    inherit?: boolean
    combo?: { target: string; action: string; unit: string } | null
    rules?: StrategyRule[] | null
  }) =>
    req<{ ok: boolean; settings: StrategySettings }>("/api/strategies/save", {
      method: "POST",
      body: JSON.stringify(p),
    }),
  ask: (p: {
    slug: string
    uuid: string
    pctOff: number
    mode?: "countdown" | "until" | "permanent"
    minutes?: number
    until?: number
  }) =>
    req<{
      ok: boolean
      applied: boolean
      pctOff: number
      dry_run: boolean
      permanent?: boolean
      until?: number
      mode?: string
    }>("/api/ask", {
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

  // ---- 账号管理 ----
  accounts: (slug = "") =>
    req<AccountList>(`/api/accounts${slug ? `?slug=${encodeURIComponent(slug)}` : ""}`),
  accountAdd: (p: {
    slug: string
    keys: string
    labelPrefix?: string
    /** 单个代理（旧入口，不能含换行） */
    proxy?: string
    /** 代理池：多个代理按账号依次轮换分配 */
    proxies?: string[]
    proxyFallback?: boolean
    probeModel?: string
    monthlySpendCapUsdc?: number
  }) =>
    req<{ created: number; failed: number; results?: Array<{ index: number; ok: boolean; error?: string | null }> }>(
      "/api/accounts/add",
      {
        method: "POST",
        body: JSON.stringify(p),
      }
    ),
  /** 给已有账号设 / 改 / 清代理：单账号，或 ids + proxies 按账号轮换分配代理池 */
  accountProxy: (p: {
    id?: string
    ids?: string[]
    proxy?: string
    proxyUrl?: string
    proxies?: string[]
    proxyUrls?: string[]
    fallback?: boolean
    clear?: boolean
  }) =>
    req<{ ok?: boolean; results?: unknown[]; unchanged?: string[] }>("/api/accounts/proxy", {
      method: "POST",
      body: JSON.stringify(p),
    }),
  /** 外部程序添加 / 查询账号 API 的设置（API Key、默认代理池、默认兜底） */
  externalConfig: () => req<ExternalApiConfig>("/api/ext-config"),
  externalConfigSave: (p: {
    proxy?: string
    proxies?: string[]
    proxyFallback?: boolean
    rotateKey?: boolean
    clearKey?: boolean
  }) =>
    req<ExternalApiConfig>("/api/ext-config", { method: "POST", body: JSON.stringify(p) }),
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

  // ---- 备用账号池（本地 token，低额度自动补号）----
  pool: () => req<PoolSnapshot>("/api/pool"),
  poolAddTokens: (p: { slug: string; keys: string }) =>
    req<{ added: number; duplicates: number }>("/api/pool/tokens", {
      method: "POST",
      body: JSON.stringify(p),
    }),
  poolDeleteTokens: (ids: string[]) =>
    req<{ removed: number }>("/api/pool/delete", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  poolConfig: (p: {
    slug: string
    enabled?: boolean
    target?: number
    metric?: PoolMetric
    pct?: number
    tiers?: PoolTier[]
    checkSeconds?: number
  }) => req<PoolUpstreamConf>("/api/pool/config", { method: "POST", body: JSON.stringify(p) }),
  poolCheck: () => req<{ results: PoolCheckResult[] }>("/api/pool/check", { method: "POST" }),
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
  /** 已用 %（按**全部额度窗口**算；没有读数时退回平台报的单窗口值） */
  usedPct: number | null
  /** 剩余 %（按全部额度窗口算；没有读数时 null） */
  remainingPct?: number | null
  /** 这个账号所有额度窗口的总额度（null = 没读数） */
  limit: number | null
  /** 所有额度窗口加起来还剩多少（同一个口径，和账号池统计一致） */
  remaining: number | null
  /** 参与合计的窗口个数（CodeBuddy 账号通常 19 个） */
  windows: number
  window: string | null
  drainedUntil: string | null
  cooldownUntil: string | null
  drainedUntilTs: number | null
  cooldownUntilTs: number | null
  modelCount: number | null
  earnings: string | null
  drained: boolean
  cooling: boolean
  /** 此刻在售（平台判定的在售口径） */
  onsale?: boolean
  category?: string
  /** 平台给这个账号单独配的代理（scheme://host:port，不含账号密码）；null = InferHub 网络 */
  ownProxy?: string | null
  ownProxyAvailable?: boolean
  /** 代理不可达时是否走 InferHub 自己的网络 */
  ownProxyFallback?: boolean
}

export interface AccountList {
  accounts: ProviderAccount[]
  total: number
}

export interface ExternalApiConfig {
  api_key: string
  hasKey: boolean
  /** 旧版单代理字段（= proxies[0]）；保留给旧客户端 */
  proxy: string
  /** 外部程序加账号时默认使用的代理池；空 = 默认不用代理 */
  proxies: string[]
  proxyCount?: number
  /** 默认代理池下一次从第几个开始（持久化轮换游标） */
  proxyCursor?: number
  /** 代理不可达时是否走 InferHub 自己的网络 */
  proxyFallback: boolean
  updatedAt: number
  endpoints: Record<string, string>
}

export interface PoolBackupToken {
  id: string
  slug: string
  /** 只给掩码，完整 token 永不返回 */
  hint: string
  addedAt: number | null
}

/** 阈值口径二选一：used = 已用达到，remaining = 剩余降到 */
export type PoolMetric = "used" | "remaining"

export interface PoolTier {
  /** 总积分下限（tokens；0 = 不设下限） */
  minLimit: number
  /** 总积分上限（tokens；0 = 不设上限；与下限相同且 > 0 = 只匹配这个总积分的号） */
  maxLimit: number
  /** 二选一：已用达到 / 剩余降到 */
  metric: PoolMetric
  /** 阈值百分比（0 = 不按这个条件提前补） */
  pct: number
}

export interface PoolUpstreamConf {
  enabled: boolean
  /** 目标：这条 upstream 要保持多少个「额度够用」的账号（大多 1） */
  target: number
  /** 默认阈值口径：二选一 */
  metric: PoolMetric
  /** 默认阈值百分比 */
  pct: number
  /** 按账号总积分（tokens）区间覆盖的阈值档位；没匹配到用默认阈值 */
  tiers: PoolTier[]
  /** 多久检查一次监控账号的额度（秒） */
  checkSeconds: number
}

export interface PoolMonitored {
  id: string
  name: string
  remaining: number | null
  limit: number | null
  remainingPct: number | null
  usedPct: number | null
  /** 这个账号实际命中的阈值（额度档位命中或默认） */
  metric?: PoolMetric
  pct?: number
  healthy: boolean
  why: string
}

export interface PoolUpstreamStats {
  checkedAt: number
  healthy: number
  target: number
  metric: PoolMetric
  pct: number
  tiers: PoolTier[]
  monitored: PoolMonitored[]
  added: Array<{ id: string; hint: string }>
  error: string
  live: boolean
}

export interface PoolSnapshot {
  path: string
  upstreams: Record<string, PoolUpstreamConf>
  tokens: PoolBackupToken[]
  monitored: Record<string, string[]>
  stats: Record<string, PoolUpstreamStats>
  events: Array<{ ts: number; slug: string; level: string; text: string }>
}

export interface PoolCheckResult {
  slug: string
  ok: boolean
  healthy?: number
  target?: number
  error?: string
  monitored?: PoolMonitored[]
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
    // < 0 = 折扣变大 = 压价（有风险，黄）
    return (deltaPp ?? 0) > 0 ? "success" : "warning"
  }
  return "secondary"
}
