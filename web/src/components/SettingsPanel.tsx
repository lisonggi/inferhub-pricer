/**
 * 参数面板：完全由 /api/schema 驱动 —— 加一个参数只改后端 SPECS，这里不用动。
 *
 * 左侧是分组，右侧是该组的字段；顶部说清「改了什么、要不要保存」。
 */
import { useMemo, useState } from "react"
import { Check, KeyRound, RotateCcw } from "lucide-react"

import { Button } from "@/components/ui/button"
import { api } from "@/lib/api"
import { cn } from "@/lib/utils"
import type { Config, Schema, SchemaField } from "@/types"

interface Props {
  cfg: Config | null
  schema: Schema | null
  dirty: boolean
  saving: boolean
  onChange: (patch: Partial<Config>) => void
  onSave: () => void
  onReset: () => void
  onSetKey: (key: string, value: string) => void
}

export function SettingsPanel({ cfg, schema, dirty, saving, onChange, onSave, onReset, onSetKey }: Props) {
  const [group, setGroup] = useState<string | null>(null)
  const [keys, setKeys] = useState<Record<string, string>>({})
  const [testing, setTesting] = useState(false)
  const [tested, setTested] = useState<{ ok: boolean; text: string } | null>(null)
  // 数字字段的"正在打的字"：允许中间态（空、半截、越界），越界时给提示而不是吞掉
  const [draft, setDraft] = useState<Record<string, string>>({})

  const groups = useMemo(() => {
    if (!schema) return []
    return schema.groups
      .map((g) => ({ ...g, fields: schema.fields.filter((f) => f.group === g.id && !f.secret) }))
      .filter((g) => g.fields.length > 0)
  }, [schema])

  const active = group ?? groups[0]?.id ?? null
  const current = groups.find((g) => g.id === active)
  const secrets = schema?.fields.filter((f) => f.secret) ?? []

  if (!cfg || !schema) {
    return <div className="flex-1 px-4 py-10 text-center text-[12px] text-muted-foreground">正在读取参数…</div>
  }

  const valueOf = (f: SchemaField) => cfg[f.key]
  const outOfRange = (f: SchemaField, raw: string): boolean => {
    if (f.kind !== "int" && f.kind !== "float" && f.kind !== "float?") return false
    const n = Number(raw)
    if (raw.trim() === "" || Number.isNaN(n)) return raw.trim() !== ""
    return (f.min !== null && n < f.min) || (f.max !== null && n > f.max)
  }

  const setValue = (f: SchemaField, raw: string | boolean) => {
    let v: unknown = raw
    if (f.kind === "int" || f.kind === "float" || f.kind === "float?") {
      // 先把字留在输入框里，越界就不往下传（并给提示）
      setDraft((d) => ({ ...d, [f.key]: String(raw) }))
      if (outOfRange(f, String(raw))) return
      v = String(raw) === "" ? null : Number(raw)
      if (typeof v === "number" && Number.isNaN(v)) return
    }
    if (f.kind === "list") {
      v = String(raw)
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean)
    }
    onChange({ [f.key]: v } as Partial<Config>)
  }

  const input = (f: SchemaField) => {
    const v = valueOf(f)
    if (f.kind === "bool") {
      return (
        <input
          type="checkbox"
          className="h-4 w-4 accent-[hsl(var(--primary))]"
          checked={!!v}
          onChange={(e) => setValue(f, e.target.checked)}
          aria-label={f.label}
        />
      )
    }
    if (f.kind === "select") {
      return (
        <select
          value={String(v ?? "")}
          onChange={(e) => setValue(f, e.target.value)}
          className="h-7 w-full rounded-sm border border-input bg-background px-1.5 text-[12px] focus-visible:border-primary"
          aria-label={f.label}
        >
          {f.options.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      )
    }
    if (f.kind === "list") {
      return (
        <input
          value={Array.isArray(v) ? (v as string[]).join(", ") : String(v ?? "")}
          onChange={(e) => setValue(f, e.target.value)}
          placeholder="逗号分隔"
          className="h-7 w-full rounded-sm border border-input bg-background px-1.5 text-[12px] focus-visible:border-primary"
          aria-label={f.label}
        />
      )
    }
    if (f.kind === "map") {
      return (
        <input
          value={typeof v === "object" && v !== null ? JSON.stringify(v) : String(v ?? "")}
          onChange={(e) => {
            try {
              onChange({ [f.key]: JSON.parse(e.target.value) } as Partial<Config>)
            } catch {
              /* 允许中间态不合法，保存时后端会校验 */
            }
          }}
          placeholder={
            f.key === "upstream_strategy"
              ? '{"codebuddy-cn": "steady", "opencode-go": "fast"}'
              : '{"模型": 99.9}'
          }
          className="num h-7 w-full rounded-sm border border-input bg-background px-1.5 text-[11px] focus-visible:border-primary"
          aria-label={f.label}
        />
      )
    }
    const text = draft[f.key] ?? (v === null || v === undefined ? "" : String(v))
    if (f.kind === "str") {
      // 文本类（AI 目标一句话 / URL / 模型名）：左对齐、不要数字输入法
      return (
        <input
          type="text"
          value={text}
          onChange={(e) => onChange({ [f.key]: e.target.value } as Partial<Config>)}
          placeholder={f.default === null || f.default === undefined ? "" : String(f.default)}
          className="h-7 w-full rounded-sm border border-input bg-background px-1.5 text-[11px] focus-visible:border-primary"
          aria-label={f.label}
        />
      )
    }
    const bad = outOfRange(f, text)
    return (
      <div className="flex flex-col gap-0.5">
        <div className="flex items-center gap-1">
          <input
            type="text"
            inputMode="decimal"
            value={text}
            onChange={(e) => setValue(f, e.target.value)}
            onBlur={() =>
              setDraft((d) => {
                const next = { ...d }
                delete next[f.key]
                return next
              })
            }
            className="num h-7 w-full rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
            aria-label={f.label}
            aria-invalid={bad}
            aria-describedby={bad ? `hint-${f.key}` : undefined}
          />
          {f.suffix && <span className="shrink-0 text-[10px] text-muted-foreground">{f.suffix}</span>}
        </div>
        {bad && (
          <span id={`hint-${f.key}`} role="alert" className="text-[10px] text-destructive">
            超出范围（{f.min ?? "-∞"} ~ {f.max ?? "+∞"}），这个值不会被保存
          </span>
        )}
      </div>
    )
  }

  return (
    <section className="flex min-h-0 flex-1 flex-col">
      {/* 保存条 */}
      <div className="flex flex-wrap items-center gap-2 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        <span className={cn("font-medium", dirty ? "text-warning" : "text-muted-foreground")}>
          {dirty ? "有未保存的改动" : "参数已同步"}
        </span>
        <span className="text-muted-foreground">保存后下一轮决策即生效</span>
        <span className="ml-auto flex items-center gap-1.5">
          <Button size="sm" variant="ghost" className="h-6 px-2 text-[11px]" onClick={onReset} disabled={!dirty || saving}>
            <RotateCcw className="h-3 w-3" />
            还原
          </Button>
          <Button size="sm" className="h-6 px-2 text-[11px]" onClick={onSave} disabled={!dirty || saving}>
            <Check className="h-3 w-3" />
            保存
          </Button>
        </span>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-3 lg:flex-row">
        {/* 密钥（平台 key / AI key 各一张卡） */}
        {secrets.length > 0 && (
        <div className="flex flex-col gap-2 lg:w-[300px] lg:shrink-0">
        {secrets.map((f) => {
          const has = !!(cfg as unknown as Record<string, unknown>)[`has_${f.key}`]
          const draft = keys[f.key] ?? ""
          const isAi = f.key.startsWith("ai_")
          const isList = f.kind === "list"
          const listCount = isList && Array.isArray((cfg as unknown as Record<string, unknown>)[f.key])
            ? ((cfg as unknown as Record<string, unknown>)[f.key] as unknown[]).length
            : 0
          return (
            <div key={f.key} className="rounded-sm border border-border bg-card p-2.5">
              <div className="flex items-center gap-1.5 text-[11px] font-medium">
                <KeyRound className="h-3 w-3" />
                {f.label}
              </div>
              <p className="mt-1 text-[10px] leading-snug text-muted-foreground">{f.hint}</p>
              <div className="mt-2 flex gap-1">
                {isList ? (
                  <textarea
                    value={draft}
                    onChange={(e) => setKeys((m) => ({ ...m, [f.key]: e.target.value }))}
                    rows={3}
                    placeholder={has ? "已配置；粘贴新的可整体替换（一行一个）" : "一行一个 config 类型密钥"}
                    autoComplete="off"
                    spellCheck={false}
                    className="num w-full rounded-sm border border-input bg-background px-1.5 py-1 text-[11px] focus-visible:border-primary"
                    aria-label={f.label}
                  />
                ) : (
                  <input
                    type="password"
                    value={draft}
                    onChange={(e) => setKeys((m) => ({ ...m, [f.key]: e.target.value }))}
                    placeholder={has ? "已配置（粘贴新的可替换）" : "粘贴 key"}
                    autoComplete="off"
                    spellCheck={false}
                    className="num h-7 w-full rounded-sm border border-input bg-background px-1.5 text-[11px] focus-visible:border-primary"
                    aria-label={f.label}
                  />
                )}
                <Button
                  size="sm"
                  className="h-7 px-2 text-[11px]"
                  disabled={!draft.trim()}
                  onClick={() => {
                    onSetKey(f.key, draft.trim())
                    setKeys((m) => ({ ...m, [f.key]: "" }))
                  }}
                >
                  保存
                </Button>
              </div>
              <div className="mt-1.5 flex items-center gap-2 text-[10px] text-muted-foreground">
                <span className={has ? "text-up" : "text-warning"}>
                  {has ? (isList ? `已配置 ${listCount} 把` : "已配置") : "未配置"}
                </span>
                {isAi ? (
                  <button
                    type="button"
                    className="underline hover:text-foreground disabled:opacity-50"
                    disabled={!has || testing}
                    onClick={() => {
                      setTesting(true)
                      setTested(null)
                      api
                        .aiTest()
                        .then((r) =>
                          setTested({
                            ok: r.ok,
                            text: r.ok ? `通 · ${r.model} · ${r.ms}ms` : r.error || "失败",
                          })
                        )
                        .catch((e) => setTested({ ok: false, text: (e as Error).message }))
                        .finally(() => setTesting(false))
                    }}
                  >
                    {testing ? "测试中…" : "测一下"}
                  </button>
                ) : (
                  <span>dashboard → API Keys → kind 选 config</span>
                )}
              </div>
              {isAi && tested && (
                <p className={cn("mt-1 text-[10px]", tested.ok ? "text-up" : "text-destructive")}>
                  {tested.text}
                </p>
              )}
            </div>
          )
        })}
        </div>
        )}

        {/* 分组切换 */}
        <nav className="flex flex-wrap gap-1 lg:w-[150px] lg:shrink-0 lg:flex-col" aria-label="参数分组">
          {groups.map((g) => (
            <button
              key={g.id}
              type="button"
              onClick={() => setGroup(g.id)}
              aria-current={active === g.id}
              className={cn(
                "rounded-sm px-2 py-1 text-left text-[11px]",
                active === g.id ? "bg-accent text-accent-foreground" : "text-muted-foreground hover:text-foreground"
              )}
              title={g.desc}
            >
              {g.title}
            </button>
          ))}
        </nav>

        {/* 字段 */}
        <div className="min-w-0 flex-1">
          {current && (
            <>
              <h2 className="text-[12px] font-semibold">{current.title}</h2>
              <p className="mb-2 text-[10px] leading-snug text-muted-foreground">{current.desc}</p>
              <div className="grid gap-x-6 gap-y-2 sm:grid-cols-2">
                {current.fields.map((f) => (
                  <div key={f.key} className="flex flex-col gap-0.5">
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="text-[11px]">{f.label}</span>
                      <span className="num text-[9px] text-muted-foreground">{f.key}</span>
                    </div>
                    {input(f)}
                    {f.hint && <p className="text-[10px] leading-snug text-muted-foreground">{f.hint}</p>}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  )
}
