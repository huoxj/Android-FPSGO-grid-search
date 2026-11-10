"""Declarative parameter space -> N random points.

分工：
  * `config.toml` 只写「这一轮变化哪些参数」：
        space_params = ["limit_cfreq", "limit_rfreq", "heavy_group_num"]
        space_trials = 50
  * 每个参数的**取值集合与权重**硬编码在下面的 `SPEC`（用户口述，我维护）。
    列进 space_params 但 SPEC 里没有的参数当场报错——不猜范围。
  * **参数之间的序约束**硬编码在 `CONSTRAINTS`，不配置化。

为什么取值不进配置：内核允许的范围只是"不会崩"，不是"值得试"。
`heavy_group_num` 收 0..10，但 >核数等价于"全划进 heavy"；这类等价区必须收窄，
收窄的依据是源码 + 历史实测，配置文件表达不了。
"""
import logging
import random
from collections import Counter

from config import get_config
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)

K = 1000

# 参数名 -> (取值列表, 权重 or None)。权重 None = 均匀。
SPEC: dict[str, tuple[list[int], list[float] | None]] = {
    # 频率上限（kHz）。不收窄：低值掉帧，但「压频换省电」正是要探的方向，
    # 交给 V 的罚项淘汰，而不是靠预设区间排除。
    "limit_cfreq": (list(range(2100 * K, 2800 * K + 1, 100 * K)), None),
    "limit_rfreq": (list(range(2100 * K, 2800 * K + 1, 100 * K)), None),
    "limit_cfreq_m": (list(range(2000 * K, 2600 * K + 1, 100 * K)), None),
    "limit_rfreq_m": (list(range(2000 * K, 2600 * K + 1, 100 * K)), None),
    # 容量上限百分比，0 = 不限
    "limit_uclamp": ([0, 50, 60, 70, 80, 90, 99], None),
    "limit_ruclamp": ([0, 50, 60, 70, 80, 90, 99], None),
    # heavy_group_num = 按负载取前 N 个线程划进 heavy 组；>核数等价于全划入。
    # 等价区收窄到 0..2（图里「431 架构建议 1」）。
    "heavy_group_num": ([0, 1, 2], [0.25, 0.5, 0.25]),
    # 技术员建议 0-3（内核允许 0..50，但 >3 没依据）
    "second_group_num": ([0, 1, 2, 3], None),
    # 绑核方案（fbt_cpu.c:103-110 的枚举 + 1236-1268 的 switch）：
    #   0 NONE 不干预 / 1 B heavy绑大核 / 2 B_ADJ heavy不干预
    #   3 B_M heavy绑大+中 / 4 L_R 按 heavy/second/其它三档分别绑
    # 5 NOT_USED 与 0 等效（都什么都不做），6 USERDEFINE 需要 cpumask_* 配套否则 -EINVAL。
    "boost_affinity": ([0, 1, 2, 3, 4], None),
    # 算力打折 %：101..199 是「反向加成」，语义可疑；<60% 折算后接近掐死
    # 开关 / 档位
    "separate_aa": ([0, 1], None),
    "gcc_enable": ([1, 2], None),
    "rescue_enable": ([0, 1], None),
    "rescue_second_group": ([0, 1], None),
    # QR 偏移：历史 -50..30，-30 最优（1105 实测，越大 fps 越低）
    "qr_t2wnt_x": (list(range(-50, 31, 10)), None),
    "qr_t2wnt_y_p": (list(range(0, 31, 10)), None),
    "qr_t2wnt_y_n": (list(range(0, 31, 10)), None),
    "rescue_enhance_f": ([25, 30, 35, 40], None),
    # 1 单位 = 0.01 fps（仅 gcc=1 生效）；118/120 是 +1.18/1.20 fps 的目标
    "gcc_fps_margin": ([-200, -100, 0, 100, 118, 120], None),
    # 1 单位 = 0.1 fps（gcc=2 生效），默认 -1；-20 ≈ 目标 118
    "expected_fps_margin": ([-30, -20, -10, -1, 0, 10], None),
    "blc_boost": (list(range(90, 101)), None),
    # ── 厂商 v7.0 独有 ──
    # 0 = 不打折（关），所以不能按 0..100 均匀扫：中间值等于掐死。
    # 取「关」+ 70..100 的合理带。
    "separate_pct_b": ([0, 70, 80, 90, 100], None),
    "separate_pct_m": ([0, 70, 80, 90, 100], None),
    "separate_pct_other": ([0, 70, 80, 90, 100], None),
    "ultra_rescue": ([0, 1], None),
    "cm_big_cap": ([80, 85, 90, 95, 100], None),
    # 有符号：负数提前触发。设备当前 1000000（约 1ms，若单位是 ns）
    "cm_tdiff": ([-2000000, -1000000, 0, 1000000], None),
}

