"""TPE 驱动：Optuna ask/tell，只把「自由轴 + 两档中核间距」交给采样器。

设计要点（R1B2）：
  * 逐维的好组/差组比值 —— 无关维度比值≈1，自动失效，不需要人工删轴。
  * 条件参数（separate_pct 只在 aa && ba 时有效）用 PIN 在 objective 内展开，
    不占搜索维度；`_m` 用「主轴 - 间距」派生，间距本身是一个 3 档的轴。
  * warm start：已跑过的点用 add_trial 灌进 study，不重跑。
  * 停止条件：达标点（fps ≥ floor）里，功耗最低的 10 个点其功耗跨度 < 500 mW
    —— 粗档已经没有分辨率再去区分它们了。
"""
import logging
from pathlib import Path

import optuna
import pandas as pd
from optuna.distributions import CategoricalDistribution, IntDistribution
from optuna.trial import create_trial

from config import get_config
from fpsgo_params_space import DERIVED, FIXED, PIN, SPEC
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)
optuna.logging.set_verbosity(optuna.logging.WARNING)

# 名义型：档位之间没有大小关系，不能当连续量建模
NOMINAL = {"boost_affinity", "separate_aa", "ultra_rescue"}

# 中核间距（kHz）：_m = 主轴 - 间距。0 = 与主轴相同。
GAP_STEPS = (0, 100_000, 200_000)


def _gap_name(derived: str) -> str:
    return f"gap_{derived}"


def _free_axes() -> list[str]:
    picked = [p for p in get_config().space_params if p in SPEC]
    for name in DERIVED:
        if name in get_config().space_params:
            picked.append(_gap_name(name))
    return picked


def _dist(name: str):
    if name.startswith("gap_"):
        return CategoricalDistribution(GAP_STEPS)
    vals, _ = SPEC[name]
    if name in NOMINAL:
        return CategoricalDistribution(vals)
    step = vals[1] - vals[0]
    assert vals == list(range(vals[0], vals[-1] + 1, step)), \
        f"{name} is not an arithmetic grid: {vals[:5]}..."
    return IntDistribution(vals[0], vals[-1], step=step)


def _suggest(trial, name: str):
    d = _dist(name)
    if isinstance(d, CategoricalDistribution):
        return trial.suggest_categorical(name, d.choices)
    return trial.suggest_int(name, d.low, d.high, step=d.step)


def complete(free: dict) -> dict:
    """自由轴取值 -> 完整参数元组（派生 _m + 条件钉死 + 定死值）。"""
    p = dict(free)
    for name, (base, _) in DERIVED.items():
        if name not in get_config().space_params:
            continue
        gap = p.pop(_gap_name(name), 0)
        if p.get("separate_aa", 1) == 0:
            p[name] = p[base]
        else:
            gap = max(0, min(gap, p[base] - min(SPEC[base][0])))
            p[name] = p[base] - gap
    for (gate, gval), pins in PIN:
        if p.get(gate) == gval:
            p.update(pins)
    p.update(FIXED)
    return p


