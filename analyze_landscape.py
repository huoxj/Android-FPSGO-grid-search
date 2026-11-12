"""搜索空间地形分析：PCA + 分数面 + TPE 探索路线。

输入：gs/coarse-1 的 100 局（50 随机 + 50 TPE）+ metrics.csv
输出：figs/ 下的图 + 一份统计摘要
"""
import json
import sys
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import cm
import matplotlib.font_manager as fm

for _f in ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
           "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
    if Path(_f).exists():
        fm.fontManager.addfont(_f)
plt.rcParams["font.family"] = "Noto Serif CJK SC"
plt.rcParams["axes.unicode_minus"] = False

sys.path.insert(0, "src")
from config import get_config                      # noqa: E402
import optuna                                      # noqa: E402

optuna.logging.set_verbosity(optuna.logging.WARNING)
OUT = Path("/tmp/landscape")
OUT.mkdir(exist_ok=True)
FLOOR, LAM = 118.0, 750.0

# ── 数据 ────────────────────────────────────────────────────────────
cfg = get_config()
import lhs_topup as L                              # noqa: E402
import fpsgo_params_space as sp                    # noqa: E402

axes = [a for a in cfg.space_params if a in sp.SPEC]      # 自由轴（不含 gap）

meta = {}
for f in sorted(Path("gs/coarse-1").glob("*.json")):
    d = json.loads(f.read_text())
    meta[d["time"][11:19]] = dict(params={k: int(v) for k, v in d["grid_params"].items()},
                                  z53=d["start_temps"]["zone53"] / 1000,
                                  z0=d["start_temps"]["zone0"] / 1000)
import pandas as pd                                # noqa: E402
met = pd.read_csv("gs/coarse-1/metrics.csv")
met = met[["time", "fps_avg", "fps_std", "jank", "power_avg_mw"]]

study = optuna.load_study(study_name="coarse", storage="sqlite:///gs/coarse-1/study.db")
order = {}
for t in study.trials:
    if t.state != optuna.trial.TrialState.COMPLETE:
        continue
    order[t.number] = "random" if t.user_attrs.get("warm") else "tpe"
# 把 study trial 的参数按时间对上 run
rows = []
for tnum in sorted(order):
    t = study.trials[tnum]
    full = L.complete(dict(t.params), cfg.space_params)
    cand = [k for k, r in meta.items()
            if all(r["params"].get(a) == full.get(a) for a in
                   ("limit_cfreq", "limit_rfreq", "boost_affinity", "separate_aa",
                    "separate_pct_b", "separate_pct_other", "qr_t2wnt_x",
                    "second_group_num", "cm_big_cap", "cm_tdiff", "ultra_rescue"))]
    if len(cand) != 1:
        continue
    key = cand[0]
    m = met[met.time == key]
    if not len(m):
        continue
    mm = m.iloc[0]
    rows.append(dict(trial=tnum, kind=order[tnum], time=key,
                     fps=mm.fps_avg, std=mm.fps_std, jank=mm.jank, P=mm.power_avg_mw,
                     z53=meta[key]["z53"],
                     V=mm.power_avg_mw + LAM * max(0.0, FLOOR - mm.fps_avg),
                     **{a: meta[key]["params"][a] for a in axes}))
df = pd.DataFrame(rows)
print(f"对齐到 {len(df)} 局（random {sum(df.kind=='random')} / tpe {sum(df.kind=='tpe')}）")

# ── PCA（参数空间标准化到 [0,1]）───────────────────────────────────
X = []
for a in axes:
    v = df[a].to_numpy(float)
    lo, hi = v.min(), v.max()
    X.append(np.zeros_like(v) if hi == lo else (v - lo) / (hi - lo))
X = np.array(X).T
Xc = X - X.mean(0)
U, S, Vt = np.linalg.svd(Xc, full_matrices=False)
evr = S**2 / (S**2).sum()
PC = U * S
print("解释方差比:", np.round(evr[:5], 3))

fig, ax = plt.subplots(figsize=(9, 7))
sc = ax.scatter(PC[:, 0], PC[:, 1], c=np.clip(df.V, 4200, 9000), cmap="turbo_r",
                s=60, edgecolor="k", linewidth=.4, zorder=3)
for kind, mk, col in (("random", "o", "#888"), ("tpe", "^", "#000")):
    sel = df.kind == kind
    ax.scatter(PC[sel, 0], PC[sel, 1], facecolor="none", edgecolor=col,
               marker=mk, s=110, linewidth=1.0, zorder=4, label=kind)
tp = df[df.kind == "tpe"].sort_values("trial")
idx = [df.index[df.trial == t][0] for t in tp.trial]
ax.plot(PC[idx, 0], PC[idx, 1], "-", color="#444", lw=.9, alpha=.8, zorder=2,
        label="TPE 路线")
