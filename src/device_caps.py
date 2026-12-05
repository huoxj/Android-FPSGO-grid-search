"""Device CPU cluster topology and OPP tables, read from sysfs.

Why this exists: FPSGO's `_m` family (limit_cfreq_m, limit_rfreq_m,
limit_cfreq2cap_m) does not mean "middle cluster". The kernel resolves it to
`sec_cap_cluster = max_cap_cluster - 1` (fbt_cpu.c), which on a 2-cluster SoC
is the *little* cluster. Writing 2.1-2.6G there does not fail: the kernel
nearest-OPPs it down (measured on MT6878: write 2600000, read back 2000000),
so a grid built for a 3-cluster device silently collapses that axis onto a
single value.

The value sets are therefore trimmed to the OPPs the target cluster really
has. Trimming is logged, never silent: an axis left with one legal value
still burns grid budget while carrying no information.
"""
import logging

from utils.adb import adb_shell

log = logging.getLogger(__name__)

_FREQ_NODE = "/sys/devices/system/cpu/cpufreq/policy{}/scaling_available_frequencies"

_cache: dict[int, list[int]] | None = None


def cluster_opps() -> dict[int, list[int]]:
    """{policy index: [frequencies, kHz, descending]}. Cached per process."""
    global _cache
    if _cache is not None:
        return _cache
    raw = adb_shell("ls -d /sys/devices/system/cpu/cpufreq/policy*")
    out: dict[int, list[int]] = {}
    for path in raw.split():
        tail = path.rsplit("policy", 1)[-1]
        if not tail.isdigit():
            continue
        freqs = adb_shell(f"cat {_FREQ_NODE.format(int(tail))}").strip()
        if not freqs or not freqs.replace(" ", "").isdigit():
            continue
        out[int(tail)] = sorted((int(v) for v in freqs.split()), reverse=True)
    if out:
        log.info("cpu clusters: %s",
                 {p: (v[0], v[-1]) for p, v in out.items()})
    _cache = out
    return out


def primary_opps() -> list[int] | None:
    """OPPs of the top cluster — where limit_cfreq / limit_rfreq land."""
    cl = cluster_opps()
    return cl[max(cl)] if cl else None


def secondary_opps() -> list[int] | None:
    """OPPs of the cluster the `_m` family lands on (max_cap_cluster - 1).

    None when the device reports fewer than two clusters, i.e. `_m` has no
    distinct target and must not be trimmed.
    """
    cl = cluster_opps()
    return cl[sorted(cl)[-2]] if len(cl) >= 2 else None


def secondary_max() -> int | None:
    opps = secondary_opps()
    return opps[0] if opps else None


def secondary_min() -> int | None:
    opps = secondary_opps()
    return opps[-1] if opps else None