class TpeDriver:
    def __init__(self):
        cfg = get_config()
        self.cfg = cfg.tpe
        self.out = Path(cfg.output_dir)
        self.floor = cfg.value_fps_floor
        self.lam = cfg.value_lambda
        self.axes = _free_axes()
        self.study = optuna.create_study(
            study_name="coarse",
            direction="minimize",
            sampler=optuna.samplers.TPESampler(
                n_startup_trials=0,      # 已经有 50 个随机点，不需要再随机
                seed=cfg.space_seed,
                multivariate=False,      # R1B2：逐维建模，看不见交互
            ),
            storage=f"sqlite:///{self.out / 'study.db'}",
            load_if_exists=True,
        )
        self.df = self._load_metrics()
        self.seen: set = set()
        for _, r in self.df.iterrows():
            try:
                self.seen.add(self._key(complete(
                    {a: int(r[a]) for a in self.axes if a in r})))
            except (KeyError, TypeError, ValueError):
                pass

    # ── 已有结果 ────────────────────────────────────────────────
    def _load_metrics(self) -> pd.DataFrame:
        """metrics.csv（trace 指标）+ 各 run 的 JSON（参数），按时间对齐。"""
        csv = self.out / "metrics.csv"
        if not csv.is_file():
            raise FileNotFoundError(
                f"{csv} 不存在：先跑一次 report.collect() 生成指标缓存")
        m = pd.read_csv(csv)
        if "params" in m.columns:
            m = m.drop(columns=["params"])
        import json
        rows = []
        for f in sorted(self.out.glob("*.json")):
            d = json.loads(f.read_text())
            g = dict(d["grid_params"])
            # 记录里 _m 是派生值，回填成间距，才能作为 Optuna 的 params
            for name, (base, _) in DERIVED.items():
                if name in g:
                    g[_gap_name(name)] = max(0, g.get(base, 0) - g[name])
            g["time"] = d["time"][11:19]
            g["trace_path"] = d.get("trace_path", "")
            rows.append(g)
        meta = pd.DataFrame(rows)
        df = m.merge(meta, on="time", how="inner")
        # metrics.csv 是上次 report.collect() 的快照；之后新跑的点只在 JSON 里。
        # 重启时补算这几个，否则停止判据用的是过期数据。
        miss = meta[~meta["time"].isin(df["time"])]
        if len(miss):
            from report import analyze_trace
            log.info("补算 %d 个未被 metrics.csv 覆盖的新 run", len(miss))
            extra = []
            for _, r in miss.iterrows():
                tp = r.get("trace_path") or ""
                if not tp or not Path(tp).is_file():
                    continue
                try:
                    res = analyze_trace(tp)
                except Exception as e:
                    log.warning("analyze %s failed: %s", tp, e)
                    continue
                if res:
                    extra.append(dict(res, **{k: v for k, v in r.items()
                                              if k not in ("trace_path",)}))
            if extra:
                df = pd.concat([df, pd.DataFrame(extra)], ignore_index=True)
        df["V"] = df["power_avg_mw"] + self.lam * (self.floor - df["fps_avg"]).clip(lower=0)
        return df

    def warm_start(self) -> int:
        """把已有结果灌进 study；返回灌入数量。"""
        if len(self.study.trials):
            log.info("study already holds %d trials, skip warm start",
                     len(self.study.trials))
            return 0
        n = 0
        dists = {a: _dist(a) for a in self.axes}
        for _, r in self.df.iterrows():
            params = {a: int(r[a]) for a in self.axes}
            try:
                self.study.add_trial(create_trial(
                    params=params, distributions=dists, value=float(r["V"]),
                    user_attrs={"time": r["time"], "warm": True},
                ))
                n += 1
            except (ValueError, KeyError) as e:
                log.warning("skip warm-start row %s: %s", r["time"], e)
        log.info("warm start: %d/%d runs imported", n, len(self.df))
        return n

    # ── ask / tell ─────────────────────────────────────────────
    @staticmethod
    def _key(params: dict) -> tuple:
        return tuple(sorted(params.items()))

    def done_trials(self) -> int:
        return sum(1 for t in self.study.trials
                   if t.state == optuna.trial.TrialState.COMPLETE)

    def remaining(self) -> int:
        return max(0, self.cfg.max_trials - self.done_trials())

    def ask(self) -> tuple[dict, object]:
        """抽一个没跑过的点。重复点标 FAIL 后重抽，避免烧 5 分钟跑同一组。"""
        for _ in range(50):
            trial = self.study.ask()
            free = {a: _suggest(trial, a) for a in self.axes}
            params = complete(free)
            FpsgoParams(**params)      # 越界/拼错在这里炸，不等到跑完一局
            k = self._key(params)
            if k in self.seen:
                self.study.tell(trial, state=optuna.trial.TrialState.FAIL)
                continue
            self.seen.add(k)
            return params, trial
        raise RuntimeError("TPE 抽不出新点：空间可能已被采满")

    def fail(self, trial) -> None:
        self.study.tell(trial, state=optuna.trial.TrialState.FAIL)

    def tell(self, trial, params: dict, trace_path: str) -> float | None:
        from report import analyze_trace
        if not trace_path or not Path(trace_path).is_file():
            log.warning("no trace for this trial, telling Optuna a huge value")
            self.study.tell(trial, float("inf"))
            return None
        try:
            r = analyze_trace(trace_path)
        except Exception as e:                       # tp_shell 崩了也要把 trial 结掉
            log.warning("analyze_trace failed: %s", e)
            self.study.tell(trial, float("inf"))
            return None
        if not r:
            self.study.tell(trial, float("inf"))
            return None
        V = r["power_avg_mw"] + self.lam * max(0.0, self.floor - r["fps_avg"])
        self.study.tell(trial, float(V))
        row = dict(r, time=Path(trace_path).stem[-6:], V=V, **params)
        self.df = pd.concat([self.df, pd.DataFrame([row])], ignore_index=True)
        log.info("TPE trial %d: fps=%.2f P=%.0f V=%.0f", trial.number,
                 r["fps_avg"], r["power_avg_mw"], V)
        return V

    # ── 停止判据 ───────────────────────────────────────────────
    def should_stop(self) -> tuple[bool, str]:
        if self.remaining() <= 0:
            return True, f"到达 {self.cfg.max_trials} 局上限"
        if not self.cfg.stop_on_convergence:
            return False, f"未开收敛判据，跑满 {self.cfg.max_trials} 局为止"
        good = self.df[self.df.fps_avg >= self.floor]
        k = self.cfg.stop_top_k
        if len(good) < k:
            return False, f"达标点 {len(good)} < {k}"
        top = good.nsmallest(k, "power_avg_mw")
        spread = top.power_avg_mw.max() - top.power_avg_mw.min()
        if spread < self.cfg.stop_power_spread_mw:
            return True, (f"达标 {len(good)} 点，功耗最低的 {k} 个跨度 "
                          f"{spread:.0f}mW < {self.cfg.stop_power_spread_mw}mW")
        return False, (f"达标 {len(good)} 点，最低 {k} 个功耗跨度 "
                       f"{spread:.0f}mW")

    def summary(self) -> str:
        good = self.df[self.df.fps_avg >= self.floor]
        lines = [f"trials={self.done_trials()}/{self.cfg.max_trials}  "
                 f"达标={len(good)}/{len(self.df)}"]
        if len(good):
            best = good.nsmallest(1, "V").iloc[0]
            lines.append(f"best V={best.V:.0f} fps={best.fps_avg:.2f} "
                         f"P={best.power_avg_mw:.0f}")
            lines.append(f"达标点功耗 {good.power_avg_mw.min():.0f}~"
                         f"{good.power_avg_mw.max():.0f}mW")
        return " | ".join(lines)
