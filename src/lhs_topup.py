"""LHS 补点：在已有随机点基础上，让每个自由轴的档位分布尽量均匀。

思路（用户 2026-11-11 定的土办法）：
  1. 每个自由轴按值域均分 ≤10 个桶（名义轴按档）。
  2. 每抽一个点，每个轴按「缺口」加权选桶（缺口 = 目标 - 当前），桶内均匀取值。
     不用固定顺序 —— 轴间组合仍是随机的。
  3. 抽完做派生（_m）和条件钉死（aa=0 → sgn=0；ba=0 → pct=100），
     然后**用最终值**更新计数：这样被钉死撑爆的桶会在后续抽取里被自动回避。
  4. 约束不满足就重抽（rfreq≥cfreq 等）。

这是在当前预算下逼近 LHS 边际均匀性的近似；联合覆盖仍靠随机。
"""
from collections import Counter

from fpsgo_params_space import (DERIVED, PIN, SPEC, _ok, axis_values,
                                gap_choices, nearest_gap)
from models.fpsgo_params import FpsgoParams

NOMINAL = {"boost_affinity", "separate_aa", "ultra_rescue"}
DEFICIT_FLOOR = 0.15      # 缺口权重下限，保住随机性
# 新增 rfreq2cap≥cfreq2cap 后，成对约束让接受率掉到百分之几；
# 200 次重抽会在尾部偶发失败，放宽到 3000（每次重抽只是一次凑点，成本可忽略）。
MAX_REDRAW = 3000


def gap_name(derived: str) -> str:
    return f"gap_{derived}"


def buckets(axis: str, space_params: list[str]) -> list[list[int]]:
    if axis.startswith("gap_"):
        deltas = gap_choices(axis[4:])
        b = min(10, len(deltas))
        out = [deltas[i * len(deltas) // b:(i + 1) * len(deltas) // b]
               for i in range(b)]
        return [g for g in out if g]
    vals = axis_values(axis)
    if axis in NOMINAL:
        return [[v] for v in vals]
    b = min(10, len(vals))
    out = [vals[i * len(vals) // b:(i + 1) * len(vals) // b] for i in range(b)]
    return [g for g in out if g]


def _bidx(bucket_list, v):
    for i, g in enumerate(bucket_list):
        if v in g:
            return i
    return 0


def complete(free: dict, space_params: list[str]) -> dict:
    """与 tpe_search.complete 同构：派生 _m + 条件钉死 + 定死值。"""
    from fpsgo_params_space import FIXED
    p = dict(free)
    for name, (base, *_) in DERIVED.items():
        if name not in space_params:
            continue
        want = p.pop(gap_name(name), 0)
        p[name] = p[base] - nearest_gap(name, p, want)
    for (gate, gval), pins in PIN:
        if p.get(gate) == gval:
            p.update(pins)
    p.update(FIXED)
    return p


def plan_topup(existing: list[dict], n_new: int, space_params: list[str],
               seed: int = 0) -> tuple[list[dict], dict]:
    """返回 (n_new 个完整参数元组, 统计信息)。"""
    import random
    rng = random.Random(seed)
    free = [a for a in space_params if a in SPEC]
    gaps = [gap_name(d) for d in DERIVED if d in space_params]
    axes = free + gaps
    buck = {a: buckets(a, space_params) for a in axes}

    cnt = {a: Counter() for a in axes}
    for r in existing:
        for a in free:
            cnt[a][_bidx(buck[a], r[a])] += 1
        for d in DERIVED:
            g = gap_name(d)
            if g in cnt:
                # 实际用的 delta = 基准轴 - 派生轴，要和 complete 里同一口径
                cnt[g][_bidx(buck[g], r[DERIVED[d][0]] - r[d])] += 1

    total = len(existing) + n_new
    planned, seen = [], {tuple(sorted(r.items())) for r in existing}
    for _ in range(n_new):
        for _try in range(MAX_REDRAW):
            free_v, gap_v = {}, {}
            for a in free:
                bl = buck[a]
                w = [max(total / len(bl) - cnt[a].get(i, 0), DEFICIT_FLOOR)
                     for i in range(len(bl))]
                b = rng.choices(range(len(bl)), weights=w)[0]
                free_v[a] = rng.choice(bl[b])
            for g in gaps:
                bl = buck[g]
                w = [max(total / len(bl) - cnt[g].get(i, 0), DEFICIT_FLOOR)
                     for i in range(len(bl))]
                gap_v[g] = rng.choice(bl[rng.choices(range(len(bl)), weights=w)[0]])
            cand = complete({**free_v, **gap_v}, space_params)
            if not _ok(cand):
                continue
            try:
                FpsgoParams(**cand)
            except Exception:
                continue
            k = tuple(sorted(cand.items()))
            if k in seen:
                continue
            seen.add(k)
            planned.append(cand)
            for a in free:
                cnt[a][_bidx(buck[a], cand[a])] += 1
            for d in DERIVED:
                g = gap_name(d)
                if g in cnt:
                    cnt[g][_bidx(buck[g], cand[DERIVED[d][0]] - cand[d])] += 1
            break
        else:
            raise RuntimeError("补不出满足约束的新点")

    stats = {a: [cnt[a].get(i, 0) for i in range(len(buck[a]))] for a in axes}
    return planned, stats
