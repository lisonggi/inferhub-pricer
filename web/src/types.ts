export type Mode = "dry" | "live"

/** 手动价的有效期：倒计时 / 到某个时刻 / 永久。 */
export interface ManualValidity {
  mode: "countdown" | "until" | "permanent"
  minutes?: number
  until?: number
}

export interface Status {
  ok: boolean
  version: string
  demo?: boolean
  rev?: number
  configPath?: string
  dataDir?: string
  hasKey: boolean
  keyMasked: string
  dryRun: boolean
  autoRun: boolean
  intervalSeconds: number
  nextRunIn: number | null
  /** 下一轮的计划时间（绝对秒级时间戳）：前端自己倒数，不用等轮询 */
  nextRunAt?: number | null
  /** 上一轮跑完的时刻（倒计时就是从这一刻 + 间隔算的） */
  lastRunAt?: number | null
  /** 实时定价：没有"轮"，撮合簿一变就重算 */
  realtime?: boolean
  realtimeStats?: {
    running: boolean
    stats: {
      ticks: number
      evaluated: number
      writes: number
      errors: number
      lastTickAt: number | null
      lastTickMs: number | null
      latencyMs: number | null
    }
    ages?: { catalog: number | null; asks: number | null; sales: number | null }
  } | null
  /** 我自己的余额（5 秒一刷） */
  balances?: Record<string, string>
  /** 收入速率：5 秒一刷，不再只有跑一轮才更新 */
  income?: IncomeFields
  /** 我的数据是什么时候读的 / 现在多旧（秒） */
  mineTs?: number | null
  mineAge?: number | null
  /** 撮合簿（决策用的那本）是什么时候读的：deskAge 每秒会变，界面自己走 */
  deskTs?: number | null
  deskAge?: number | null
  deskTicks?: number
  deskPatched?: number
  /** 账号池：总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分（10 秒一刷） */
  accounts?: PoolSummary
  accountsAge?: number | null
  /**
   * 我能挂单的平台（平台切换器用它）：slug / 前缀 / 模型数 / 当前策略组合。
   * 多平台各认各的：决策、分析、账号管理都按这一个 slug 过滤。
   */
  upstreams?: PlatformInfo[]
  running?: boolean
  job?: "idle" | "running" | "done" | "error"
  failStreak?: number
  /** 停售/恢复后台任务的进度（一键全部要发 N 次请求） */
  sell?: {
    state: "idle" | "running" | "done" | "error"
    total: number
    done: number
    enabled: boolean
    error?: string | null
  }
  lastMode: Mode | null
  lastTs: number | null
  lastSummary: Summary | null
  seq: number
}

/** 账号池里的一个类别（在售 / 冷却 / 失效 / 耗尽 / 全部）。 */
export type PoolCat = "onsale" | "cooling" | "invalid" | "drained" | "all"

/** 一个即将解冻的账号（冷却/耗尽），点开账号池条时列出。 */
export interface PoolThaw {
  id: string
  name: string
  kind: "cooling" | "drained"
  /** epoch 秒 */
  until: number
  /** 剩余额度（null = 没读数） */
  remaining?: number | null
  /** 总积分（null = 没读数） */
  limit?: number | null
}

/**
 * 账号池：总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分。
 *
 * 计数是平台自己的口径（`/publisher/pool` 的 totals）；剩余积分按**每个账号的全部
 * 额度窗口**加起来（`/publisher/providers/usage-windows`）。`remaining.*` 为 null = 没读数。
 * 总共积分 = 在售 + 冷却 + 失效（耗尽理论上没有分，按 0 算，不进 all）。
 */
