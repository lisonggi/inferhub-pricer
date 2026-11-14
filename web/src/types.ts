export type Mode = "dry" | "live"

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
  running?: boolean
  job?: "idle" | "running" | "done" | "error"
  failStreak?: number
  /** 自动校准的后台任务（长时间没卖出去 / 判定没号的格子，定期重新量一次「我挂出了几家」） */
  probe?: {
    state: "idle" | "running" | "done" | "error"
    model: string | null
    startedAt: number | null
    finishedAt: number | null
    result?: { k: number | null; agree: boolean } | null
    error?: string | null
  }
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
  /** 最低价那一档的「对手」家数（已剔除我自己的账号） */
  rivalUnits: number | null
  depth: number | null
  supply: number | null
  /** 我这个模型的有效供给：真能卖这个模型的账号数（不看累计计数，看撮合簿 + 成交流水） */
  myUnits: number | null
  /** 供给是怎么判出来的：measured=双向差分实测 / sold=最近真成交 / no-book=平台没挂我的单 / estimate=估算 */
  myUnitsSource: "measured" | "sold" | "no-book" | "estimate" | "routable0" | null
  /** 这个模型上一次成交是多少秒前（null = 最近没成交） */
  lastSaleAgo: number | null
  /** 这个模型最近窗口内我成交了多少笔（不是所有模型合计） */
  farmSales: number | null
  /**
   * 这个模型累计给我赚了多少 USD。
   * 口径：自本机开始记录成交流水起（平台没有"按模型的收入"接口，只能逐行累加流水）。
   */
  incomeTotal: number | null
  /** 我比公开最低价还便宜、撮合簿里却没有我这一档（= 平台没挂我的卖单） */
  unlisted: boolean | null
  /** 连续多少轮处于上面那个状态 */
  unlistedRounds: number | null
  /** 该模型上我挂着的账号数（upstream 级口径，仅供参考） */
  myModelEnabled: number | null
  myUnitsTotal: number | null
  /** 该 upstream 当前能接单的账号数 */
  routable: number | null
  /** 对手供给 ÷ 我的有效供给（倍数） */
  rivalOver: number | null
  /** 对手是否明显比我多 -> 让价；否则同价 */
  rivalHeavy: boolean | null
  /** 撮合簿里我这一档一共几家（含对手） */
  slotCount: number | null
  /** 这个供给数是怎么测出来的 */
  slotMethod: string
  /** 这个数是多少秒前测的 */
  slotAge: number | null
  /** 这个数已陈旧，该重新复核 */
  slotStale: boolean | null
  second: number | null
  secondPctOff: number | null
  marketMin: number | null
  marketMinPctOff: number | null
  lastRate: number | null
  lastRatePctOff: number | null
  avgPriceIn: number | null
  /** 市场主力价（跳过零星小档）：定价就是相对它来定的 */
  refPrice: number | null
  refPctOff: number | null
  /** 主力价那一档有几家 */
  refUnits: number | null
  /** 比主力价更便宜、但只是零星几家的卖家数（跟价机器人/僵尸挂单） */
  thinUnits: number | null
  /** 这个模型当前生效的最高折扣 */
  maxPctOff: number | null
  /** 最高折扣是哪来的：model = 这个模型单独设的 / global = 用全局值 */
  maxPctOffSource: "model" | "global" | null
  /** 我的成交占市场成交的比例（0~1） */
  share: number | null
  /** 产能利用率（1 = 全卖光）；这是"该涨价"的主信号 */
  util: number | null
  /** 对手跟降倾向（0~1）；高说明我一降价他就跟，价格战打不得 */
  follow: number | null
  /** 我这个模型的成交速率（笔/分钟） */
  salesRate: number | null
  /** 试价：刚改过一次价，正在观察窗内（"pending" = 还在观察） */
  trial: string
  /** 试价观察窗到点时间（epoch 秒）：到点按成交判断这次改价有没有用；空 = 没在观察 */
  trialUntil: number | null
  /** 产能是否吃满（有号被抽干 / 额度见底） */
  capacityFull: boolean | null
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
  /** 「动作」列那一格短词：改价 / 熔断 / 防砸价 / 额度用完 / 价格异常 / 数据过期 / 封顶 / 停售 / 已对齐 / 手动锁 / 试价中 / 观察中 / 不动 */
  actionLabel: string
  /** 这一行现在处于什么状态（持续的）：已对齐 / 试价中 / 手动锁 / 观察中 / 没货 / 冷却 / 熔断 / 停售 / 防砸价 / 额度用完 / 未上架 / 改价（由后端原因码派生） */
  stateLabel: string
  /** 手动价的锁定期到点时间（epoch 秒）：这段时间引擎不覆盖你亲手定的价；空 = 没锁 */
  manualUntil: number | null
  /** 这一行用的档位：惜售 / 稳价 / 抢单 / 压价 / 清仓 */
  strategyLabel: string | null
  /** 这个档位该落在哪一格（折扣 %）：决策就是往它对齐 */
  anchorPctOff: number | null
  capped: boolean
  /** 这个模型我现在有没有在卖（停售 = false） */
  modelEnabled: boolean
  /** 停售到点时间（秒级时间戳） */
  pauseUntil: number | null
  /** 停售那一刻的市场主力价（折扣 %） */
  pauseRefPct: number | null
  /** 市场回来多少 pp（>0 = 对手把价抬回去了） */
  pauseGainedPp: number | null
  /** 还差多少 pp 才算恢复 */
  pauseNeedPp: number | null
  /** 回升够了没 —— 阈值由后端 pause 模块决定，前端不再自己比 0.1 */
  pauseReady: boolean | null
  note: string
  targetPctOff: number | null
  targetPrice: number | null
  deltaPp: number | null
  written?: boolean
  /** 改价前的折扣（已下发才有），便于界面显示 "97.7% → 97.1%" */
  prevPctOff?: number | null
  writeError?: string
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
  /** 卖法（档位）：shy 惜售 / steady 稳价 / fast 抢单 / push 压价 / clear 清仓 */
  strategy: string
  interval_seconds: number
  base_url: string
  upstreams: string[]
  only_models: string[]
  exclude_models: string[]
  model_overrides: Record<string, Record<string, unknown>>
  supply_metric: "floor" | "total" | "tier" | "both"
  match_floor_units_max: number
  match_supply_max: number
  match_depth_max: number
  undercut_pct: number
  min_undercut_pct: number
  keep_cheapest_edge_pct: number
  tie_band_pct: number
  deadband_pct: number
  max_step_pp: number
  min_pct_off: number
  max_pct_off: number
  min_price_pct_of_official: number
  min_price_abs: Record<string, number>
  suspicious_price_pct_of_official: number
  dump_outlier_ratio: number
  no_competitor_pct_off: number | null
  low_quota_pct: number
  price_basis: "input" | "output" | "blended"
  manage_unlisted: boolean
  skip_when_no_capacity: boolean
  max_requests_per_minute: number
  transport?: "auto" | "urllib" | "curl"
  insecure_tls?: boolean
  cooldown_seconds_per_model: number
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
  floorUnits: number
  tier: number
  supply: number
  myUnits: number | null
  mineRemoved: number
  second: number | null
  secondPctOff: number | null
  maxAskIn: number
  spreadX: number | null
  lastRate: number | null
  lastRatePctOff: number | null
  supportsCache: boolean
  modality: string | null
  flag: "" | "dump" | "outlier"
}

export interface MarketSnapshot {
  ts: number
  age: number | null
  error: string
  refreshing?: boolean
  attempts?: number
  stats: { models: number; dump: number; tierGt1: number }
  rows: MarketRow[]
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
