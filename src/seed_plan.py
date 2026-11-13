"""按 Pareto 分层从上一轮挑「全长种子点」。

为什么分层而不是直接取功耗最低的 N 个：第 1 层是当轮前沿，第 2 层是「去掉第 1 层
后的前沿」，以此类推。分层取让种子既有最好的点、也有「稍差但不同」的点——TPE 的
初始样本不会挤在一个小角里（R1B5 的教训：初始样本过于集中会把 TPE 锁死）。

用于 coarse-full-1：从 coarse-1and2 的 fps>118 里挑 20 个点全长重跑，再交给 TPE。
只被 config.seed.enable 打开时调用，不影响原来的纯 TPE 路径。
"""
import json
import logging
from pathlib import Path

import pandas as pd

from config import get_config
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)


def _read_params(run_dir: Path) -> pd.DataFrame:
    """各 run 的 JSON → (time, params)，时间取 HH:MM:SS 与指标表对齐。"""
    rows = []
    for f in sorted(run_dir.glob("*.json")):
        if f.name.endswith(".metrics.json"):     # webui 的缓存，不是 run 元信息
            continue
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        p = d.get("grid_params")
        if isinstance(p, dict):
            rows.append({"time": d["time"][11:19], "params": p})
    return pd.DataFrame(rows)


def _pareto_layers(df: pd.DataFrame) -> list[pd.DataFrame]:
    """max fps / min power 的非支配分层，返回顺序即层序（第 0 层最好）。"""
    rest, out = df.copy(), []
    while len(rest):
        front, best = [], -1.0
        order = rest.sort_values(["power_avg_mw", "fps_avg"], ascending=[True, False])
        for _, r in order.iterrows():
            if r.fps_avg > best:
                front.append(r)
                best = r.fps_avg
        out.append(pd.DataFrame(front))
        rest = rest.drop([r.name for r in front])
    return out


def _backfill(pts: list[dict]) -> list[dict]:
    """补齐 JSON 里没有的字段（那些轴当轮没搜过）。

    规则与 TpeDriver._load_metrics 一致：缺的轴按模型默认值算（0=不限 / 100=中性）。
    必须补齐，因为 apply_params 只写非 None 的轴——不补的话每一局会继承上一局
    留在设备上的值，种子局之间就不再可比了。
    """
    n = 0
    for p in pts:
        for k, f in FpsgoParams.model_fields.items():
            if k not in p and f.default is not None:
                p[k] = f.default
                n += 1
    if n:
        log.info("补齐 %d 个缺失字段（%d 个种子）", n, len(pts))
    return pts


def _validate(pts: list[dict]) -> list[dict]:
    for p in pts:
        try:
            FpsgoParams(**p)
        except Exception as e:
            raise ValueError(f"种子参数过不了模型校验: {e}") from e
    return pts


def plan_seeds() -> list[dict]:
    """返回种子参数列表（≤ config.seed.max_runs），按 Pareto 层序。"""
    cfg = get_config().seed
    src = Path(cfg.from_dir)
    csv = src / cfg.metrics_file
    if not csv.is_file():
        raise FileNotFoundError(f"种子来源指标表不存在: {csv}")
    m = pd.read_csv(csv)
    for col in ("time", "fps_avg", "power_avg_mw"):
        if col not in m.columns:
            raise ValueError(f"{csv} 缺列 {col}")
    m["time"] = m["time"].astype(str)
    # 指标表自带的 params 列是 pandas 写的 repr 字符串，不可靠也不需要用；
    # 参数一律从 run JSON 读（_read_params），否则 merge 会撞名成 _x/_y。
    m = m.drop(columns=[c for c in ("params",) if c in m.columns])
    df = m.merge(_read_params(src), on="time", how="inner")
    cand = df[(df.fps_avg > cfg.min_fps) & df.power_avg_mw.notna()].copy()
    log.info("种子候选 %d 局（fps>%.1f，来源目录 %s 共 %d 局）",
             len(cand), cfg.min_fps, cfg.from_dir, len(df))
    if cand.empty:
        raise ValueError(f"{csv} 里没有 fps>{cfg.min_fps} 的点")
    picked: list[dict] = []
    for i, layer in enumerate(_pareto_layers(cand), 1):
        for _, r in layer.iterrows():
            picked.append(dict(r["params"]))
            if len(picked) >= cfg.max_runs:
                log.info("Pareto 前 %d 层凑满 %d 个种子", i, len(picked))
                return _validate(_backfill(picked))
        log.info("  第 %d 层 %d 点，累计 %d/%d", i, len(layer), len(picked), cfg.max_runs)
    log.warning("候选不够，只凑到 %d 个种子（上限 %d）", len(picked), cfg.max_runs)
    return _validate(_backfill(picked))


if __name__ == "__main__":                      # 干跑：只看挑出哪些点
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    pts = plan_seeds()
    for i, p in enumerate(pts, 1):
        print(f"{i:2d}. cf={p.get('limit_cfreq'):>7} rf={p.get('limit_rfreq'):>7} "
              f"cf2cap={p.get('limit_cfreq2cap')} rf2cap={p.get('limit_rfreq2cap')} "
              f"blc={p.get('blc_boost')} uclamp={p.get('limit_uclamp')}")
    print(f"共 {len(pts)} 个种子")
