# 文档索引

先看根目录的 [README](../README.md)（它是什么、怎么算价），再按需要往下钻：

| 文档 | 讲什么 | 什么时候读 |
|---|---|---|
| [quickstart.md](quickstart.md) | 装起来跑通：zip / 源码 / pip / Docker | 第一次用 |
| [external-api.md](external-api.md) | 外部程序 API：API Key 添加 / 查询账号、默认代理与兜底 | 想让别的程序往账号池加号 / 查在售与积分 |
| [core-logic.md](core-logic.md) | **决策链的唯一权威**：六道门、市场算法（扣自己 / 剔恶意）、状态表、不变量 | 改定价逻辑之前必读 |
| [glossary.md](glossary.md) | 业务词表（一个词一个意思） | 看到不认识的词；改界面文案 |
| [pricing-design.md](pricing-design.md) | 当初为什么这么设计（历史推演，**行为以 core-logic 为准**） | 想加"新策略"之前 |
| [realtime-repricing.md](realtime-repricing.md) | 实时定价（按模型事件驱动）的需求与验收 | 动实时那条链路 |
| [adr/](adr/) | 架构决策记录：一条决策为什么这样定、代价是什么 | 想推翻某个决定之前 |
| [reference/inferhub-openapi.json](reference/inferhub-openapi.json) | 平台官方 API 规范（厂商原文，未修改） | 查接口字段 / 口径 |

## 文档怎么放

```
README.md            项目门面：一句话说清它是什么 + 最短上手路径
CHANGELOG.md         每次发版改了什么、为什么（按版本倒序）
AGENTS.md            给改这个仓库的人 / AI 的硬约定与交接手册（含实测结论）
CONTRIBUTING.md      开发流程：怎么跑检查、怎么提交、怎么发版
SECURITY.md          凭据怎么管、公开仓库的自查
docs/                面向使用者的说明（这份索引在 docs/README.md）
docs/adr/            架构决策记录（一段时间后回看"为什么"的地方）
docs/reference/      第三方原文（平台 API 规范等，只读）
```

三条约定：

1. **行为以 `docs/core-logic.md` 为准**，其它文档如果和它冲突，改其它文档。
2. **实测结论写进 AGENTS.md**（带日期），别只写在提交信息里 —— 下一个人不会去翻提交历史。
3. **一个词一个意思**：新词先加进 `docs/glossary.md`，`tests/test_terms.py` 会盯着。
