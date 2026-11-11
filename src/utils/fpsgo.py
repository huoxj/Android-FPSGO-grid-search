
import logging

from utils.adb import adb_shell
from models.fpsgo_params import FpsgoParams, _FBT_FIELDS

# per-pid 通道的 "未设置" 哨兵：写 -1 等于不覆盖，读回来是全局生效值。
_BY_PID_UNSET = -1
_FBT_NAMES = {n for n, _ in _FBT_FIELDS}

log = logging.getLogger(__name__)

_FPSGO_STATUS = "/sys/kernel/fpsgo/fstb/fpsgo_status"

def apply_params(params: dict, package_name: str, check=True):
    # Set default params and apply incoming params
    # Re-check if params properly applied

    # 1. Set params
    set_parm = FpsgoParams(**params)
    set_parm.apply(package_name)

    # 2. Checking
    if check:
        get_parm = FpsgoParams.read(package_name)
        # Compare expected (defaults+override) vs readback.
        # 只比对"我们确实写了"的字段：
        #   * None = 根本没写，写的是设备当前值，没资格比对
        #   * per-pid 的 -1 = BY_PID_DEFAULT_VAL，内核不当设置，读回是全局生效值
        exp = FpsgoParams(**params).model_dump()
        got = get_parm.model_dump()

        def checkable(f, v):
            if v is None:
                return False
            if f in _FBT_NAMES and v == _BY_PID_UNSET:
                return False
            return True

        bad = {f: (exp[f], got[f]) for f in exp
               if checkable(f, exp[f]) and exp[f] != got[f]}
        for f, (w, r) in bad.items():
            log.warning("apply mismatch %s: set=%s read=%s", f, w, r)
        if bad:
            raise RuntimeError(
                f"apply check failed ({len(bad)} fields): {', '.join(bad)}"
            )

def read_fpsgo_fps(package_name: str) -> int:
    raw = adb_shell(f"cat {_FPSGO_STATUS}")
    for line in raw.splitlines():
        if package_name not in line:
            continue
        parts = line.split()
        if len(parts) > 3 and parts[3].isdigit():
            return int(parts[3])
    raise ValueError(
        f"FPS for package '{package_name}' not found in fpsgo_status"
    )