export interface PoolSummary {
  ts: number | null
  total: number
  /** 在售 = 平台判定的 routable（启用 + 有效 + 没耗尽 + 不在冷却） */
  onsale: number
  valid: number
  invalid: number
  /** 被平台停用、等额度重置 */
  drained: number
  /** 短暂失败冷却中（cooldownUntil 还没到） */
  cooling: number
  unchecked: number
  /** 最近一批冷却账号的解冻时间（epoch 秒；null = 没有） */
  coolingUntil: number | null
  /** 最近一批耗尽账号的解冻/重置时间（epoch 秒；null = 没有） */
  drainedUntil: number | null
  /** 冷却/耗尽账号的解冻时间列表（按 until 升序） */
  thaws: PoolThaw[]
  remaining: Record<PoolCat, number | null>
  limit: Record<PoolCat, number | null>
  pct: Record<PoolCat, number | null>
  readings: Record<PoolCat, number>
  upstreams: Array<{
    slug: string
    total: number
    onsale: number
    valid: number
    invalid: number
    drained: number
    cooling: number
    coolingUntil?: number | null
    drainedUntil?: number | null
    thaws?: PoolThaw[]
    remaining: number | null
    limit: number | null
    pct: number | null
    readings: number
    /** 这个平台的账号是不是"全部模型都开着"（是 -> 某模型可用账号数 = 在售账号数） */
    allModelsOn?: boolean
    /** 这个平台、每一类各自的剩余积分（`null` = 那一类没有读数，别当 0） */
    byCat?: Record<PoolCat, { remaining: number | null; limit: number | null; pct: number | null; readings: number }>
  }>
}

/** 策略组合：基准档位 × 动作 × 幅度（后端唯一真源，前端只负责显示和选择）。 */
export type StrategyTarget = "high" | "ref" | "low"
export type StrategyAction = "raise" | "match" | "cut"
export type StrategyUnit = "pct" | "tier"

export interface StrategyCombo {
  strategy_target: StrategyTarget
  strategy_action: StrategyAction
  strategy_unit: StrategyUnit
}

/** 条件策略的一条规则：当某个对手档位满足条件时，采用一个策略组合。 */
export type RuleMarket = "low" | "ref" | "high"
export type RuleMetric = "pct" | "count"
export type RuleOp = "gt" | "gte" | "lt" | "lte" | "eq" | "between"

export interface StrategyRuleWhen {
  /** low/ref/high = 对手档位（最便宜档 / 主力档 / 最贵档） */
  market: RuleMarket
  /** pct（默认）= 该档位的折扣 %；count = 该档位上了多少个号（整数） */
  metric?: RuleMetric
  op: RuleOp
  /** 单值比较（gt/gte/lt/lte/eq）时使用；count 维度单位是个 */
  value?: number
  /** 区间（between，含端点）时使用 */
  min?: number
  max?: number
}

export interface StrategyRuleThen {
  target: StrategyTarget
  action: StrategyAction
  unit: StrategyUnit
}

export interface StrategyRule {
  id?: string
  when: StrategyRuleWhen
  then: StrategyRuleThen
}

export interface RuleConflict {
  a: number
  b: number
  text: string
}

export interface ScopeStrategyBase {
  ownCombo: boolean
  /** 单独设的默认组合（follow 时为 null） */
  combo: StrategyCombo | null
  /** 上级的默认组合（关掉"单独设默认组合"时会继承它） */
  parentCombo: StrategyCombo
  /** 当前实际生效的默认组合（自己的或继承来的） */
  effectiveCombo: StrategyCombo
  comboLabel: string
  ownRules: boolean
  /** 单独设的规则（继承时为 null） */
  rules: StrategyRule[] | null
  /** 当前实际生效的规则（自己的或继承来的） */
  effectiveRules: StrategyRule[]
  rulesSource: "model" | "upstream" | "global"
  conflicts: RuleConflict[]
}

export interface StrategyScopeGlobal {
  combo: StrategyCombo
  comboLabel: string
  rules: StrategyRule[]
  conflicts: RuleConflict[]
}

export interface StrategyScopeUpstream extends ScopeStrategyBase {
  slug: string
}

export interface StrategyScopeModel extends ScopeStrategyBase {
  model: string
  slug: string
  defaultSource: "model" | "upstream" | "global"
}

export interface StrategySettings {
  global: StrategyScopeGlobal
  upstreams: Record<string, StrategyScopeUpstream>
  models: Record<string, StrategyScopeModel>
  knownUpstreams: string[]
  knownModels: string[]
}

