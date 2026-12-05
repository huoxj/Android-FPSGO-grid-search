"""Declarative parameter space -> N random points.

分工：
  * `config.toml` 只写「这一轮变化哪些参数」：
        space_params = ["limit_cfreq", "limit_rfreq", "separate_aa", ...]
        space_trials = 50
  * 取值集合、定死值、派生规则、约束全部硬编码在本文件（用户口述，我维护）。
  * 列进 space_params 但这里没准备 -> 当场报错，不猜范围。

为什么取值不进配置：内核允许的范围只是"不会崩"，不是"值得试"。
收窄/派生的依据是源码 + 历史实测，配置文件表达不了。
"""
import logging
import random
from collections import Counter

from config import get_config
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)

K = 1000

# ── 每一点都必须写进去的定死值（不必列进 space_params）──────────────
FIXED: dict[str, int] = {
    "gcc_enable": 2,        # 定死走 vendor RL
    "heavy_group_num": 1,   # 44 架构建议 1~2，取 1
}

# ── 自由轴：参数名 -> (取值列表, 权重 or None) ────────────────────
SPEC: dict[str, tuple[list[int], list[float] | None]] = {
    # 频率上限（kHz）。2.1~2.6G，步进 0.1G
    "limit_cfreq": (list(range(2100 * K, 2600 * K + 1, 100 * K)), None),
    "limit_rfreq": (list(range(2100 * K, 2600 * K + 1, 100 * K)), None),
    # 容量上限：百分比，0 = 不限（不是"0% 上限"）。
    # 平时态用 uclamp，救援帧用 ruclamp —— 只设一个，卡顿期间天花板会被抬回去。
    "limit_uclamp": ([0] + list(range(50, 100)), None),
    "limit_ruclamp": ([0] + list(range(55, 100)), None),   # 派生自 uclamp，这里只给形态
    # 容量上限的"频率等价"写法（kHz）：把簇容量压到相当于 X 频率的容量。
    # 平时态生效（limit_cfreq 只在 jerk 态生效，实测 5~8% 时间，所以那个轴压不出效果）。
    "limit_cfreq2cap": ([0] + list(range(1200 * K, 2600 * K + 1, 100 * K)), None),
    "limit_rfreq2cap": ([0] + list(range(1200 * K, 2600 * K + 1, 100 * K)), None),
    "second_group_num": ([0, 1, 2, 3], None),
    "boost_affinity": ([0, 1, 2, 3, 4], None),
    "separate_aa": ([0, 1], None),
    "gcc_enable": ([1, 2], None),
    "rescue_enable": ([0, 1], None),
    "rescue_second_group": ([0, 1], None),
    "qr_t2wnt_x": (list(range(-100, 101)), None),
    "qr_t2wnt_y_p": (list(range(0, 101)), None),
    "qr_t2wnt_y_n": (list(range(0, 101)), None),
    "rescue_enhance_f": (list(range(0, 101)), None),
    "gcc_fps_margin": ([-200, -100, 0, 100, 118, 120], None),
    "expected_fps_margin": ([-30, -20, -10, -1, 0, 10], None),
    # 1 单位 = 0.1 fps。默认 -1 = 未设置 -> per-pid 不覆盖，全局 rl_expect_fps_margin 生效
    "rl_expect_fps_margin": (list(range(-25, 11)), None),
    "blc_boost": (list(range(80, 111)), None),
    # 0 = 不打折（关），所以不扫 0..100：中间值等于掐死。
    # 未指定步长的一律 step 1：TPE 按连续量建模，密网格不会浪费预算。
    "separate_pct_b": (list(range(80, 101)), None),
    "separate_pct_m": (list(range(80, 101)), None),
    "separate_pct_other": (list(range(80, 101)), None),
    "ultra_rescue": ([0, 1], None),
    "cm_big_cap": (list(range(80, 101)), None),
    "cm_tdiff": (list(range(-10_000_000, 10_000_001, 100_000)), None),
    "filter_frame_kmin": ([1, 2, 3, 4, 5, 6], None),
}

