import logging
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.fields import FieldInfo

from utils.adb import adb_shell
from utils.device_utils import get_tgid

logger = logging.getLogger(__name__)

_FBT_ATTR_PATH = "/sys/kernel/fpsgo/fbt/fbt_attr_by_pid"
_RENDER_INFO_PARAMS_PATH = "/sys/kernel/fpsgo/common/render_info_params"


def fbt_field(
    *,
    dump_name: str | None = None,
    abbr: str | None = None,
    **kw: Any
) -> Any:
    """per-pid fbt attr 参数。

    dump_name: render_info_params dump 里的键；缺省 = 字段名。
    （写入 fbt_attr_by_pid 的 cmd 始终用字段名。）

    返回 Any：让静态检查把默认值当字段默认处理（等同 pydantic 原生
    ``Field`` 在 dataclass_transform 下的豁免），避免
    ``Type "FieldInfo" is not assignable to "int"`` 误报。
    """
    return Field(
        **kw,
        json_schema_extra={"fpsgo_io": {
            "kind": "fbt", "dump_name": dump_name, "abbr": abbr
        }},
    )


def sysfs_field(node: str, abbr: str | None = None, **kw: Any) -> Any:
    """模块/内核 sysfs 参数：``echo {val} > {node}``。"""
    return Field(
        **kw,
        json_schema_extra={"fpsgo_io": {
            "kind": "sysfs", "node": node, "abbr": abbr
        }},
    )


