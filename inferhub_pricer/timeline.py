# -*- coding: utf-8 -*-
"""模型的时间线 —— 分析页唯一的「历史」数据源。

平台只给当前快照和按窗口的合计，**不给历史曲线**（`/publisher/analytics` 有 30 天日收入，
但那是全网一个总数，分不出模型；`/market` 只有此刻）。真正有历史的是我们自己的决策日志：
`pricing.log.jsonl` 每一条 `level=decision` 都带着当时的

    farm_sales    我最近窗口（默认 30 分钟）的成交笔数
    my_price      我的挂单价（$/Mtok）
    my_pct_off    我的折扣
    floor         市场最便宜档（$/Mtok）
    sellers       对手家数
    last_rate     市场最近一笔成交价

所以「销量掉的时候市场在干什么」可以直接从日志里读出来，不用再等几天攒数据。

代价要说清：日志**只在结论变化时写一行**，所以这是稀疏采样。渲染时按桶取「该时刻最近
一个点」，不补零、不插值 —— 线断在哪里就是哪里。日志只留一份备份（当前 + `.1`，各 20MB），
实际覆盖通常 1 天左右。
"""
from __future__ import annotations

import bisect
import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

# (ts, 成交笔数, 成交速率, 我的价, 市场最便宜档, 我的折扣, 最便宜档折扣, 对手家数)
Point = Tuple[float, int, Optional[float], Optional[float], Optional[float],
              Optional[float], Optional[float], Optional[int]]

KEEP_SECONDS = 26 * 3600        # 覆盖一天多一点就够了（日志自己会轮转）
MAX_POINTS = 4000               # 单个模型最多留多少个点（≈2.7 天的分钟级采样）


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _i(value) -> Optional[int]:
    v = _f(value)
    return None if v is None else int(v)


def _ts(text) -> Optional[float]:
    """日志时间是 `2026-11-28T15:36:53Z`。"""
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def floor_pct(floor: Optional[float], official: Optional[float]) -> Optional[float]:
    """市场最便宜档换算成折扣（%），和我的 pctOff 同一把尺子。"""
    if not floor or not official or official <= 0:
        return None
    return round(100.0 * (1.0 - float(floor) / float(official)), 2)


def point_of(item: dict) -> Optional[Point]:
    """一条 decision 日志 -> 一个时间线点（不是 decision 或时间坏了就 None）。

    价格要取**下单之后**的那个：`my_price` 是这一拍读到的旧价（还没上架的模型在平台上
    显示的是 50% 的默认值，画到图上就是一个假尖峰），`target_price` 才是这一拍要写的价。
    写入被护栏拦下（`safety_blocked`）时 target 不算数，仍用旧价。
    """
    if item.get("level") != "decision" or not item.get("model"):
        return None
    ts = _ts(item.get("ts"))
    if ts is None:
        return None
    price = _f(item.get("my_price"))
    pct = _f(item.get("my_pct_off"))
    if item.get("action") == "set" and not item.get("safety_blocked"):
        target_pct = _f(item.get("target_pct_off"))
        target_price = _f(item.get("target_price"))
        if target_pct is not None:
            pct = target_pct
        if target_price is not None:
            price = target_price
    floor = _f(item.get("floor"))
    return (
        ts,
        int(_i(item.get("farm_sales")) or 0),
        _f(item.get("sales_rate")),
        price,
        floor,
        pct,
        floor_pct(floor, _f(item.get("official"))),
        _i(item.get("sellers")),
    )


