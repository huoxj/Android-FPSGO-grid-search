"""Declarative parameter space -> N random points.

`[space]` in config.toml, one line per axis:

    param = "lo..hi step s"      # integer grid, both ends inclusive
    param = [v1, v2, ...]        # explicit candidates (enum / flag)

Sampling is uniform over each axis independently, without replacement at the
point level: 50 draws from a 10-axis space are 50 distinct tuples.

Why a grid instead of a float interval: sysfs params are integer kHz, so a
"continuous" sample would only produce values the device cannot accept or
that land between real OPP points. The step IS part of the space definition.
"""
import logging
import random
import re

from config import get_config
from models.fpsgo_params import FpsgoParams

log = logging.getLogger(__name__)

_RANGE = re.compile(r"^\s*(-?\d+)\s*\.\.\s*(-?\d+)\s*(?:step\s+(-?\d+))?\s*$")


def _candidates(name: str, spec) -> list[int]:
    """One axis spec -> the list of values to sample from."""
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError(f"space[{name}]: empty candidate list")
        return [int(v) for v in spec]

    m = _RANGE.match(str(spec))
    if not m:
        raise ValueError(
            f"space[{name}] = {spec!r}: use 'lo..hi step s' or [v1, v2, ...]"
        )
    lo, hi, step = int(m.group(1)), int(m.group(2)), abs(int(m.group(3) or 1))
    if lo > hi:
        raise ValueError(f"space[{name}] = {spec!r}: lo > hi")
    vals = list(range(lo, hi + 1, step))
    if vals[-1] != hi:
        # Silent dropping is how a "we searched 2800" claim turns out to be
        # 2700; say it out loud instead.
        log.warning("space[%s]: %d unreachable from %d step %d (last = %d)",
                    name, hi, lo, step, vals[-1])
    return vals


def space_axes() -> dict[str, list[int]]:
    return {name: _candidates(name, spec)
            for name, spec in get_config().space.items()}


def get_space_samples() -> list[dict]:
    """Draw `space_trials` distinct points; fail loudly on bad specs."""
    cfg = get_config()
    axes = space_axes()
    if not axes:
        raise ValueError("[space] is empty - nothing to sample")

    total = 1
    for v in axes.values():
        total *= len(v)
    n = min(cfg.space_trials, total)
    if n < cfg.space_trials:
        log.warning("space holds only %d distinct points; drawing all of them "
                    "(asked for %d)", total, cfg.space_trials)

    names = list(axes)
    rng = random.Random(cfg.space_seed)
    seen: set[tuple] = set()
    samples: list[dict] = []
    # Rejection sampling: with 50 draws from a huge space it never retries;
    # the attempt cap only bites when the space is nearly exhausted.
    for _ in range(n * 200):
        if len(samples) >= n:
            break
        key = tuple(rng.choice(axes[k]) for k in names)
        if key in seen:
            continue
        seen.add(key)
        samples.append(dict(zip(names, key)))
    if len(samples) < n:
        raise RuntimeError(f"drew only {len(samples)}/{n} distinct points")

    # FpsgoParams has extra="forbid" and ge/le bounds: this catches a typo or
    # an out-of-range axis here instead of after a full charge + run.
    for p in samples:
        FpsgoParams(**p)

    log.info("space: %d axes, %s combinations, drew %d points (seed %s)",
             len(axes), total, len(samples), cfg.space_seed)
    for k, v in axes.items():
        log.info("  %-22s %3d values  %s .. %s", k, len(v), v[0], v[-1])
    return samples
