"""全量 100 局：大核高频驻留 vs 功耗，输出 CSV 供回归。

对每局算（RUN_START 后 150s 窗口）：
  hi24 = 大核(4-7)时间落在 >=2.4GHz 的比例（按 4 核算平均，0-1）
  hi28 = >=2.8GHz 的比例
  freq_big / freq_little = 时间加权平均频率
"""
import json
import sys

sys.path.insert(0, "src")
import pandas as pd                                                        # noqa: E402
from pathlib import Path                                                   # noqa: E402
from perfetto.trace_processor import TraceProcessor, TraceProcessorConfig  # noqa: E402

BIN = "vendor/perfetto/tp_shell_bin"
RUN = 150.0
OUT = "gs/coarse-1/residency.csv"


def residency(tp, lo, hi):
    d = tp.query(f"""
        select ct.cpu as cpu, c.value as f, c.ts as ts,
               lead(c.ts, 1, {hi}) over (partition by c.track_id order by c.ts) as ts_next
        from counter c join cpu_counter_track ct on c.track_id = ct.id
        where ct.name = 'cpufreq' and c.ts < {hi}
    """).as_pandas_dataframe()
    d["dt"] = ((d.ts_next.clip(upper=hi) - d.ts) / 1e9).clip(lower=0)
    out = {}
    for tag, cpu_min in (("big", 4), ("little", 0)):
        b = d[(d.cpu >= cpu_min) & (d.cpu < cpu_min + 4)]
        tot = b["dt"].sum() / 4
        if tot <= 0:
            continue
        out[f"freq_{tag}"] = (b.f * b["dt"]).sum() / b["dt"].sum() / 1000
        if tag == "big":
            out["hi24"] = b[b.f >= 2400000]["dt"].sum() / tot
            out["hi28"] = b[b.f >= 2800000]["dt"].sum() / tot
    return out


def main():
    met = pd.read_csv("gs/coarse-1/metrics.csv")
    met["time"] = met.time.astype(str)
    recs = {}
    for p in sorted(Path("gs/coarse-1").glob("2026*.json")):
        d = json.loads(p.read_text())
        recs[d["time"][11:19]] = d
    rows = []
    for i, (k, d) in enumerate(sorted(recs.items()), 1):
        tp = TraceProcessor(file_path=d["trace_path"],
                            config=TraceProcessorConfig(bin_path=BIN))
        try:
            ms = tp.query("SELECT ts FROM android_logs WHERE tag='grid' ORDER BY ts").as_pandas_dataframe()
            if not len(ms):
                continue
            lo = int(ms.ts.iloc[0])
            r = residency(tp, lo, lo + int(RUN * 1e9))
        finally:
            tp.close()
        m = met[met.time == k]
        r.update(time=k, fps=float(m.fps_avg.iloc[0]) if len(m) else None,
                 P=float(m.power_avg_mw.iloc[0]) if len(m) else None,
                 **d["grid_params"])
        rows.append(r)
        if i % 10 == 0:
            print(f"  ...{i}/{len(recs)}", flush=True)
    pd.DataFrame(rows).to_csv(OUT, index=False)
    print(f"写完 {OUT}，{len(rows)} 行")


if __name__ == "__main__":
    main()