class FpsgoParams(BaseModel):
    # 未知键当场报错，防 typo
    model_config = ConfigDict(extra="forbid")

    # ── per-pid fbt 通道 ──
    # 默认值 = 本机 (TECNO CN7c / MT6878) 出厂实测值，不是 MT6897 的历史值。
    # 只有「未列进 space_params」时才会用到这些默认值；被采样的轴不受影响。
    rescue_enable: int = fbt_field(
        default=0, ge=0, le=1,
        description="Rescue 开关 (0=off, 1=on)",
    )
    blc_boost: int = fbt_field(
        default=0, ge=0, le=2000,   # 源码 clamp(val, 0, 2000)
        abbr="blc",
        description="BLC boost 值 (百分比或偏移量)",
    )
    qr_t2wnt_x: int = fbt_field(
        default=0, ge=-100, le=100,
        abbr="qr_x",
        description="QR t2wnt X 偏移",
    )
    qr_t2wnt_y_p: int = fbt_field(
        default=100, ge=0, le=100,   # 本机出厂实测 100
        abbr="qr_yp",
        description="QR t2wnt Y 正偏移",
    )
    qr_t2wnt_y_n: int = fbt_field(
        default=0, ge=0, le=100,
        abbr="qr_yn",
        description="QR t2wnt Y 负偏移",
    )
    rescue_second_group: int = fbt_field(
        default=1, ge=0,
        description="Rescue second group 设置",
    )
    filter_frame_kmin: int = fbt_field(
        default=3, ge=0, dump_name="ff_k_min",
        description="K-min 滤波窗口大小 (帧数)",
    )
    gcc_enable: int = fbt_field(
        default=1, ge=0, le=2,
        abbr="gcc",
        description="GCC 使能 (0=off, 1=legacy, 2=version 2)",
    )
    gcc_fps_margin: int = fbt_field(
        default=0,
        description="GCC FPS margin",
    )
    gcc_down_step: int = fbt_field(
        default=10, ge=1,
        description="GCC down step 步长",
    )
    expected_fps_margin: int = fbt_field(
        default=-1,
        description="预期 FPS margin (-1=auto)",
    )
    rescue_second_time: int = fbt_field(
        default=1, ge=1,
        description="Rescue second time 窗口 (秒)",
    )

    # ── sysfs 通道 ──
    rescue_enhance_f: int = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/rescue_enhance_f",
        default=25, ge=0,
        abbr="qr_f",
        description="Rescue enhance 因子",
    )
    limit_rfreq: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_rfreq",
        default=0, ge=0,
        abbr="lim_r",
        description="大核回救天花板 (kHz)",
    )
    limit_rfreq_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_rfreq_m",
        default=0, ge=0, le=2660000,
        abbr="lim_rm",
        description="中核回救天花板 (kHz)",
    )
    limit_cfreq: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_cfreq",
        default=0, ge=0,
        abbr="lim_c",
        description="大核地板 (kHz)",
    )
    limit_cfreq_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_cfreq_m",
        default=0, ge=0, le=2660000,
        abbr="lim_cm",
        description="中核地板 (kHz)",
    )
    # 平时态（jerk == INACTIVE）的容量天花板，单位是 kHz —— 内核用
    # fbt_cluster_X2Y(..., FREQ, CAP) 换算成"相当于 X 频率的容量"再压 limit_max_cap。
    # 和 limit_cfreq 互补：limit_cfreq 只在 jerk 态生效（实测占 5~8% 时间），
    # 这个在**平时**生效，才是"平时压大核"的旋钮。0 = 不限。
    # 写入范围取自源码 FBT_SYSFS_WRITE_VALUE(..., 0, 4000000)。
    limit_cfreq2cap: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_cfreq2cap",
        default=0, ge=0, le=4000000,
        abbr="cap_c",
        description="平时态容量天花板，按大核频率计 (kHz, 0=不限)",
    )
    limit_cfreq2cap_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_cfreq2cap_m",
        default=0, ge=0, le=4000000,
        abbr="cap_cm",
        description="平时态容量天花板-中核 (kHz, 0=不限, 需 separate_aa)",
    )
    # 救援帧（jerk == FIRST）用的是 rfreq2cap 而不是 cfreq2cap，同 limit_ruclamp 的道理。
    limit_rfreq2cap: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_rfreq2cap",
        default=0, ge=0, le=4000000,
        abbr="cap_r",
        description="救援态容量天花板，按大核频率计 (kHz, 0=不限)",
    )
    limit_rfreq2cap_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_rfreq2cap_m",
        default=0, ge=0, le=4000000,
        abbr="cap_rm",
        description="救援态容量天花板-中核 (kHz, 0=不限, 需 separate_aa)",
    )
    # 容量上限（百分比 0-99，源码 limit_uclamp_store 只收 val<100）：每帧 boost 都生效，
    # 不受 minitop/suppress_ceiling 门禁。换算 freq ≈ pct% × 簇最高频点。
    limit_uclamp: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_uclamp",
        default=0, ge=0, le=99,
        abbr="lim_u",
        description="渲染组容量上限百分比 (0-99, 0=不限)",
    )
    limit_uclamp_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_uclamp_m",
        default=0, ge=0, le=99,
        abbr="lim_um",
        description="中核组容量上限百分比 (0-99, 需 separate_aa)",
    )
    # 救援帧（jerk != INACTIVE）用的是 ruclamp 而不是 uclamp，所以只设 uclamp 时
    # 卡顿期间上限会被抬回去。要一个"处处生效"的天花板，两组都得设。
    limit_ruclamp: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_ruclamp",
        default=0, ge=0, le=99,
        abbr="lim_ru",
        description="渲染组救援态容量上限百分比 (0-99, 0=不限)",
    )
    limit_ruclamp_m: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/limit_ruclamp_m",
        default=0, ge=0, le=99,
        abbr="lim_rum",
        description="中核组救援态容量上限百分比 (0-99, 需 separate_aa)",
    )
    # 分组开关：只有开了它，大核簇才会被 limit_*_m 压住
    separate_aa: int = sysfs_field(
        "/sys/kernel/fpsgo/fbt/enable_separate_aa",
        default=0, ge=0, le=1,
        abbr="sep_aa",
        description="分离 AA 分组开关 (0=关, 1=开)",
    )


    # ── 重负载分组（per-pid，2026-11 从 fpsgo_v8 源码核实）──
    # 边界取自 fbt_cpu.c 的 attr 写入口校验，不是文档估计值。
    # 默认 None = 不写，保持设备当前值（apply 会跳过 None）。
    boost_affinity: int | None = fbt_field(
        default=None, ge=0, le=6,
        abbr="baff",
        description="重负载绑核方案 0=off，1..6 不同绑法（<FPSGO_BAFFINITY_TOTAL=7）",
    )
    heavy_group_num: int | None = fbt_field(
        default=None, ge=0, le=10,
        abbr="hgn",
        description="heavy 组数量，0=auto（fallback 到 max_cl_core_num）",
    )
    second_group_num: int | None = fbt_field(
        default=None, ge=0, le=50,
        abbr="sgn",
        description="second 组数量（内核允许 0..50，不是文档说的 0..3）",
    )
    # 这三个只在 separate_aa 与 boost_affinity 同时非零时生效
    # （fbt_cpu.c:2333 的三连条件），单开无效。
    separate_pct_b: int | None = fbt_field(
        default=None, dump_name="pct_b", ge=0, le=199,
        abbr="pct_b",
        description="大核组算力打折 %，0=不打折，受 limit 到 100",
    )
    separate_pct_m: int | None = fbt_field(
        default=None, dump_name="pct_m", ge=0, le=199,
        abbr="pct_m",
        description="中核组算力打折 %，0=不打折，受 limit 到 100",
    )
    separate_pct_other: int | None = fbt_field(
        default=None, dump_name="pct_other", ge=0, le=100,
        abbr="pct_o",
        description="其它组算力打折 %（内核默认 100）",
    )
    quota_v2_diff_clamp_min: int | None = fbt_field(
        default=None, ge=-100, le=100,
        abbr="q2_min",
        description="gcc v2 / RL quota 增量下限（±100）",
    )
    quota_v2_diff_clamp_max: int | None = fbt_field(
        default=None, ge=-100, le=100,
        abbr="q2_max",
        description="gcc v2 / RL quota 增量上限（±100）",
    )

    # ── 厂商 v7.0 独有（设备实测节点存在；本地 fpsgo_v8 树里没有）──
    # 依据：/mnt/z1/cxliu/agent_wiki_vendor/fpsgo-mtk-v7 的二进制反查。
    ultra_rescue: int | None = sysfs_field(
        "/sys/kernel/fpsgo/fbt/ultra_rescue", default=None, ge=0, le=1,
        abbr="ultra",
        description="重载游戏在 rescue 阶段抬 DDR；被 fbt_set_limit(4)/fbt_do_jerk_boost/"
                    "fbt_check_max_blc_locked 读",
    )
    cm_big_cap: int | None = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/cm_big_cap", default=None, ge=0, le=100,
        abbr="cm_cap",
        description="负载阈值%；fbt_check_cm_limit 里 loading>cap 才继续往下走（cmp+b.le）",
    )
    cm_tdiff: int | None = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/cm_tdiff", default=None,
        ge=-100000000, le=100000000,
        abbr="cm_td",
        description="触发时间差，有符号（ldrsw）：ts+cm_tdiff 与另一时间戳比较，"
                    "负数=提前触发；设备当前 1000000",
    )

    # ── gcc v2 的 RL 模块（全局 module_param，内核不做边界校验）──
    # 设备实测：/sys/module/mtk_fpsgo/parameters/rl_expect_fps_margin = -1。
    # 它是 per-pid expected_fps_margin 的全局初值；per-pid 有值时以 per-pid 为准。
    rl_expect_fps_margin: int | None = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/rl_expect_fps_margin",
        default=None, ge=-1000, le=1000,
        abbr="rl_exp",
        description="全局 fps margin 初值（默认 -1=不调），per-pid expected_fps_margin 覆盖它",
    )
    rl_learning_rate_p: int | None = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/rl_learning_rate_p",
        default=None, ge=0, le=100,
        abbr="rl_lrp",
        description="RL 学习率（正向），内核默认 10，无 clamp，改错会影响整个 gcc v2",
    )
    rl_learning_rate_n: int | None = sysfs_field(
        "/sys/module/mtk_fpsgo/parameters/rl_learning_rate_n",
        default=None, ge=0, le=100,
        abbr="rl_lrn",
        description="RL 学习率（负向），内核默认 10，无 clamp",
    )

    @classmethod
    def default(cls) -> "FpsgoParams":
        return cls()

    @classmethod
    def read(cls, package_name: str) -> "FpsgoParams":
        """从设备读回全量参数，构造 FpsgoParams。"""
        # 1. Get tgid
        tgid = get_tgid(package_name)

        vals: dict[str, int] = {}

        # 2. sysfs 通道：逐节点 cat
        failures: list[str] = []
        for name, fi in _SYSFS_FIELDS:
            node = _io(fi)["node"]
            raw = adb_shell(f"cat {node}")
            # 有些节点回读带前缀（如 "separate_aa enable: 0"），取最后一个整数
            nums = re.findall(r"-?\d+", raw)
            if not nums:
                if name in _OPTIONAL:
                    vals[name] = None
                    continue
                failures.append(f"{node} (raw={raw!r})")
            else:
                vals[name] = int(nums[-1])
        if failures:
            raise RuntimeError(
                "Failed to read global FPSGO params: " + "; ".join(failures)
            )

        # 3. fbt 通道：render_info_params 单次 dump
        wanted = [(name, _fbt_dump_candidates(name, fi)) for name, fi in _FBT_FIELDS]
        fbt_read = _read_fbt_params(tgid, wanted)
        if fbt_read is None:
            raise RuntimeError(
                f"Failed to read fbt params for tgid={tgid} "
                f"from {_RENDER_INFO_PARAMS_PATH}"
            )
        missing = [name for name, _ in wanted
                   if name not in fbt_read and name not in _OPTIONAL]
        if missing:
            raise RuntimeError(
                f"fbt params missing fields for tgid={tgid}: {missing}"
            )
        vals.update(fbt_read)

        return cls(**vals)

    def apply(self, package_name: str) -> None:
        """全量写参数：fbt 通道 per-pid，sysfs 通道逐节点。"""
        # 1. Get tgid
        tgid = get_tgid(package_name)

        d = self.model_dump()

        # 2. per-pid fbt 通道（cmd = 字段名）
        for name, _ in _FBT_FIELDS:
            if d[name] is None:      # 未设置 = 不碰设备当前值
                continue
            adb_shell(f"echo '{name} s {tgid} {d[name]}' > {_FBT_ATTR_PATH}")

        # 3. sysfs 通道
        for name, fi in _SYSFS_FIELDS:
            if d[name] is None:
                continue
            node = _io(fi)["node"]
            adb_shell(f"echo {d[name]} > {node}")


