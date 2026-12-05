from typing import Any

from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings, SettingsConfigDict,
    TomlConfigSettingsSource
)


class PerfettoConfig(BaseModel):

    config_dir: str = Field(
        default="./perfetto_configs",
        description="Perfetto config file dir"
    )

    profile: str = Field(
        default="sgame",
        description="Perfetto config profile: <config_dir>/<profile>.txtpb"
    )

# ========== Game Specific Configurations ===========

class SgameConfig(BaseModel):
    
    package_name: str = "com.tencent.tmgp.sgame"
    package_name_short: str = "cent.tmgp.sgame"

    activity_name: str = "com.tencent.tmgp.sgame.SGameActivity"

    resource_dir: str = "./resources/sgame"

    # Replay picker card grid (landscape frame, 2720x1224), measured
    # on-device: card0 = first card center, 6 per row, 2 visible rows
    # (repeat <= 12 without scrolling)
    replay_grid: dict = Field(
        default_factory=lambda: {
            "card0": [560, 487], "dx": 346, "dy": 500, "cols": 6,
        },
    )

    # Vendor thermal policy switched right after timeline 0, before the
    # fpsgo params (a switch rewrites the cluster frequency ceilings).
    # Empty string = leave the device policy alone.
    thermal_policy: str = Field(
        default="thermal_policy_08.conf",
        description="thermal_intf policy applied each run; '' = skip"
    )

# =========== Power measurement ==============

class PowerConfig(BaseModel):
    # Software charge-cut via /proc/tc_charger_cmd/en_power_path (X6873).
    # Required for meaningful batt.power_mw; runs fail loudly on devices
    # without the node - disable there.
    enable: bool = Field(
        default=True,
        description="Cut charging during runs for battery-side power measurement"
    )
    # Warm-up burn before the ready wait: cold devices take hours to cool
    # INTO the hot band; a controlled burn takes tens of minutes.
    warmup: bool = Field(
        default=True,
        description="Play a replay before each run so the ready gate passes quickly"
    )
    # Each run starts from a full battery: charge with the screen off until
    # the gauge reaches this, KEEP charging through warmup and the ready
    # wait, and cut only right before the run itself.
    charge_target: int = Field(
        default=100, ge=1, le=100,
        description="Battery capacity (%%) to wait for before each run"
    )
    charge_wait_max: int = Field(
        default=7200,
        description="Max seconds to wait for the charge target"
    )
    # Topping off is the slow, tapered part of a charge. A coarse 150s run
    # spends ~1% of the gauge, so re-charging every cycle buys nothing: only
    # charge when the gauge has fallen below this floor (0 = always charge).
    charge_skip_above: int = Field(
        default=0, ge=0, le=100,
        description="Skip the charge wait when the battery is at/above this %"
    )
    # The ready gate waits for the device to cool into the run band while the
    # charger is still on. Unbounded before; a device that cannot cool (a hot
    # room, a case, a broken fan) used to stall the batch forever.
    ready_wait_max: int = Field(
        default=1800,
        description="Max seconds to wait for the ready gate before giving up"
    )
    # Warm-up = play replay card 0 until the thermal plateau is reached;
    # this cap only matters for slow cold starts.
    warmup_secs: int = Field(
        default=900, ge=0,
        description="Warm-up playback cap in seconds (0 = skip)"
    )
    # The ready gate waits for the device to cool INTO the run band. With the
    # thermal policy off, a 9C start-temperature span moves fps by <=0.3fps and
    # power by ~14mW/C - far below the effects worth optimising - so the wait
    # costs minutes for nothing. Start temperature is still recorded per run.
    skip_ready: bool = Field(
        default=False,
        description="Skip the cool-down / ready temperature gate"
    )

# =========== Config root ==============

class TpeConfig(BaseModel):
    """Optuna TPE 逐点搜索（R1B2）。warm start 用 output_dir 里已跑的结果。"""
    enable: bool = Field(
        default=False,
        description="Ask Optuna for each point instead of using the precomputed grid")
    max_trials: int = Field(
        default=75, ge=1,
        description="study 里的总 trial 上限（含 warm start 灌入的历史点）")
    stop_on_convergence: bool = Field(
        default=True,
        description="达标点的功耗跨度收敛后提前停；关掉就只按 max_trials 跑满")
    stop_top_k: int = Field(
        default=10, ge=2,
        description="停止判据看达标点里功耗最低的 k 个")
    stop_power_spread_mw: float = Field(
        default=500.0, gt=0,
        description="这 k 个点的功耗跨度低于它即停（粗档没有分辨率了）")
    mutate_every: int = Field(
        default=5, ge=0,
        description="每 N 局插一个「变异」点（随机抽一批取离已跑点最远的）；0 = 关")


class SeedConfig(BaseModel):
    """「先跑种子局、再 TPE」模式（coarse-full-1）。

    与原来的纯 TPE 模式互不干扰：enable=False 时 main.py 走原路径，
    连 warm start 的时机都不变。打开后先从上一轮挑种子点全长重跑一遍，
    再让 TPE 基于这批新数据提问（warm start 推迟到第一个 TPE 局之前）。
    """
    enable: bool = Field(
        default=False,
        description="先跑种子局（从 from_dir 里挑）再 TPE；关掉等于原来的纯 TPE")
    from_dir: str = Field(
        default="",
        description="从哪一轮挑种子：读它的 run JSON 拿参数、metrics_file 拿成绩")
    metrics_file: str = Field(
        default="metrics.csv",
        description="from_dir 里的指标文件名（需含 time/fps_avg/power_avg_mw 列）")
    min_fps: float = Field(
        default=118.0,
        description="只挑平均帧率高于它的点")
    max_runs: int = Field(
        default=20, ge=1,
        description="种子局上限；一层 Pareto 不够就从下一层继续取")


