# grid-search-pipeline

`grid-search` 的 fork，只做**粗档随机搜索**：不跑满长对局，只跑开局 150s，
用随机撒点代替笛卡尔积，结果按一个标量 V 排序。

上游的完整文档保留在 `README.upstream.md`。

## 与上游的四处差异

| | 上游 grid-search | 这个 fork |
|---|---|---|
| 参数空间 | `[grid]` 显式档位 × 笛卡尔积 | `[space]` 声明范围/候选，随机抽 N 个元组 |
| 单局时长 | 600s 全长 | 150s（开局段，不需要 seek） |
| 前置流程 | 充电到 100% + 热机 + 等温度回落 | 按需充电（≥65% 直接跑）+ 跳过热机/温度门槛 |
| 结果 | fps / power / jank 明细 | 以上 + `V = P_avg + λ×max(0, 118−FPS)` 排名 |

## 用法

### 1. 配搜索空间

`config.toml` 的 `[space]`，一行一个维度：

```toml
[space]
limit_cfreq   = "2100000..2800000 step 100000"   # 整数格子，两端含
limit_cfreq_m = "2000000..2600000 step 100000"
gcc_enable    = [1, 2]                            # 显式候选（档位/flag）
blc_boost     = "90..100 step 1"
```

范围里除不尽的值会被**警告**而不是静默丢掉（`2800` 那种"以为搜到了其实没有"的坑）。
每条轴独立均匀采样，抽到的点互不重复。

参数名必须是 `src/models/fpsgo_params.py` 里声明的字段；越界会在撒点阶段就被
pydantic 拦住，不会等到跑完一局才发现。

模型现在有 32 个字段：22 个原有（每局必写）+ 10 个 2026-11 从 fpsgo_v8 源码新增的
（`boost_affinity`、`heavy_group_num`、`second_group_num`、`separate_pct_b/m/other`、
`quota_v2_diff_clamp_min/max`、`rl_learning_rate_p/n`）。
**新字段默认 None = 不写**，只在你要搜它时才碰设备——避免把厂商调好的值刷成我们的默认值。

### 2. 跑

```bash
uv sync            # 首次
uv run python src/main.py
```

50 局、单局 150s，单点约 4–6 分钟（省掉了 ready 等待 5.9 min 和涓流充电）。

断点续跑沿用上游的 checkpoint 机制：同样的 `output_dir` + 同样的 `space_seed`
会重现同样的 50 个点，已跑过的自动跳过。

### 3. 看结果

跑完自动起 webui（`webui_port`），或直接生成文本报告。

报告里多一段 `## value ranking`：

```
## value ranking  V = P_avg + 750×max(0, 118−FPS)  (best first)
 time   fps  P_avg  below      V
10:00 119.4   4200    0.0 4200.0     <- 达标，纯比功耗
10:16 117.2   4000    0.8 4600.0     <- 省了 200mW 但掉 0.8 帧，按 750 折算更差
```

`value_lambda` / `value_fps_floor` 在 `config.toml` 根级可调。粗档用 750（比全长档严），
因为稳定段帧率普遍 119+，惩罚项只在"崩了"时触发，粗档实质是按功耗排序 + 剔除崩坏。

## 这个档位能做什么 / 不能做什么

- **能**：筛掉崩坏和高功耗的组合。
- **不能**：看团战段掉帧。稳定段的参数区分度本来就低（实测 qrx 三档只差 0.39 fps），
  所以"跑出来都差不多"是正常的，不是程序错了。

## 尚未实现

- TPE / 贝叶斯采样（现在是纯随机，留作对照基线）
- 粗档 → 精档的自动晋级
- 跨回放 / 跨设备的迁移

## 改动位置

- 新增 `src/fpsgo_params_space.py`（空间声明 + 撒点）
- `src/config.py`：`space*` / `value_*` / `power.charge_skip_above` / `power.skip_ready`
- `src/main.py`：space 优先于 grid、按需充电、跳过 ready 门槛
- `src/report.py`：`value_score` + `## value ranking` 段