/**
 * 一个平台（upstream）的摘要：平台切换器用它。
 * `strategy` 是它当前实际生效的组合，`strategyOwn` = 是否单独设过（没设过就跟全局）。
 */
export interface PlatformInfo {
  slug: string
  /** 模型名前缀（cbcn / ocg）：行里的 model = `prefix/upstreamModelId` */
  prefix: string
  label: string
  /** 这个平台下我有多少行（挂单 / 停售都算） */
  models: number
  strategy: StrategyCombo
  strategyLabel?: string
  strategyOwn: boolean
}

export interface Summary {
  examined: number
  changed: number
  calls: number
  duration: number
  would_change: number
  holds: number
  skips?: number
  dump_alerts: number
  verified?: number
  mismatch?: number
  /** 我最近窗口内一共成交多少笔（所有模型合计） */
  salesWindow?: number
  /** 上一次运行（自动跑 / 刷新）到现在赚了多少 USD（没有可比起点时为 null） */
  incomeUsd?: number | null
  /** 平台累计收入（余额口径，USD） */
  incomeTotal?: number | null
  /** 这一段的平均每秒收入（USD/秒）；null = 还没有可比的起点 */
  incomePerSecond?: number | null
  /** 这一段有多长（秒） */
  incomeSpan?: number
  /** 上一次运行的时刻（unix 秒） */
  incomeAt?: number | null
}