# ── 派生轴：值 = 基准轴 - delta。不进 space_params 独立采样。────────
# 元组第 3 位 = 是否受 separate_aa 门禁（_m 系列是，uclamp→ruclamp 不是）。
DERIVED: dict[str, tuple[str, tuple[int, ...], bool]] = {
    # _m 系列落在大核簇的下一档（内核 sec_cap_cluster = max_cap - 1）。
    # 3-cluster 上那是中核，2-cluster 上就是小核 —— 所以取值合法性要按设备
    # OPP 表判，见 _secondary_can_take。
    "limit_cfreq_m": ("limit_cfreq", (0, 100 * K, 200 * K), True),
    "limit_rfreq_m": ("limit_rfreq", (0, 100 * K, 200 * K), True),
    "limit_cfreq2cap_m": ("limit_cfreq2cap", (0, 100 * K, 200 * K), True),
    # 中核容量上限 ≤ 大核，差 0/5/10 个百分点（百分比轴，不用频率步长）
    "limit_uclamp_m": ("limit_uclamp", (0, 5, 10), True),
    # 救援态天花板比平时态高 5~30：救援时允许放开。delta 取负 → 实际是加法。
    # uclamp=0（不限）时靠 PIN 把 ruclamp 也钉成 0；顶到 99 时 delta 被下面筛空后
    # 回落到与 uclamp 相同。
    "limit_ruclamp": ("limit_uclamp", tuple(range(-30, -4)), False),
}

# 派生轴的合法区间，只在筛 delta 时用（模型里另有 ge/le 兜底）。
DERIVED_LIMITS: dict[str, tuple[int, int]] = {"limit_ruclamp": (0, 99)}

# `_m` 系列里目标簇是「大核下面那一档」的那些派生轴。频率值必须精确落在该簇
# 的 OPP 表里；落不进去内核会静默就近降档（实测 MT6878：写 2600000 读回 2000000）。
# 百分比轴（limit_uclamp_m）不受 OPP 约束，不在此列。
_SECONDARY_TARGETED = {"limit_cfreq_m", "limit_rfreq_m", "limit_cfreq2cap_m"}


def _secondary_deltas(base: int, deltas: tuple[int, ...]) -> list[int]:
    """把 `_m` 的 delta 收窄到「派生值精确命中目标簇 OPP」的那些。

    取整是静默的：写 2600000 到小核（顶频 2000000）会被降到 2000000，不报错。
    于是 base=2.6G 时 delta 0/100/200 全部落到同一个 2.0G —— 三个档位一种行为，
    轴上没有任何信息。只保留精确可表达的 delta；一个都不剩就锁 0（退化为主轴）。
    """
    import device_caps
    opps = device_caps.secondary_opps()
    if opps is None:
        return list(deltas)
    exact = [d for d in deltas if (base - d) in opps]
    return exact or [0]

# ── 条件钉死：(门禁轴, 门禁值) -> {被钉死的轴: 值} ────────────────
PIN: list[tuple[tuple[str, int], dict[str, int]]] = [
    # separate_aa=0 时分组无意义（fbt_task_cap 走 else 分支，不分组）
    (("separate_aa", 0), {"second_group_num": 0}),
    # boost_affinity=0 时没有绑核，b/m 的打折失去意义
    (("boost_affinity", 0), {"separate_pct_b": 100, "separate_pct_m": 100}),
    # uclamp=0 是"不限"，救援态跟着不限；否则会变成只在卡顿时限流，语义反了
    (("limit_uclamp", 0), {"limit_ruclamp": 0}),
]

# 频率约束：(高, 低, 最大差值)。差值为 None 表示只要求高 >= 低。
FREQ_CONSTRAINTS: list[tuple[str, str, int | None]] = [
    ("limit_rfreq", "limit_cfreq", 2000 * K),      # 上界 2G，当前网格够不着
    ("limit_rfreq_m", "limit_cfreq_m", 200 * K),   # _m 同步满足 rfreq_m >= cfreq_m
    # 救援态的容量天花板不低于平时的（否则救援比平时还紧，语义反了）
    ("limit_rfreq2cap", "limit_cfreq2cap", None),
]