# 序约束 (higher, lower)：要求 higher >= lower，违反的整组丢弃。
# 在可行域上均匀采样（不是「先抽高的再抽低的」），后者会让两个轴边际都偏。
CONSTRAINTS: list[tuple[str, str]] = [
    ("limit_rfreq", "limit_cfreq"),
    ("limit_rfreq_m", "limit_cfreq_m"),
]


def _axes() -> dict[str, tuple[list[int], list[float] | None]]:
    """config 选的参数 -> 对应的取值集合。"""
    picked = list(get_config().space_params)
    if not picked:
        raise ValueError("space_params is empty - list the params to vary")
    missing = [p for p in picked if p not in SPEC]
    if missing:
        raise ValueError(
            f"no value spec for {missing}: add them to SPEC in "
            "fpsgo_params_space.py (the kernel's legal range is not a "
            "search range)")
    return {p: SPEC[p] for p in picked}


def space_axes() -> dict[str, list[int]]:
    """{axis: [values]}，调试和日志用。"""
    return {name: vals for name, (vals, _) in _axes().items()}


def get_space_samples() -> list[dict]:
    """Draw `space_trials` distinct points; fail loudly on a bad axis."""
    cfg = get_config()
    axes = _axes()
    cons = [(hi, lo) for hi, lo in CONSTRAINTS if hi in axes and lo in axes]

    total = 1
    for vals, _ in axes.values():
        total *= len(vals)
    n = min(cfg.space_trials, total)
    if n < cfg.space_trials:
        log.warning("space holds only %d raw combinations; asked for %d",
                    total, cfg.space_trials)

    names = list(axes)
    rng = random.Random(cfg.space_seed)
    seen: set[tuple] = set()
    samples: list[dict] = []
    rejected = 0
    # 整组拒绝：约束作用在完整元组上，剩下的点仍在可行域里均匀分布。
    for _ in range(n * 400):
        if len(samples) >= n:
            break
        key = tuple(rng.choices(v, weights=w)[0] if w else rng.choice(v)
                    for v, w in (axes[k] for k in names))
        cand = dict(zip(names, key))
        if any(cand[hi] < cand[lo] for hi, lo in cons):
            rejected += 1
            continue
        if key in seen:
            continue
        seen.add(key)
        samples.append(cand)

    if not samples:
        raise RuntimeError("no feasible point: CONSTRAINTS exclude everything")
    if len(samples) < n:
        log.warning("feasible region holds only %d distinct points; using all "
                    "of them (asked for %d)", len(samples), n)
    if rejected:
        log.info("rejected %d draws violating %d order constraint(s)",
                 rejected, len(cons))

    # extra="forbid" + ge/le：拼错或越界在这里就炸，不等到跑完一局。
    for p in samples:
        FpsgoParams(**p)

    log.info("space: %d axes, %s raw combinations, drew %d points (seed %s)",
             len(axes), total, len(samples), cfg.space_seed)
    for k, (v, w) in axes.items():
        log.info("  %-22s %3d values  %s .. %s%s", k, len(v), v[0], v[-1],
                 "  (weighted)" if w else "")
    # 覆盖率：加权和约束都会扭曲边际分布，某个取值没被采到就没法对它下结论。
    for k in names:
        c = Counter(p[k] for p in samples)
        log.info("  coverage %-14s %s", k,
                 ", ".join(f"{v}×{c[v]}" for v in sorted(c)))
    return samples
