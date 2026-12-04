import os
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from perfetto.trace_processor import TraceProcessor
from perfetto.trace_processor.api import TraceProcessorConfig

from config import get_config
from checkpoint import CheckpointMgr
from models.fpsgo_params import FpsgoParams

SQL_TS = "SELECT ts FROM actual_frame_timeline_slice WHERE ts >= {} AND ts < {} ORDER BY ts"
SQL_MARKERS = "SELECT ts FROM android_logs WHERE tag='grid' ORDER BY ts"
SQL_POWER = (
    "SELECT c.ts, t.name, c.value FROM counter c "
    "JOIN counter_track t ON c.track_id = t.id "
    "WHERE t.name IN ('batt.power_mw', 'batt.current_ua') "
    "AND c.ts >= {lo} AND c.ts < {hi} ORDER BY c.ts"
)
JANK_TIERS = {"small": 12.0, "jank": 16.67, "severe": 125.0}


def _power_stats(tp, lo: int, hi: int) -> dict:
    """Whole-device power inside the run window.

    Meaningful only in charge-cut runs; old traces (no voltage counter,
    no markers) yield {} and the report shows '-'.
    """
    df = tp.query(SQL_POWER.format(lo=lo, hi=hi)).as_pandas_dataframe()
    if df.empty:
        return {}
    pw = df[df["name"] == "batt.power_mw"]["value"].to_numpy(dtype=float)
    if not pw.size:
        return {}
    out = {
        "power_avg_mw": round(float(pw.mean()), 1),
        "power_median_mw": round(float(np.median(pw)), 1),
        "n_power": int(pw.size),
    }
    cur = df[df["name"] == "batt.current_ua"]["value"].to_numpy(dtype=float)
    if cur.size:
        # Ratio of discharging samples; <1.0 exposes charge-current
        # pollution (cut lost mid-run / charger reconnected)
        out["discharge_ratio"] = round(float((cur < 0).mean()), 4)
    return out


def value_score(row, lam: float, floor: float):
    """V = P_avg + lam * max(0, floor - fps); None when power is missing.

    One number per run so a batch can be ranked: a config that drops frames
    pays lam mW per frame, everything else is compared on power alone.
    """
    p, f = row.get("power_avg_mw"), row.get("fps_avg")
    if p is None or pd.isna(p) or f is None or pd.isna(f):
        return None
    return float(p) + lam * max(0.0, floor - float(f))


