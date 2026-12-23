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
import random
from pathlib import Path

import optuna
import pandas as pd
from optuna.distributions import CategoricalDistribution, IntDistribution
from optuna.trial import create_trial

from config import get_config
from fpsgo_params_space import (DERIVED, FIXED, PIN, SPEC, _ok, gap_choices,
                                nearest_gap)
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)
optuna.logging.set_verbosity(optuna.logging.WARNING)

# 名义型：档位之间没有大小关系，不能当连续量建模
NOMINAL = {"boost_affinity", "separate_aa", "ultra_rescue"}

# 中核间距（kHz）：_m = 主轴 - 间距。0 = 与主轴相同。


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
        return CategoricalDistribution(gap_choices(name[4:]))
    vals, _ = SPEC[name]
    if name in NOMINAL:
        return CategoricalDistribution(vals)
    step = vals[1] - vals[0]
    if vals != list(range(vals[0], vals[-1] + 1, step)):
        # "0(=关) + 一段等差" 这种取值（limit_uclamp / limit_cfreq2cap）不是等差网格。
        # 走 categorical：语义上 0 是「关闭」，其余才是「压制档」，本来就是两种 regime。
        return CategoricalDistribution(vals)
    return IntDistribution(vals[0], vals[-1], step=step)


def _suggest(trial, name: str):
    d = _dist(name)
    if isinstance(d, CategoricalDistribution):
        return trial.suggest_categorical(name, d.choices)
    return trial.suggest_int(name, d.low, d.high, step=d.step)


def complete(free: dict) -> dict:
    """自由轴取值 -> 完整参数元组（派生 _m + 条件钉死 + 定死值）。"""
    p = dict(free)
    for name, (base, *_) in DERIVED.items():
        if name not in get_config().space_params:
            continue
        want = p.pop(_gap_name(name), 0)
        p[name] = p[base] - nearest_gap(name, p, want)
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
                multivariate=True,       # 建模轴间交互（R1B5：之前显式关了）
            ),
            storage=f"sqlite:///{self.out / 'study.db'}",
            load_if_exists=True,
        )
        self.df = self._load_metrics()
        # 每轴的 (min,max)，变异点算归一化距离用
        self._ranges = {}
        for a in self.axes:
            ch = gap_choices(a[4:]) if a.startswith("gap_") else SPEC[a][0]
            self._ranges[a] = (min(ch), max(ch))
        self._asked = 0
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
            if f.name.endswith(".metrics.json"):
                continue
            d = json.loads(f.read_text())
            g = dict(d["grid_params"])
            # 旧轮次的 JSON 里没有本轮新增的轴（那时不在 space_params 里），
            # 但运行时它们是按模型默认值写进设备的（0 = 关）——补默认值才等价。
            # 派生轴也要补：coarse-1 那轮它们不在 space_params 里，JSON 自然没有，
            # 但运行时设备上是模型默认值（0 = 关）。
            for a in self.axes:
                key = a[4:] if a.startswith("gap_") else a
                if key not in g:
                    g[key] = int(FpsgoParams.model_fields[key].default)
            # 派生轴存的是最终值，回填成 delta（= 基准 − 派生）才能当 Optuna 的 params。
            # 注意不能 max(0,..)：limit_ruclamp 的 delta 是负的（= uclamp + 5~30）。
            for name, (base, *_) in DERIVED.items():
                if name in g:
                    g[_gap_name(name)] = g.get(base, 0) - g[name]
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

    # ── 变异（防局部最优，R1B5）────────────────────────────────
    def _random_free(self, rng) -> dict:
        return {a: rng.choice(gap_choices(a[4:]) if a.startswith("gap_")
                              else SPEC[a][0]) for a in self.axes}

    def _vec(self, full: dict) -> tuple:
        """完整参数 -> 采样空间向量：自由轴取值，派生轴取 delta (= 基准 − 派生)。"""
        out = []
        for a in self.axes:
            if a.startswith("gap_"):
                out.append(float(full[DERIVED[a[4:]][0]] - full[a[4:]]))
            else:
                out.append(float(full[a]))
        return tuple(out)

    def _novelty(self, v: tuple) -> float:
        """到已跑点的最小归一化欧氏距离。"""
        best = float("inf")
        for _, r in self.df.iterrows():
            s = 0.0
            for i, a in enumerate(self.axes):
                lo, hi = self._ranges[a]
                if hi > lo:
                    s += ((v[i] - float(r[a])) / (hi - lo)) ** 2
            best = min(best, s)
        return best

    def _mutation_point(self, n_draw: int = 400):
        """变异：随机抽 n_draw 个合法点，取离已跑点最远的那个。

        TPE 的采集函数没有不确定性项（候选从 l(x) 采样），未探索区永远
        不会为了"降不确定性"被选中 —— 这就是它锁死的原因。这里直接用
        max-min 距离补上那一项，代价是零模型。
        """
        rng = random.Random()
        best, best_d = None, -1.0
        for _ in range(n_draw):
            free = self._random_free(rng)
            full = complete(free)
            if not _ok(full):
                continue
            try:
                FpsgoParams(**full)
            except Exception:
                continue
            if self._key(full) in self.seen:
                continue
            d = self._novelty(self._vec(full))
            if d > best_d:
                best, best_d = free, d
        return best

    def ask(self) -> tuple[dict, object]:
        """抽一个没跑过的点。重复点标 FAIL 后重抽，避免烧 5 分钟跑同一组。

        每 mutate_every 局改成「变异」点（去未探索区），其余走 TPE。
        """
        self._asked += 1
        every = self.cfg.mutate_every
        if every and self._asked % every == 0:
            free = self._mutation_point()
            if free is not None:
                # enqueue_trial 是 Optuna「下一个 trial 跑这个点」的正规入口
                self.study.enqueue_trial(dict(free))
                trial = self.study.ask()
                params = complete({a: _suggest(trial, a) for a in self.axes})
                self.seen.add(self._key(params))
                log.info("变异点（第 %d 次 ask）：去未探索区", self._asked)
                return params, trial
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