# ── 频率轴上界必须落在设备真实 OPP 表里 ────────────────────────────
# SPEC 里的取值范围来自历史机型（大核顶频 2.8G）。换到顶频更低的设备时，
# 高于该簇顶频的档位会被内核静默就近降档（写 2600000 读回 2000000，不报错），
# 整条轴上多档变成同一个行为。这里在取值时按设备实测 OPP 裁剪。
_FREQ_AXES = {
    "limit_cfreq": "primary",
    "limit_rfreq": "primary",
    "limit_cfreq2cap": "primary",
    "limit_rfreq2cap": "primary",
}


def _device_vals(name: str, vals: list[int]) -> list[int]:
    """把频率轴取值裁到设备该簇真实拥有的 OPP。

    0 是「不限」哨兵，永远保留。裁剪掉东西要报出来：静默丢档位会让「档位不够」
    看起来像「参数无效应」。
    """
    which = _FREQ_AXES.get(name)
    if which is None:
        return vals
    import device_caps
    opps = device_caps.primary_opps() if which == "primary" else None
    if not opps:
        return vals
    kept = [v for v in vals if v == 0 or v in opps]
    if kept != vals:
        log.info("axis %s trimmed to device OPPs: %d -> %d values (max %d)",
                 name, len(vals), len(kept), opps[0])
    return kept


def axis_values(name: str) -> list[int]:
    """该轴在当前设备上的实际取值集合（已按 OPP 裁剪）。"""
    if name in DERIVED:
        seg = DERIVED[name][1]
        return list(seg)
    return _device_vals(name, list(SPEC[name][0]))


def legal_gaps(name: str, cand: dict) -> list[int]:
    """该派生轴在当前 cand 下允许的 delta 列表（取值 = 基准轴 - delta）。

    aa 门禁命中时只有 0（_m 与主轴同值）；否则筛掉会把结果拉出合法区间的 delta。
    派生规则只在这里写一次，随机撒点 / LHS 补点 / TPE 三处共用。

    2-cluster 设备上 `_m` 落到小核簇（内核 `sec_cap_cluster = max_cap-1`），
    主轴 2.1~2.6G 在小核上没有任何 OPP，写进去会被就近降到 2.0G —— 轴退化成
    常量。这种情况下 delta 只能是 0，让 `_m` 与主轴同值，至少不伪装出自由度。
    """
    base, deltas, aa_gated = DERIVED[name]
    if aa_gated and cand.get("separate_aa", 1) == 0:
        return [0]
    if name in _SECONDARY_TARGETED:
        deltas = tuple(_secondary_deltas(cand[base], deltas))
    lo, hi = DERIVED_LIMITS.get(name, (min(SPEC[base][0]), None))
    ok = [d for d in deltas
          if cand[base] - d >= lo and (hi is None or cand[base] - d <= hi)]
    return ok or [0]


def gap_choices(name: str) -> list[int]:
    """该派生轴 delta 的全部候选（TPE 建分布 / LHS 分桶用）。

    含 0：基线轴为"关"（如 uclamp=0）时 PIN 会把派生轴也置 0，delta 就是 0。
    """
    return sorted(set(DERIVED[name][1]) | {0})


def nearest_gap(name: str, cand: dict, want: int) -> int:
    """把想要的 delta 收进合法集合里。"""
    return min(legal_gaps(name, cand), key=lambda d: abs(d - want))


def _axes() -> dict[str, tuple[list[int], list[float] | None]]:
    picked = [p for p in get_config().space_params]
    if not picked:
        raise ValueError("space_params is empty - list the params to vary")
    missing = [p for p in picked
               if p not in SPEC and p not in DERIVED and p not in FIXED]
    if missing:
        raise ValueError(
            f"no value spec for {missing}: add them to SPEC in "
            "fpsgo_params_space.py (the kernel's legal range is not a "
            "search range)")
    for name, (base, *_) in DERIVED.items():
        if name in picked and base not in picked:
            raise ValueError(f"{name} is derived from {base}, "
                             f"so {base} must be in space_params too")
    return {p: (axis_values(p), SPEC[p][1]) for p in picked if p in SPEC}