class Config(BaseSettings):

    output_dir: str = Field(
        default="gs/test",
        description="Output directory for traces and metadata"
    )

    log_level: str = Field(
        default="INFO",
        description="Log level for console and file (DEBUG shows every screen-sync miss)"
    )

    # Port of the result UI that launches automatically when a batch ends.
    webui_port: int = Field(
        default=8787, ge=1, le=65535,
        description="Port for the auto-launched result webui"
    )

    grid: dict[str, list] = Field(
        default_factory=dict,
        description="FPSGO param axes for grid search. Key 'a,b' = joint axis"
    )

    # 只声明「哪些参数变化」；取值集合和序约束硬编码在 fpsgo_params_space.py。
    space_params: list[str] = Field(
        default_factory=list,
        description="Param names to vary; values live in SPEC "
                    "(fpsgo_params_space.py)"
    )
    space_trials: int = Field(
        default=50, ge=1,
        description="How many points to draw from `space`"
    )
    space_seed: int | None = Field(
        default=None,
        description="Seed for the space sampler; None = a fresh random seed"
    )
    space_mode: str = Field(
        default="random",
        description="random = i.i.d. 撒点；lhs = 每轴分 10 桶、按缺口加权选桶（边际均匀）"
    )
    # Ranking score: V = power_mw + lambda * max(0, fps_floor - fps).
    # lambda is the price (mW) of one missing frame; a stricter lambda means
    # "rather spend power than drop a frame".
    value_lambda: float = Field(
        default=750.0,
        description="Penalty in mW per frame below value_fps_floor"
    )
    value_fps_floor: float = Field(
        default=118.0,
        description="Frame-rate floor used by the value score"
    )

    # Per-run replay card index. 'group' = one replay per repeat group
    # (group g plays card g: each combo is validated across scenarios
    # instead of repeating one replay). 'fixed' always uses replay_index.
    # Card indices 0..11 (2 rows x 6 visible without scrolling).
    replay_index_mode: str = Field(
        default="group",
        description="'group' (per repeat group) or 'fixed'"
    )
    replay_index: int = Field(
        default=0,
        description="Explicit replay card index when replay_index_mode='fixed'"
    )

    run_duration: int = Field(
        default=600,
        description="Single run valid duration"
    )

    repeats: int = Field(
        default=3, ge=1,
        description="Runs per grid combo (one run per replay group)"
    )

    shuffle_seed: int | None = Field(
        default=None,
        description="Seed for run-order shuffle; None = random"
    )

    run_max_attempts: int = Field(
        default=8,
        description="Max attempts for a single run"
    )

    backoff_initial_secs: int = Field(
        default=15,
        description="Initial backoff duration on single run"
    )

    early_stop_dur: int = Field(
        default=60,
        description="Duration for early stopping check"
    )

    early_stop_check_interval: int = Field(
        default=5,
        description="Interval for early stopping check"
    )

    early_stop_fps_threshold: int = Field(
        default=0,
        description="Early-stop FPS threshold; 0 disables early stopping"
    )

    # Per-zone ready temperature thresholds (milli-°C), simulating a
    # continuous-run hot state. Defaults are deliberately low/cold: real
    # values are game- and device-specific, see the per-game docs.
    # Zones are named by their `type` string, not by index: indices differ
    # per device (MT6897: battery=53/tsx=44; MT6878: battery=48/tsx=36), and
    # a stale index reads an unrelated sensor without erroring.
    ready_zone_soc_max: str = Field(
        default="soc_max",
        description="Thermal zone type for the SoC gate"
    )
    ready_zone_tsx: str = Field(
        default="tsx-ntc",
        description="Thermal zone type for the TSX gate"
    )
    ready_zone_battery: str = Field(
        default="battery",
        description="Thermal zone type for the battery gate"
    )
    ready_temp_soc_max: int = Field(
        default=35000,
        description="Ready threshold for the SoC zone (soc_max)"
    )
    ready_temp_tsx: int = Field(
        default=35000,
        description="Ready threshold for the TSX zone (tsx-ntc)"
    )
    ready_temp_battery: int = Field(
        default=35000,
        description="Ready threshold for the battery zone"
    )

    perfetto: PerfettoConfig = PerfettoConfig()

    power: PowerConfig = PowerConfig()
    tpe: TpeConfig = TpeConfig()
    seed: SeedConfig = SeedConfig()

    # Game specific conf
    sgame: SgameConfig = SgameConfig()

    # Pydantic
    model_config = SettingsConfigDict(
        toml_file="config.toml",
        extra="ignore"
    )
    
    @classmethod
    def settings_customise_sources(
        cls, settings_cls,
        init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (TomlConfigSettingsSource(settings_cls), init_settings,
                env_settings, dotenv_settings, file_secret_settings)

_config: Config | None = None
def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config()
    return _config