def _io(fi: FieldInfo) -> dict[str, Any]:
    """取字段的 fpsgo_io 元数据。"""
    extra = fi.json_schema_extra
    meta = extra.get("fpsgo_io") if isinstance(extra, dict) else None
    if not isinstance(meta, dict):
        raise TypeError(
            f"fpsgo field '{_field_name_of(fi)}' lacks fpsgo_io metadata: "
            "declare with fbt_field()/sysfs_field()"
        )
    return meta


def _field_name_of(fi: FieldInfo) -> str:
    for name, other in FpsgoParams.model_fields.items():
        if other is fi:
            return name
    return "?"


def _fbt_dump_candidates(name: str, fi: FieldInfo) -> list[str]:
    """read 时在 dump header 里依次尝试的键：字段名优先，其次 dump_name。"""
    dump_name = _io(fi).get("dump_name")
    candidates = [name]
    if dump_name and dump_name != name:
        candidates.append(dump_name)
    return candidates


def _read_fbt_params(
    tgid: str, wanted: list[tuple[str, list[str]]]
) -> dict[str, int] | None:
    """Read per-pid fbt params from render_info_params.

    解析失败（节点不可读 / tgid 块不存在）返回 None → 调用方报错。
    """
    raw = adb_shell(f"cat {_RENDER_INFO_PARAMS_PATH}")
    if not raw:
        logger.warning(f"Cannot read {_RENDER_INFO_PARAMS_PATH}")
        return None
    return _parse_render_info_params(raw, tgid, wanted)