/** 一行决策。价格字段都附带对应的折扣百分比（*PctOff），界面以折扣为主、价格为辅。 */
export interface Row {
  model: string
  slug: string
  uuid: string
  official: number
  myPctOff: number | null
  myPrice: number | null
  floor: number | null
  floorPctOff: number | null
  /** 最低合法价那一档的家数（已扣掉我自己） */
  floorUnits: number | null
  depth: number | null
  /** 对手簿里的卖家总数（已扣掉我、已剔恶意竞价） */
  sellers: number | null
  /** 这个模型上一次成交是多少秒前（null = 最近没成交） */
  lastSaleAgo: number | null
  /** 这个模型最近窗口内我成交了多少笔（不是所有模型合计） */
  farmSales: number | null
  /**
   * 这个模型累计给我赚了多少 USD。
   * 口径：自本机开始记录成交流水起（平台没有"按模型的收入"接口，只能逐行累加流水）。
   */
  incomeTotal: number | null
  second: number | null
  secondPctOff: number | null
  marketMin: number | null
  marketMinPctOff: number | null
  lastRate: number | null
  lastRatePctOff: number | null
  /** 市场主力档（跳过零星小档）：定价就是相对它来定的 */
  refPrice: number | null
  refPctOff: number | null
  /** 主力档那一档有几家 */
  refUnits: number | null
  /** 比主力档更便宜、但只是零星几家的卖家数（跟价机器人/僵尸挂单） */
  thinUnits: number | null
  /** 这个模型当前生效的最高折扣 */
  maxPctOff: number | null
  /** 最高折扣是哪来的：model = 这个模型单独设的 / global = 用全局值 */
  maxPctOffSource: "model" | "global" | null
  /** 这个模型当前生效的最低折扣（最贵那一端） */
  minPctOff: number | null
  /** 最低折扣是哪来的：model = 这个模型单独设的 / global = 用全局值 */
  minPctOffSource: "model" | "global" | null
  /** 自我学习：这个模型在各个价位上的实测成交（如 "81.0:2单/1.3h 82.0:0单/0.6h"） */
  learned: string
  /** 我在这一档挂了几个号（这一拍从我这份挂单里扣掉的家数） */
  myUnits: number
  /** 我在这个平台在售（能接单）的账号数 —— 决策扣自己用的就是它（平台实时给的） */
  onsaleUnits: number | null
  /** 跟我在同一价位上的对手有几家（空 = 不知道：簿没刷新到我的价，或这一档拆不开） */
  rivalsAtMine: number | null
  /** 簿里现价那一档是不是我的块：true = 在 / false = 簿里没有我 / null = 说不准 */
  bookSynced: boolean | null
  /** 每 100 个号 30 分钟成交几笔（判断"卖得动"的尺度；没有挂单量时为 null） */
  salesPer100: number | null
  /** 我这个模型的成交速率（笔/分钟） */
  salesRate: number | null
  action: "set" | "hold" | "skip"
  reason: string
  /** 原因分类：action / safety / paused / capped / info（界面靠它上色，别按码分支） */
  reasonKind: "action" | "safety" | "paused" | "capped" | "info"
  /** 决策原因的中文整句 —— 界面只显示这个，别显示 reason 代码 */
  reasonText: string
  /** 这一行的决策是拿什么时刻读到的数据算的（epoch 秒）—— 决策永远用当轮现读的数据 */
  dataAt: number | null
  /** 现在在不在熔断期里（只有它为真，「解除熔断」才有东西可解） */
  halted: boolean
  /** 有人砸价、我不跟（不是熔断，解除也没用） */
  dumping: boolean
  /** 「动作」列那一格短词：改价 / 熔断 / 防砸价 / 额度用完 / 价格异常 / 数据过期 / 封顶 / 停售 / 已对齐 / 手动锁 / 不动 */
  actionLabel: string
  /** 这一行现在处于什么状态（持续的）：已对齐 / 手动锁 / 熔断 / 停售 / 防砸价 / 额度用完 / 未上架 / 改价（由后端原因码派生） */
  stateLabel: string
  /** 手动价的有效期到点时间（epoch 秒）：这段时间引擎不覆盖你亲手定的价；空 = 没锁（或永久） */
  manualUntil: number | null
  /** 手动价是不是永久有效（true = 只能点「解锁」才恢复策略） */
  manualPermanent: boolean
  /** 这一行用的策略组合：基准档位·动作·幅度（如 主力档·压价·相邻档） */
  strategyLabel: string | null
  /** 策略组合来自哪一层：model = 单模型 / upstream = 平台 / global = 全局 */
  strategySource: string
  /** 命中的条件规则是第几条（从 1 开始）；空 = 没命中规则，用默认组合 */
  strategyRule: number | null
  /** 这个组合该落在哪一格（折扣 %）：决策就是往它对齐 */
  anchorPctOff: number | null
  capped: boolean
  /** 这个模型我现在有没有在卖（停售 = false） */
  modelEnabled: boolean
  /** 停售到点时间（秒级时间戳） */
  pauseUntil: number | null
  /** 停售那一刻的市场主力档（折扣 %） */
  pauseRefPct: number | null
  /** 市场回来多少 pp（>0 = 对手把价抬回去了） */
  pauseGainedPp: number | null
  /** 还差多少 pp 才算恢复 */
  pauseNeedPp: number | null
  /** 回升够了没 —— 阈值由后端 pause 模块决定，前端不再自己比 0.1 */
  pauseReady: boolean | null
  /** 非空 = 平台永久拒绝自动恢复（如「本账号套餐不提供这个模型」），只能手动点「立即恢复」 */
  pauseBlocked: string | null
  note: string
  targetPctOff: number | null
  targetPrice: number | null
  deltaPp: number | null
  written?: boolean
  /** 改价前的折扣（已下发才有），便于界面显示 "97.7% → 97.1%" */
  prevPctOff?: number | null
  writeError?: string
}

/** 收入速率（USD/秒；span = 这一段有多长） */
export interface IncomeFields {
  perSecond: number | null
  usd: number | null
  total: number | null
  span: number
  at: number | null
  source?: string
}

/** /api/mine：我自己的数据（余额 / 收益 / 我的报价 / 收入速率） */
export interface MineSnapshot {
  ts: number
  balances: Record<string, string>
  upstreams: Array<Record<string, unknown>>
  totals: Record<string, unknown>
  asks: Record<string, Record<string, number | null>>
  income: IncomeFields
}

export interface Snapshot {
  ts: number | null
  mode: Mode | null
  rows: Row[]
  summary: Summary | null
  /** 这份快照对应的服务端版本号（用来判断是不是最新的） */
  rev?: number
  live_requested?: boolean
  upstreams?: string[]
  /** true = 一轮还在跑，这份快照是中途推出来的 */
  partial?: boolean
}

