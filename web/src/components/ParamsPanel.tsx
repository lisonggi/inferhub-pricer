import { useEffect, useMemo, useRef, useState } from "react"
import { KeyRound, RotateCcw, Save } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import type { Config, Schema, SchemaField } from "@/types"

interface Props {
  cfg: Config | null
  schema: Schema | null
  dirty: boolean
  saving: boolean
  onChange: (patch: Partial<Config>) => void
  onSave: () => void
  onReset: () => void
  onSetKey: (key: string) => void
}

/**
 * 参数面板完全由后端 /api/schema 驱动。
 * 新增一个参数只需要在 ih/params.py 的 SPECS 里加一行，前端不用改。
 */
export function ParamsPanel({ cfg, schema, dirty, saving, onChange, onSave, onReset, onSetKey }: Props) {
  const [raw, setRaw] = useState<Record<string, string>>({})
  const [keyInput, setKeyInput] = useState("")
  const [mapDraft, setMapDraft] = useState<Record<string, string>>({})
  const [mapErr, setMapErr] = useState<Record<string, string>>({})
  const lastCfg = useRef<string>("")

  // 保存成功后清掉手输草稿，避免显示过期文本
  useEffect(() => {
    const sig = JSON.stringify(cfg ?? {})
    if (!dirty && sig !== lastCfg.current) {
      lastCfg.current = sig
      setRaw({})
      setMapDraft({})
      setMapErr({})
    }
  }, [cfg, dirty])

  const groups = useMemo(() => {
    if (!schema) return []
    return schema.groups
      .map((g) => ({ ...g, fields: schema.fields.filter((f) => f.group === g.id && !f.secret) }))
      .filter((g) => g.fields.length > 0)
  }, [schema])
  const secretField = schema?.fields.find((f) => f.secret)

  if (!cfg || !schema) {
    return <Card className="p-6 text-sm text-muted-foreground">加载配置中…</Card>
  }

  const value = (f: SchemaField) => cfg[f.key]

  const set = (f: SchemaField, v: unknown) => onChange({ [f.key]: v } as Partial<Config>)

  const numberInput = (f: SchemaField) => {
    const v = value(f)
    const shown = raw[f.key] ?? (v === null || v === undefined ? "" : String(v))
    return (
      <div className="flex items-center gap-1">
        <Input
          type="number"
          step={f.step ?? 1}
          min={f.min ?? undefined}
          max={f.max ?? undefined}
          value={shown}
          placeholder={f.kind === "float?" ? "平台默认" : undefined}
          onChange={(e) => {
            const t = e.target.value
            setRaw((r) => ({ ...r, [f.key]: t }))
            if (t === "") {
              if (f.kind === "float?") set(f, null)
              return
            }
            const n = Number(t)
            if (!Number.isNaN(n)) set(f, n)
          }}
          className="tabular h-8 w-24 text-right text-xs"
        />
        {f.suffix && <span className="text-[11px] text-muted-foreground">{f.suffix}</span>}
      </div>
    )
  }

  const control = (f: SchemaField) => {
    switch (f.kind) {
      case "bool":
        return <Switch checked={!!value(f)} onCheckedChange={(v) => set(f, v)} />
      case "int":
      case "float":
      case "float?":
        return numberInput(f)
      case "select":
        return (
          <Select value={String(value(f) ?? "")} onValueChange={(v) => set(f, v)}>
            <SelectTrigger className="h-8 w-48 text-xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {f.options.map((o) => (
                <SelectItem key={o.value} value={o.value}>
                  {o.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )
      case "list":
        return (
          <textarea
            value={((value(f) as string[]) ?? []).join(", ")}
            onChange={(e) =>
              set(
                f,
                e.target.value
                  .split(/[\s,]+/)
                  .map((s) => s.trim())
                  .filter(Boolean)
              )
            }
            rows={2}
            className="w-56 resize-y rounded-md border border-input bg-transparent px-2 py-1 font-mono text-[11px] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
        )
      case "map":
        return (
          <div className="w-56">
            <textarea
              value={mapDraft[f.key] ?? JSON.stringify(value(f) ?? {}, null, 1)}
              onChange={(e) => {
                const text = e.target.value
                setMapDraft((d) => ({ ...d, [f.key]: text }))
                try {
                  const parsed = JSON.parse(text || "{}")
                  setMapErr((m) => ({ ...m, [f.key]: "" }))
                  set(f, parsed)
                } catch {
                  setMapErr((m) => ({ ...m, [f.key]: "JSON 格式错误" }))
                }
              }}
              rows={5}
              className="w-full resize-y rounded-md border border-input bg-transparent px-2 py-1 font-mono text-[11px] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            />
            {mapErr[f.key] && <p className="mt-0.5 text-[10px] text-destructive">{mapErr[f.key]}</p>}
          </div>
        )
      default:
        return (
          <Input
            value={(value(f) as string) ?? ""}
            onChange={(e) => set(f, e.target.value)}
            className="h-8 w-56 text-xs"
          />
        )
    }
  }

  return (
    <Card className="flex h-full flex-col">
      <CardHeader className="pb-2">
        <div className="flex items-center justify-between">
          <CardTitle className="text-sm">参数</CardTitle>
          {dirty ? <Badge variant="warning">未保存</Badge> : <Badge variant="secondary">已同步</Badge>}
        </div>
        <CardDescription className="text-xs">保存后下一轮决策即按新参数执行</CardDescription>
      </CardHeader>

      {/* API Key */}
      <CardContent className="pb-2">
        <div className="rounded-lg border bg-muted/40 p-2.5">
          <div className="flex items-center gap-1.5 text-xs font-medium">
            <KeyRound className="h-3.5 w-3.5 text-primary" />
            {secretField?.label ?? "API Key"}
            <span className="ml-auto text-[10px] font-normal text-muted-foreground">
              {cfg.has_key ? `当前 ${cfg.api_key}` : "未配置"}
            </span>
          </div>
          <div className="mt-1.5 flex gap-1.5">
            <Input
              type="password"
              value={keyInput}
              placeholder="sk-airo-…（kind=config）"
              onChange={(e) => setKeyInput(e.target.value)}
              className="h-8 flex-1 text-xs"
            />
            <Button
              size="sm"
              variant="secondary"
              className="h-8"
              disabled={!keyInput.trim()}
              onClick={() => {
                onSetKey(keyInput.trim())
                setKeyInput("")
              }}
            >
              保存
            </Button>
          </div>
          <p className="mt-1 text-[10px] leading-snug text-muted-foreground">
            {secretField?.hint ?? "config 类型密钥：能读价、能改价，但不能花钱/提现。"}
          </p>
        </div>
      </CardContent>

      <CardContent className="flex-1 overflow-y-auto p-2">
        <Tabs defaultValue={groups[0]?.id}>
          <TabsList className="grid w-full" style={{ gridTemplateColumns: `repeat(${groups.length}, minmax(0,1fr))` }}>
            {groups.map((g) => (
              <TabsTrigger key={g.id} value={g.id} className="text-[11px]">
                {g.title}
              </TabsTrigger>
            ))}
          </TabsList>
          {groups.map((g) => (
            <TabsContent key={g.id} value={g.id}>
              <p className="mb-1 px-0.5 text-[11px] text-muted-foreground">{g.desc}</p>
              {g.fields.map((f) => (
                <div
                  key={f.key}
                  className="flex items-start justify-between gap-3 border-b border-dashed border-border/60 py-2 last:border-0"
                >
                  <div className="min-w-0">
                    <Label className="text-xs">{f.label}</Label>
                    {f.hint && (
                      <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">{f.hint}</p>
                    )}
                  </div>
                  <div className="shrink-0 pt-0.5">{control(f)}</div>
                </div>
              ))}
            </TabsContent>
          ))}
        </Tabs>
      </CardContent>

      <div className="flex gap-2 border-t p-2.5">
        <Button className="flex-1" size="sm" onClick={onSave} disabled={!dirty || saving}>
          <Save className="h-3.5 w-3.5" />
          {saving ? "保存中…" : "保存参数"}
        </Button>
        <Button size="sm" variant="outline" onClick={onReset} disabled={!dirty || saving}>
          <RotateCcw className="h-3.5 w-3.5" />
          放弃
        </Button>
      </div>
    </Card>
  )
}