def _parse_render_info_params(
    dump: str, target_tgid: str, wanted: list[tuple[str, list[str]]]
) -> dict[str, int] | None:
    """Parse render_info_params dump, extract fbt params for the target tgid.

    参数名与数值的相对行/列由 dump 头部自动对齐（不写死）：
      1. 头部参数名（第一个 'NEW PID:' 块之前）→ 位置表 name → (row, col)
      2. 定位 'NEW PID: <pid>, <name>, <tgid>' 块（按第三字段 tgid 匹配）
      3. 块后固定行数的数值行，每行用正则提取整数（值之间可能混用
         空格/逗号，如 '1,   -1    0    0,    0,'）
      4. wanted 中每个 (model_field, 候选键) 按候选键依次在位置表查找。

    Returns {model_field: int, ...} 或 None。
    """
    lines = dump.splitlines()

    # ── 1. 定位 meta 行 + 数据块，解析头部参数名 ──
    # 布局：第 0 行 'NEW PID: PID, NAME, TGID'（meta，也是 NEW PID 开头！）
    #       之后若干行参数名
    #       之后每块 'NEW PID: <pid>, <name>, <tgid>' + 固定行数数值行
    pid_idx = [
        i for i, line in enumerate(lines) if line.startswith("NEW PID:")
    ]
    if len(pid_idx) < 2:
        logger.debug(
            "render_info_params dump: "
            "need meta + >=1 block, got %d NEW PID lines",
            len(pid_idx),
        )
        return None

    # 头部参数名：meta 行（pid_idx[0]）之后、第一个数据块（pid_idx[1]）之前
    header: list[list[str]] = []
    for line in lines[pid_idx[0] + 1 : pid_idx[1]]:
        names = [t.strip() for t in line.split(",") if t.strip()]
        if names:
            header.append(names)
    if not header:
        logger.debug("render_info_params dump: empty header")
        return None

    # 位置表：dump 参数名 → (相对行, 列)
    pos: dict[str, tuple[int, int]] = {}
    for r, names in enumerate(header):
        for c, name in enumerate(names):
            pos[name] = (r, c)

    # ── 2. 定位目标 tgid 的块（NEW PID 行的第三字段是 tgid） ──
    block_start = None
    for i in pid_idx[1:]:  # 跳过 meta 行，从第一个数据块开始
        m = re.match(r"NEW PID:\s*(\d+),\s*([^,]+),\s*(\d+)", lines[i])
        if m and m.group(3) == target_tgid:
            block_start = i
            break
    if block_start is None:
        logger.debug(
            "tgid=%s not found in render_info_params dump", target_tgid
        )
        return None

    # ── 3. 按行提取数值 ──
    data: list[list[int]] = []
    for r in range(len(header)):
        idx = block_start + 1 + r
        line = lines[idx] if idx < len(lines) else ""
        vals = [int(x) for x in re.findall(r"-?\d+", line)]
        if len(vals) != len(header[r]):
            logger.warning(
                "render_info_params row %d: expected %d values, got %d",
                r, len(header[r]), len(vals),
            )
            continue  # 该行不取，字段缺失由调用方报错
        data.append(vals)

    # ── 4. 按 wanted 字段取位置 → 值 ──
    result: dict[str, int] = {}
    for field, candidates in wanted:
        dump_name = next((c for c in candidates if c in pos), None)
        if dump_name is None:
            logger.debug(
                "fbt field %s not in render_info_params header", field
            )
            continue
        r, c = pos[dump_name]
        if r < len(data) and c < len(data[r]):
            result[field] = data[r][c]
    return result if result else None


def _partition_fields() -> tuple[
    list[tuple[str, FieldInfo]], list[tuple[str, FieldInfo]]
]:
    """按字段的 fpsgo_io 元数据分流（自动跟随字段声明，零手工名单）。"""
    fbt: list[tuple[str, FieldInfo]] = []
    sysfs: list[tuple[str, FieldInfo]] = []
    for name, fi in FpsgoParams.model_fields.items():
        meta = _io(fi)
        kind = meta.get("kind")
        if kind == "fbt":
            fbt.append((name, fi))
        elif kind == "sysfs":
            sysfs.append((name, fi))
        else:
            raise RuntimeError(f"fpsgo field '{name}': unknown io kind {kind!r}")
    return fbt, sysfs


_FBT_FIELDS, _SYSFS_FIELDS = _partition_fields()
# 默认值是 None 的字段 = 可选：设备上没有它也不算读失败。
_OPTIONAL = {n for n, fi in FpsgoParams.model_fields.items() if fi.default is None}