export interface LogLine {
  seq: number
  ts: string
  level: "info" | "warn" | "error" | "decision"
  msg?: string
  [k: string]: unknown
}

export interface Config {
  api_key: string
  has_key: boolean
  dry_run: boolean
  auto_run: boolean
  /** 策略组合：基准档位（最贵档/主力档/最便宜档）× 动作（抬价/同价/压价）× 幅度（0.1pp/相邻档） */
  strategy_target: "high" | "ref" | "low"
  strategy_action: "raise" | "match" | "cut"
  strategy_unit: "pct" | "tier"
  /**
   * 每个平台各自的默认组合（`{"codebuddy-cn": "ref:match:pct"}`）。
   * 没写进这张表的平台用上面的全局三个值；改一个平台不会动另一个平台。
   */
  upstream_strategy?: Record<string, string>
  /** 条件策略规则 + 单模型默认组合（由「条件策略」弹窗设置，普通参数面板不显示） */
  strategy_rules?: {
    global?: StrategyRule[]
    upstreams?: Record<string, StrategyRule[]>
    models?: Record<string, StrategyRule[]>
    model_default?: Record<string, string>
  }
  interval_seconds: number
  base_url: string
  upstreams: string[]
  only_models: string[]
  exclude_models: string[]
  max_pct_off: number
  min_pct_off: number
  /** 单模型的折扣范围（在「挂单决策」页设置；没设过的模型用上面两个全局默认值） */
  model_max_pct_off?: Record<string, number>
  model_min_pct_off?: Record<string, number>
  min_price_pct_of_official: number
  suspicious_price_pct_of_official: number
  max_requests_per_minute: number
  transport?: "auto" | "urllib" | "curl"
  insecure_tls?: boolean
  /** SOCKS5 代理：socks5://user:pass@host:port；留空 = 直连 */
  proxy_url?: string
  verify_writes?: boolean
  webhook_url: string
  log_file?: string
  state_file?: string
  [k: string]: unknown
}

/** 后端 /api/schema 下发的参数描述 —— 前端参数面板完全由它驱动，不再手写一份 */
export type FieldKind = "int" | "float" | "float?" | "bool" | "str" | "select" | "list" | "map"

export interface SchemaField {
  key: string
  group: string
  kind: FieldKind
  label: string
  hint: string
  default: unknown
  min: number | null
  max: number | null
  step: number | null
  suffix: string
  options: { value: string; label: string }[]
  secret: boolean
}

export interface Schema {
  groups: { id: string; title: string; desc: string }[]
  fields: SchemaField[]
  /** 平台接受的 pctOff 网格（唯一真源在后端 price.py，前端不许硬编码） */
  grid?: { min: number; max: number; tick: number }
}

export interface MarketRow {
  model: string
  family: string
  officialIn: number | null
  officialOut: number | null
  floorIn: number
  floorOut: number | null
  floorPctOff: number | null
  /**
   * 公开目录里**不同价位**的个数（已扣掉我那一档）。
   * ⚠ 这个接口按价位聚合，不给「同一价位有几个卖家」—— 所以这里没有"家数"。
   */
  levels: number
  /** 我的 pctOff（能定位到我的报价时才有；公开行情里已经把我那一档摘掉） */
  myPctOff: number | null
  second: number | null
  secondPctOff: number | null
  maxAskIn: number
  spreadX: number | null
  lastRate: number | null
  lastRatePctOff: number | null
  /** 全市场 24h 成功请求数（所有卖家合计，来自平台 /pricing/usage；不是我自己的成交） */
  marketRequests?: number
  /** 全市场 24h 输入 token（含缓存） */
  marketInputTokens?: number
  /** 全市场 24h 输出 token */
  marketOutputTokens?: number
  supportsCache: boolean
  modality: string | null
  flag: "" | "dump" | "outlier"
}