def space_axes() -> dict[str, list[int]]:
    """{axis: [values]}，调试和日志用。"""
    return {name: vals for name, (vals, _) in _axes().items()}


def _ok(cand: dict) -> bool:
    for hi, lo, max_gap in FREQ_CONSTRAINTS:
        if hi not in cand or lo not in cand:
            continue
        gap = cand[hi] - cand[lo]
        if gap < 0 or (max_gap is not None and gap > max_gap):
            return False
    return True


def get_space_samples() -> list[dict]:
    """Draw `space_trials` distinct points; fail loudly on a bad axis."""
    cfg = get_config()
    if cfg.space_mode == "lhs":
        # 从零生成（existing 为空）：每轴 10 桶、每桶 n/10 个点
        from lhs_topup import plan_topup          # 局部导入，模块间互相引用
        plan, _ = plan_topup([], cfg.space_trials, cfg.space_params,
                             seed=cfg.space_seed or 0)
        log.info("space_mode=lhs: %d 个点（每轴 10 桶均分）", len(plan))
        return plan
    picked = list(cfg.space_params)
    axes = _axes()

    total = 1
    for vals, _ in axes.values():
        total *= len(vals)
    n = min(cfg.space_trials, total)
    if n < cfg.space_trials:
        log.warning("space holds only %d raw combinations; asked for %d",
                    total, cfg.space_trials)

    names = list(axes)
    rng = random.Random(cfg.space_seed)
    seen: set = set()
    samples: list[dict] = []
    rejected = 0
    for _ in range(n * 400):
        if len(samples) >= n:
            break
        cand = {k: (rng.choices(v, weights=w)[0] if w else rng.choice(v))
                for k, (v, w) in ((k, axes[k]) for k in names)}
        # 派生轴：值 = 基准轴 - delta（合法 delta 由 legal_gaps 统一裁决）
        for name, (base, *_) in DERIVED.items():
            if name not in picked:
                continue
            cand[name] = cand[base] - rng.choice(legal_gaps(name, cand))
        # 条件钉死
        for (gate, gval), pins in PIN:
            if cand.get(gate) == gval:
                cand.update(pins)
        for k, v in FIXED.items():
            cand[k] = v
        if not _ok(cand):
            rejected += 1
            continue
        key = tuple(sorted(cand.items()))
        if key in seen:
            continue
        seen.add(key)
        samples.append(cand)

    if not samples:
        raise RuntimeError("no feasible point: constraints exclude everything")
    if len(samples) < n:
        log.warning("feasible region holds only %d distinct points; using all "
                    "of them (asked for %d)", len(samples), n)
    if rejected:
        log.info("rejected %d draws violating frequency constraints", rejected)

    # extra="forbid" + ge/le：拼错或越界在这里就炸，不等到跑完一局。
    for p in samples:
        FpsgoParams(**p)

    log.info("space: %d axes, %s raw combinations, drew %d points (seed %s)",
             len(axes), total, len(samples), cfg.space_seed)
    for k, (v, _) in axes.items():
        extra = "  (derived)" if k in DERIVED else ""
        log.info("  %-22s %3d values  %s .. %s%s", k, len(v), v[0], v[-1],
                 extra)
    for k in sorted(FIXED):
        log.info("  %-22s fixed    = %s", k, FIXED[k])
    # 覆盖率：采样点里实际出现了几个取值、每值几次。
    for k in sorted(samples[0]):
        c = Counter(p[k] for p in samples)
        if k in SPEC:
            head = f"{len(c)}/{len(axis_values(k))} 值"
        else:
            head = f"{len(c)} 个不同值(派生)"
        log.info("  coverage %-20s %s, 每值 %d~%d 次",
                 k, head, min(c.values()), max(c.values()))
    return samples