def analyze_trace(path: str) -> dict:
    tp_bin = Path("vendor/perfetto") / Path(
        "tp_shell_bin.exe" if os.name == "nt" else "tp_shell_bin"
    )
    if not tp_bin.is_file():
        raise FileNotFoundError(
            f"Missing tp_shell binary: {tp_bin}. Try reinstalling the program"
        )

    tp = TraceProcessor(
        file_path=path,
        config=TraceProcessorConfig(bin_path=str(tp_bin))
    )

    try:
        marks = tp.query(SQL_MARKERS).as_pandas_dataframe()
        if marks.empty:
            # Frame metrics are only meaningful inside the RUN_START window;
            # traces without the marker (pre-2026-10 pipeline) are skipped.
            print(f"no grid marker, skipping frame metrics: {path}")
            return {}
        # Run window = battle timeline 30s (RUN_START) .. +run_duration.
        # Everything before RUN_START is replay loading and must not count.
        run_dur = int(get_config().run_duration)
        lo = int(marks["ts"].iloc[0])
        hi = lo + run_dur * 1_000_000_000
        ts = tp.query(SQL_TS.format(lo, hi)) \
               .as_pandas_dataframe()["ts"] \
               .to_numpy(dtype=np.int64)
        if ts.size < 2:
            return {}
        gaps_ms = np.diff(ts) / 1e6
        fps_s = np.bincount((ts - lo) // 1_000_000_000)[1:-1]
        return {
            "n_frames": int(ts.size),
            "dur_s": float(run_dur),
            "fps_avg": float(ts.size / run_dur),
            "fps_std": float(fps_s.std(ddof=1) if fps_s.size > 1 else 0.0),
            **{
                f"{k}": int((gaps_ms > t).sum()) for k, t in JANK_TIERS.items()
            },
            **_power_stats(tp, lo, hi),
        }
    finally:
        tp.close()


def collect(output_dir: str) -> pd.DataFrame:
    rows = []
    for m in CheckpointMgr(output_dir).existing_runs:
        if not Path(m.trace_path).is_file():
            print(f"skip missing trace: {m.trace_path}")
            continue
        r = analyze_trace(m.trace_path)
        if r:
            r.update(time=m.time.strftime("%H:%M:%S"), params=m.grid_params)
            rows.append(r)
    return pd.DataFrame(rows).sort_values("time").reset_index(drop=True)


# ── 表格 ────────────────────────────────────────────────────────────────

def _abbr(key: str) -> str:
    fi = FpsgoParams.model_fields.get(key)
    if not fi:
        return key
    extra = fi.json_schema_extra
    if not isinstance(extra, dict):
        return key
    io = extra.get("fpsgo_io")
    abbr = io.get("abbr") if isinstance(io, dict) else None
    return abbr if isinstance(abbr, str) else key


def _mtable(df: pd.DataFrame) -> str:
    has_power = "power_avg_mw" in df.columns
    d = pd.DataFrame({
        "#": range(1, len(df) + 1),
        "time": df["time"],
        "n_frames": df["n_frames"].astype(int),
        "dur_s": df["dur_s"].round(1),
        "fps_avg": df["fps_avg"].round(2),
        "fps_std": df["fps_std"].round(2),
        "jank_s": df["small"].astype(int),
        "jank": df["jank"].astype(int),
        "jank_l": df["severe"].astype(int),
    })
    if has_power:
        # Traces without voltage counter/markers carry NaN -> '-'
        d["P_avg_mW"] = df["power_avg_mw"].round(0)
        d["disch%"] = (df["discharge_ratio"] * 100).round(1)
        d = d.fillna({"P_avg_mW": "-", "disch%": "-"})
    return d.to_string(index=False)


def _ptable(df: pd.DataFrame) -> str:
    p = pd.json_normalize(df["params"].tolist())
    p = p.rename(columns=lambda k: _abbr(k))
    p.insert(0, "#", range(1, len(p) + 1))
    return p.to_string(index=False)

def _gmean(gb, col: str, nd: int = 1) -> list[float]:
    return [round(float(v), nd) for v in gb[col].mean().to_numpy()]

def top5(df: pd.DataFrame, n: int = 5) -> str:
    top = df.sort_values("fps_avg", ascending=False).head(n)
    return _mtable(top) + "\n\nparams\n" + _ptable(top)


# ── pareto ──────────────────────────────────────────────────────────────

def _combo_stats(df: pd.DataFrame) -> pd.DataFrame:
    """One row per combo (params set), means over its runs.

    Power means skip NaN, so a combo with no charge-cut run gets NaN;
    disch_ok flags combos where every run carried a discharge_ratio.
    """
    gb = df.groupby(df["params"].map(lambda d: json.dumps(d, sort_keys=True)))
    out = pd.DataFrame({
        "params": gb.first()["params"].to_numpy(),
        "n": gb.size().to_numpy(),
        "fps_avg": gb["fps_avg"].mean().to_numpy(),
        "fps_std": gb["fps_std"].mean().to_numpy(),
        "jank": gb["jank"].mean().to_numpy(),
        "jank_l": gb["severe"].mean().to_numpy(),
    })
    has_disch = "discharge_ratio" in df.columns
    for col in ("power_avg_mw", "power_median_mw", "discharge_ratio"):
        out[col] = gb[col].mean().to_numpy() if col in df.columns else np.nan
    out["disch_ok"] = (
        gb["discharge_ratio"].count().to_numpy() == out["n"].to_numpy()
        if has_disch else False
    )
    return out


def pareto_front(combo_stats: pd.DataFrame) -> pd.DataFrame:
    """Front of the fps-max / power-min trade-off, sorted by power asc.

    combo_stats: one row per combo (see _combo_stats). Combos without
    power data (NaN) cannot be ranked and are dropped.
    """
    d = combo_stats[combo_stats["power_avg_mw"].notna()].copy()
    if d.empty:
        return d.reset_index(drop=True)
    fps = d["fps_avg"].to_numpy(dtype=float)
    pw = d["power_avg_mw"].to_numpy(dtype=float)
    # row i is dominated when some j has fps>=, power<=, one of them strict
    dominated = (
        (fps[None, :] >= fps[:, None]) & (pw[None, :] <= pw[:, None]) &
        ((fps[None, :] > fps[:, None]) | (pw[None, :] < pw[:, None]))
    ).any(axis=1)
    return d[~dominated].sort_values("power_avg_mw").reset_index(drop=True)


def _pareto_frames(front: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(metrics, params) display frames; row i of both is front row i."""
    m = pd.DataFrame({
        "#": range(1, len(front) + 1),
        "n": front["n"].astype(int),
        "fps_avg": front["fps_avg"].round(2),
        "fps_std": front["fps_std"].round(2),
        "jank": front["jank"].round(1),
        "jank_l": front["jank_l"].round(1),
        "P_avg_mW": front["power_avg_mw"].round(0),
        "P_med_mW": front["power_median_mw"].round(0),
    })
    disch = (front["discharge_ratio"] * 100).round(1)
    m["disch%"] = disch.where(front["disch_ok"].to_numpy(), "-")
    m = m.fillna({"P_med_mW": "-"})

    p = pd.json_normalize(front["params"].tolist())
    p = p.rename(columns=lambda k: _abbr(k))
    p.insert(0, "#", range(1, len(p) + 1))
    return m, p


def _pareto_lines(df: pd.DataFrame) -> list[str]:
    """Short per-front-combo lines for the console printout."""
    if "power_avg_mw" not in df.columns:
        return ["power data unavailable"]
    front = pareto_front(_combo_stats(df))
    if front.empty:
        return ["no combo with power data"]
    lines = []
    for i, r in enumerate(front.itertuples(), 1):
        ps = " ".join(f"{_abbr(k)}={v}" for k, v in sorted(r.params.items()))
        lines.append(
            f"#{i}  P_avg={r.power_avg_mw:.0f}mW  fps={r.fps_avg:.2f}  "
            f"jank={r.jank:.1f}  {ps}"
        )
    return lines


# ── 报告 ────────────────────────────────────────────────────────────────

def _value_section(df: pd.DataFrame) -> list[str]:
    """Value ranking block; empty when no run carries power data."""
    lam = get_config().value_lambda
    floor = get_config().value_fps_floor
    v = df.apply(lambda r: value_score(r, lam, floor), axis=1)
    if not v.notna().any():
        return []
    d = pd.DataFrame({
        "time": df["time"],
        "fps": df["fps_avg"].round(2),
        "P_avg": df["power_avg_mw"].round(0),
        "below": (floor - df["fps_avg"]).clip(lower=0).round(2),
        "V": v.round(0),
    }).sort_values("V")
    return ["", f"## value ranking  V = P_avg + {lam:g}×max(0, {floor:g}−FPS)  (best first)",
            d.fillna("-").to_string(index=False)]


def full_report(df: pd.DataFrame, output_dir: str) -> str:
    g_fps, g_jank = df["fps_avg"].mean(), df["jank"].mean()
    L = [
        f"# grid-search report  generated {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"output_dir {output_dir}   runs {len(df)}",
        "jank_s/jank/jank_l = gap>12ms/16.67ms/125ms 帧数 (独立计数可重叠); ",
        "fps_avg = 窗口内 actual_frame_timeline_slice 帧数 / run_duration；"
        "fps_std = 每秒帧数标准差",
        "",
        "## runs  (metrics)",
        _mtable(df),
        *_value_section(df),
        "## runs  (params)",
        _ptable(df),
    ]

    gb = df.groupby(df["params"].map(lambda d: json.dumps(d, sort_keys=True)))
    L += ["", "## combos"]
    if len(gb) == len(df):
        L.append(f"每个 param set 只跑 1 次 ({len(gb)} sets), 同 runs")
    else:
        # drop=True: the group key is named "params" too, reset_index()
        # would collide with the data column (pandas 3). _ptable only
        # reads the params column anyway.
        first = gb.first().reset_index(drop=True)
        agg = pd.DataFrame({
            "#": range(1, len(gb) + 1),
            "n": [len(sub) for _, sub in gb],
            "dur_s": _gmean(gb, "dur_s"),
            "fps_avg": _gmean(gb, "fps_avg", 2),
            "fps_std": _gmean(gb, "fps_std", 2),
            "jank_s": _gmean(gb, "small"),
            "jank": _gmean(gb, "jank"),
            "jank_l": _gmean(gb, "severe"),
        })
        L += [
            "metrics", agg.to_string(index=False), "", "params", _ptable(first)
        ]

    L += [
        "",
        f"## axes   global fps={g_fps:.2f} jank={g_jank:.1f} (每 run 均值)"
    ]
    for k in list(df.iloc[0]["params"]):
        g = df.groupby(df["params"].map(lambda d: d[k]))
        if g.ngroups < 2:
            continue
        rows = []
        for v, sub in g:
            rows.append([
                v, len(sub),
                f"{float(sub['fps_avg'].to_numpy(dtype=float).mean()):.2f}",
                f"{float(sub['fps_avg'].to_numpy(dtype=float).mean()) - g_fps:+.2f}",
                round(float(sub["small"].to_numpy(dtype=float).mean())),
                round(float(sub["jank"].to_numpy(dtype=float).mean())),
                f"{float(sub['jank'].to_numpy(dtype=float).mean()) - g_jank:+.1f}",
                round(float(sub["severe"].to_numpy(dtype=float).mean()))
            ])

        L.append(f"  {_abbr(k)}")
        L.append(
            pd.DataFrame(rows, columns=[
                "value", "n", "fps_avg", "d_fps", "jank_s", "jank", "d_jank",
                "jank_l"
            ]).to_string(index=False)
        )

    L += ["", "## pareto"]
    if "power_avg_mw" not in df.columns:
        L.append("power data unavailable")
    else:
        stats = _combo_stats(df)
        front = pareto_front(stats)
        n_nopower = int(stats["power_avg_mw"].isna().sum())
        if n_nopower:
            L.append(
                f"excluded {n_nopower} combo(s) without power data "
                "(no charge-cut run in the set)"
            )
        if front.empty:
            L.append("no combo with power data")
        else:
            m, p = _pareto_frames(front)
            L += [
                "pareto metrics  (power asc)",
                m.to_string(index=False),
                "",
                "pareto params",
                p.to_string(index=False),
            ]
    return "\n".join(L) + "\n"


def report(output_dir: str, top_n: int = 5) -> Path:
    df = collect(output_dir)
    if df.empty:
        raise RuntimeError(f"no analyzable trace in {output_dir}")
    print(f"\n=== top{top_n} by fps_avg ===")
    print(top5(df, top_n))
    print("\n=== pareto (power asc) ===")
    for line in _pareto_lines(df):
        print(line)
    path = Path(output_dir) / f"report_{datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text(full_report(df, output_dir))
    print(f"\nreport: {path}")
    return path