class Timeline:
    """增量读日志尾巴（当前 + 备份），按模型存点。只读，不写任何文件。"""

    def __init__(self, files: Sequence[Path] = (), keep_seconds: float = KEEP_SECONDS,
                 clock=time.time):
        self.files: List[Path] = [Path(p) for p in files]
        self.keep_seconds = float(keep_seconds)
        self.clock = clock
        self.points: Dict[str, Deque[Point]] = {}
        # path -> (inode, offset)：文件被轮转（inode 变了）就整份重读
        self._marks: Dict[str, Tuple[int, int]] = {}
        self._scanned_at = 0.0
        # 多个浏览器标签会同时请求；poll 改游标、series 读点，必须串行
        self._lock = threading.RLock()

    # -- 读 ----------------------------------------------------------------
    def poll(self) -> int:
        """把日志里新增的 decision 行读进来。返回新增点数。"""
        with self._lock:
            if self._rotated():
                # 轮转/截断：两份文件的内容都变了，整份重来（否则 .1 的新内容永远读不到）
                self.reset()
            added = 0
            for path in self.files:
                added += self._poll_one(path)
            self._prune()
            self._scanned_at = self.clock()
            return added

    def _rotated(self) -> bool:
        for path in self.files:
            key = str(path)
            ino, offset = self._marks.get(key, (0, 0))
            if not ino:
                continue
            try:
                st = path.stat()
            except OSError:
                return True
            if st.st_ino != ino or st.st_size < offset:
                return True
        return False

    def _poll_one(self, path: Path) -> int:
        try:
            st = path.stat()
        except OSError:
            return 0
        key = str(path)
        _ino, offset = self._marks.get(key, (0, 0))
        if st.st_size <= offset:
            return 0
        try:
            with path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return 0
        end = chunk.rfind(b"\n")
        if end < 0:                       # 只写了一半的行，下次再读
            self._marks[key] = (st.st_ino, offset)
            return 0
        consumed = offset + end + 1
        self._marks[key] = (st.st_ino, consumed)

        added = 0
        cutoff = self.clock() - self.keep_seconds
        for raw in chunk[:end].split(b"\n"):
            if not raw.strip():
                continue
            try:
                item = json.loads(raw.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                continue
            point = point_of(item)
            if point is None or point[0] < cutoff:
                continue
            box = self.points.setdefault(str(item["model"]), deque(maxlen=MAX_POINTS))
            if box and point[0] <= box[-1][0]:
                continue                  # 同一时刻/回退的行不重复记
            box.append(point)
            added += 1
        return added

    def reset(self) -> None:
        self.points.clear()
        self._marks.clear()

    def _prune(self) -> None:
        cutoff = self.clock() - self.keep_seconds
        for model in list(self.points):
            box = self.points[model]
            while box and box[0][0] < cutoff:
                box.popleft()
            if not box:
                self.points.pop(model, None)

    # -- 查 ----------------------------------------------------------------
    def models(self) -> List[dict]:
        now = self.clock()
        with self._lock:
            out = [{"model": model,
                    "points": len(box),
                    "last": round(now - box[-1][0], 1),
                    "n": box[-1][1]}
                   for model, box in self.points.items() if box]
        out.sort(key=lambda r: (-r["n"], r["model"]))
        return out

    @property
    def coverage(self) -> dict:
        """日志实际覆盖到哪（前端要把这个窗口如实写出来）。"""
        with self._lock:
            first = min((box[0][0] for box in self.points.values() if box), default=None)
            last = max((box[-1][0] for box in self.points.values() if box), default=None)
        return {"from": first, "to": last}

    def series(self, model: str, hours: float, buckets: int = 120) -> List[dict]:
        """某个模型的时间线（每桶取「该时刻最近一个点」）。"""
        with self._lock:
            points = list(self.points.get(model) or ())
        rows, _slot = self._bucket(points, hours, buckets)
        return rows

    def aggregate(self, hours: float, buckets: int = 120, prefix: str = "") -> List[dict]:
        """所有模型合起来：滚动成交笔数 + 对手家数总和（价格没法平均，不给）。

        `prefix` 非空时只合计这一个平台（模型名 = `prefix/upstreamModelId`）。
        """
        with self._lock:
            box = {model: list(points) for model, points in self.points.items() if points}
        if prefix:
            want = prefix.rstrip("/") + "/"
            box = {m: pts for m, pts in box.items() if m.startswith(want)}
        if not box:
            return []
        now = self.clock()
        hours = max(0.1, float(hours))
        since = now - hours * 3600
        slot = max(60, int(hours * 3600 / max(8, buckets)))
        # 每个桶：每个模型取「≤ 桶末尾的最后一个点」
        start = int(since // slot) * slot
        ends = list(range(start, int(now // slot) * slot + slot, slot))
        stamps = {model: [p[0] for p in points] for model, points in box.items()}
        out = []
        for end in ends:
            total = 0
            sellers = 0
            seen = False
            for model, points in box.items():
                idx = bisect.bisect_right(stamps[model], end) - 1
                if idx < 0:
                    continue
                p = points[idx]
                if p[0] < end - 6 * 3600:       # 太久没更新的模型不参与（别拿旧数当现在）
                    continue
                total += p[1]
                sellers += p[7] or 0
                seen = True
            if seen:
                out.append({"t": end, "n": total, "sellers": sellers})
        return out

    def _bucket(self, points: Iterable[Point], hours: float,
                buckets: int) -> Tuple[List[dict], int]:
        now = self.clock()
        since = now - float(hours) * 3600
        span = max(1, int(float(hours) * 3600))
        slot = max(60, int(span / max(8, buckets)))
        best: Dict[int, Point] = {}
        for p in points:
            if p[0] < since:
                continue
            best[int(p[0] // slot) * slot] = p          # 同桶取最后一个
        rows = []
        for slot_ts in sorted(best):
            p = best[slot_ts]
            rows.append({
                "t": slot_ts,
                "n": p[1],
                "rate": None if p[2] is None else round(p[2], 3),
                "my": None if p[3] is None else round(p[3], 6),
                "floor": None if p[4] is None else round(p[4], 6),
                "myPct": p[5],
                "floorPct": p[6],
                "gapPp": (None if p[5] is None or p[6] is None
                          else round(p[5] - p[6], 2)),
                "sellers": p[7],
            })
        return rows, slot