export interface MarketSnapshot {
  ts: number
  /** 平台那一帧自己的时间戳（毫秒）；null = 还没收到过推送 */
  marketTs?: number | null
  age: number | null
  error: string
  refreshing?: boolean
  attempts?: number
  stats: { models: number; dump: number }
  rows: MarketRow[]
}

/** 全市场 24h 用量（按模型 slug）：挂单与决策页默认按它排序。 */
export interface MarketUsage {
  requests: number
  inputTokens: number
  outputTokens: number
}

export interface AccountInfo {
  ok: boolean
  id?: string
  demo?: boolean
  email?: string
  displayName?: string | null
  status?: string
  roles?: string[]
  balances?: Record<string, string>
}

export interface Job {
  state: "idle" | "running" | "done" | "error"
  startedAt: number | null
  finishedAt: number | null
  live: boolean
  error: string | null
  result?: Summary
}

/** 分析面板：窗口 + 每个模型的实际销量/收入/单价 + 现在的位置。 */
export type AnalysisWindow = "24h" | "7d" | "30d" | "all"

export type AnalysisVerdict =
  | "selling"
  | "no_demand"
  | "too_expensive"
  | "borderline"
  | "not_listed"
  | "paused"
  | "unknown"

export interface AnalysisModelRow {
  model: string
  upstream: string
  label: string
  /** 这个窗口里的成交笔数 */
  reqs: number | null
  /** 收入（USDC） */
  earnings: number
  tokensIn: number
  tokensOut: number
  tokens: number
  /** 实际卖出单价（$/Mtok）= 收入 / token；没有 token 就是 null */
  unitPrice: number | null
  myPct: number | null
  refPct: number | null
  floorPct: number | null
  /** 我的折扣 - 主力档（pp）：> 0 = 我比主力便宜 */
  gapPp: number | null
  /** 对手家数（已扣掉我自己） */
  sellers: number | null
  /** 这个上游在售的账号数（平台口径） */
  onsale: number | null
  /** 在售账号的平均剩余额度 % */
  quota: number | null
  /** 现在在不在撮合簿里（false = 没挂单） */
  inPool: boolean
  /** 我自己停售了这个模型 */
  paused: boolean
  verdict: AnalysisVerdict
}

export interface AnalysisTotals {
  window: AnalysisWindow
  earnings: number
  reqs: number
  tokens: number
  unitPrice: number | null
  models: number
  selling: number
  idle: number
  expensive: number
  notListed: number
  paused: number
}

export interface Analysis {
  ok: boolean
  ts: number
  window: AnalysisWindow
  /** 只看这一个平台时是哪条上游；null = 全部平台 */
  upstream?: string | null
  /** 读分析数据失败时的说明（面板仍然显示上一份，不会空掉） */
  error: string
  totals: AnalysisTotals
  models: AnalysisModelRow[]
}

/** 时间线上的一个采样点（来自决策日志；日志只在结论变化时写，所以是稀疏采样）。 */
export interface TimelinePoint {
  /** 秒级时间戳（桶的起点） */
  t: number
  /** 我最近窗口（默认 30 分钟）的成交笔数 */
  n: number
  sellers?: number | null
  /** 成交速率（笔/分钟） */
  rate?: number | null
  /** 我的挂单价（$/Mtok） */
  my?: number | null
  /** 市场最便宜档（$/Mtok） */
  floor?: number | null
  myPct?: number | null
  floorPct?: number | null
  /** 我的折扣 − 最便宜档折扣（pp）：> 0 = 我比最便宜档便宜 */
  gapPp?: number | null
}

export interface TimelineModel {
  model: string
  points: number
  /** 最后一个点是多少秒前 */
  last: number
  /** 最后一个点的成交笔数（用来排「谁最活跃」） */
  n: number
}

export interface AnalysisTimeline {
  ok: boolean
  ts: number
  hours: number
  /** null = 全部模型合计 */
  model: string | null
  /** 日志实际覆盖到哪（比请求的窗口短就是日志不够长） */
  coverage: { from: number | null; to: number | null }
  rows: TimelinePoint[]
  models: TimelineModel[]
}

