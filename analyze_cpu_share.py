"""拆解功耗：CPU 到底占多少。

用 trace 里的 cpufreq + cpu.times + cpuidle，在 RUN_START..RUN_END 窗口内算
每簇的加权平均频率、非 idle 占比，然后按粗略的功耗模型估 CPU 侧功耗，
剩下的就是 GPU/屏幕/其它。
"""
import sys
from pathlib import Path

sys.path.insert(0, "src")
from perfetto.trace_processor import TraceProcessor, TraceProcessorConfig   # noqa: E402

SQL_MARKS = "SELECT ts FROM android_logs WHERE tag='grid' ORDER BY ts"

BIN = "vendor/perfetto/tp_shell_bin"
RUN_DUR = 150.0


def cluster_of(cpu):
    return "little(0-3)" if cpu <= 3 else "big(4-7)"


def analyze(path):
    tp = TraceProcessor(file_path=path, config=TraceProcessorConfig(bin_path=BIN))
    try:
        ms = tp.query(SQL_MARKS).as_pandas_dataframe()
        if not len(ms):
            return None
        lo = int(ms["ts"].iloc[0])
        hi = lo + int(RUN_DUR * 1e9)

        # 时间加权的平均频率（用 counter 的阶梯积分）
        freq = tp.query(f"""
            select ct.cpu as cpu, c.value as v, c.ts as ts,
                   lead(c.ts, 1, {hi}) over (partition by c.track_id order by c.ts) as ts_next
            from counter c join cpu_counter_track ct on c.track_id = ct.id
            where ct.name = 'cpufreq' and c.ts < {hi}
        """).as_pandas_dataframe()
        freq["dt"] = (freq.ts_next.clip(upper=hi) - freq.ts).clip(lower=0)
        per = {}
        for _, r in freq.iterrows():
            c = cluster_of(int(r["cpu"]))
            a = per.setdefault(c, [0.0, 0.0])
            a[0] += float(r["v"]) * float(r["dt"])
            a[1] += float(r["dt"])

        # busy 占比：cpu.times 是单调累计计数器 → 取窗口内首末差值
        tm = tp.query(f"""
            select ct.name as name, ct.cpu as cpu, c.ts as ts, c.value as v
            from counter c join cpu_counter_track ct on c.track_id = ct.id
            where ct.name like 'cpu.times.%' and c.ts < {hi}
        """).as_pandas_dataframe()
        tm = tm[tm.ts < hi]
        busy, total = {}, {}
        for (cpu, nm), g in tm.groupby(["cpu", "name"]):
            g = g.sort_values("ts")
            d = float(g.v.iloc[-1]) - float(g.v.iloc[0])
            c = cluster_of(int(cpu))
            total[c] = max(total.get(c, 0.0), d) if nm.endswith("idle_ns") else total.get(c, 0.0)
            if nm.endswith("idle_ns"):
                total[c] = max(total.get(c, 0.0), d)
            elif nm.endswith("io_wait_ns"):
                continue
            else:
                busy[c] = busy.get(c, 0.0) + d
        return dict(path=Path(path).name,
                    **{f"freq_{k}": v[0] / v[1] / 1000 for k, v in per.items() if v[1]},
                    **{f"busy_{k}": busy.get(k, 0) / (4 * (hi - lo)) for k in total})
    finally:
        tp.close()


if __name__ == "__main__":
    for p in sys.argv[1:]:
        r = analyze(p)
        if r:
            print(f"{r['path']}:")
            for k, v in r.items():
                if k == "path":
                    continue
                unit = "MHz" if k.startswith("freq") else "%"
                val = f"{v:.0f}" if k.startswith("freq") else f"{v*100:.1f}"
                print(f"    {k:14s} {val:>8s} {unit}")