ax.plot(PC[idx[0], 0], PC[idx[0], 1], "o", color="red", ms=9, zorder=5, label="TPE 起点")
ax.plot(PC[idx[-1], 0], PC[idx[-1], 1], "*", color="red", ms=15, zorder=5, label="TPE 终点")
plt.colorbar(sc, label="V (mW，越低越好)")
ax.set_xlabel(f"PC1 ({evr[0]*100:.1f}%)"); ax.set_ylabel(f"PC2 ({evr[1]*100:.1f}%)")
ax.set_title("参数空间 PCA：100 局的位置与 TPE 路线")
ax.legend(loc="best", fontsize=8); ax.grid(alpha=.25)
fig.tight_layout(); fig.savefig(OUT / "fig1_pca_path.png", dpi=130); plt.close(fig)

# ── 拟合地形面 ──────────────────────────────────────────────────────
from scipy.interpolate import Rbf                     # noqa: E402
x, y, z = PC[:, 0], PC[:, 1], np.log10(np.clip(df.V, 4200, 30000))
gi = np.linspace(-.05, 1.05, 120)
gx, gy = np.meshgrid(np.quantile(x, [0, 1]).tolist() and np.linspace(x.min(), x.max(), 120),
                     np.linspace(y.min(), y.max(), 120))
rbf = Rbf(x, y, z, function="multiquadric", smooth=0.15)
gz = rbf(gx, gy)
fig, ax = plt.subplots(figsize=(9, 7))
cf = ax.contourf(gx, gy, gz, levels=18, cmap="turbo_r", alpha=.9)
ax.contour(gx, gy, gz, levels=18, colors="k", linewidths=.25, alpha=.4)
plt.colorbar(cf, label="log10(V)")
ax.scatter(x, y, c="w", s=14, edgecolor="k", linewidth=.3, zorder=3)
ax.plot(x[idx], y[idx], "-", color="magenta", lw=1.6, zorder=4, label="TPE 路线")
ax.plot(x[idx[0]], y[idx[0]], "o", color="lime", ms=9, zorder=5, mec="k")
ax.plot(x[idx[-1]], y[idx[-1]], "*", color="red", ms=16, zorder=5, mec="k")
ax.set_xlabel(f"PC1 ({evr[0]*100:.1f}%)"); ax.set_ylabel(f"PC2 ({evr[1]*100:.1f}%)")
ax.set_title("拟合的 V 地形（RBF 平滑面）+ TPE 路线\n注意：100 个散点拟合出的面只在采样区内可信")
ax.legend(fontsize=8); ax.grid(alpha=.2, color="w")
fig.tight_layout(); fig.savefig(OUT / "fig2_landscape.png", dpi=130); plt.close(fig)

# ── 探索诊断 ────────────────────────────────────────────────────────
d_prev = []
for i, r in enumerate(df.itertuples()):
    if i == 0:
        d_prev.append(np.nan); continue
    p = X[i]
    d = np.linalg.norm(X[:i] - p, axis=1).min()
    d_prev.append(d)
df["d_prev"] = d_prev

fig, axes2 = plt.subplots(1, 2, figsize=(13, 5))
a = axes2[0]
a.scatter(np.arange(len(df)), np.log10(df.V), c=np.where(df.kind == "tpe", "crimson", "gray"),
          s=22, label="V（红=TPE）")
best = np.minimum.accumulate(df.V.to_numpy())
a.plot(np.arange(len(df)), np.log10(best), "k-", lw=1.5, label="累计最优")
a.axvline(50, color="b", ls="--", lw=1); a.set_xlabel("局序"); a.set_ylabel("log10(V)")
a.set_title("分数轨迹（蓝线 = 随机/TPE 分界）"); a.legend(fontsize=8); a.grid(alpha=.3)
b = axes2[1]
for kind, col in (("random", "gray"), ("tpe", "crimson")):
    s = df[df.kind == kind]
    b.scatter(np.arange(len(s)), s.d_prev, c=col, s=22, label=kind)
b.set_xlabel("该组内的局序"); b.set_ylabel("到最近已测点的距离（参数空间）")
b.set_title("新点的新颖度：TPE 是否在重复老区域"); b.legend(fontsize=8); b.grid(alpha=.3)
fig.tight_layout(); fig.savefig(OUT / "fig3_explore.png", dpi=130); plt.close(fig)

# ── 汇聚度：最优簇有多紧 ────────────────────────────────────────────
good = df[df.fps >= FLOOR]
if len(good) >= 10:
    top10 = good.nsmallest(10, "V")
    tidx = [df.index[df.trial == t][0] for t in top10.trial]
    Dtop = np.linalg.norm(X[tidx][:, None, :] - X[tidx][None, :, :], axis=2)
    Dall = np.linalg.norm(X[:, None, :] - X[None, :, :], axis=2)
    iu = np.triu_indices(len(tidx), 1)
    iu_all = np.triu_indices(len(X), 1)
    print(f"\n汇聚度（参数空间，已归一化到各轴 [0,1]）：")
    print(f"  达标点最低 10 个两两距离：中位 {np.median(Dtop[iu]):.3f}")
    print(f"  全部 100 局两两距离：    中位 {np.median(Dall[iu_all]):.3f}")
    print(f"  比值 {np.median(Dtop[iu])/np.median(Dall[iu_all]):.2f}（<1 = 最优簇更紧）")

print(f"\n图写到 {OUT}/")
