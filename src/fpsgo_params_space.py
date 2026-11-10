"""Declarative parameter space -> N random points.

`[space]` in config.toml, one line per axis:

    param = "lo..hi step s"      # integer grid, both ends inclusive
    param = [v1, v2, ...]        # explicit candidates (enum / flag)
    param = {0 = 0.25, 1 = 0.5}  # weighted candidates (TOML inline table)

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


def _candidates(name: str, spec) -> tuple[list[int], list[float] | None]:
    """One axis spec -> (values, weights or None for uniform)."""
    if isinstance(spec, dict):
        # Weighted form: most values of a knob are known-bad, so draw the
        # plausible ones more often instead of narrowing the declaration.
        if not spec:
            raise ValueError(f"space[{name}]: empty weighted list")
        vals = [int(k) for k in spec]
        w = [float(v) for v in spec.values()]
        if any(x < 0 for x in w) or sum(w) <= 0:
            raise ValueError(f"space[{name}]: weights must be >=0, sum>0")
        return vals, w
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError(f"space[{name}]: empty candidate list")
        return [int(v) for v in spec], None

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
    return vals, None


def _axes_with_weights() -> dict[str, tuple[list[int], list[float] | None]]:
    return {name: _candidates(name, spec)
            for name, spec in get_config().space.items()}


def space_axes() -> dict[str, list[int]]:
    """Public view: {axis: [values]}. Weights are internal to the sampler."""
    return {name: vals for name, (vals, _) in _axes_with_weights().items()}


def _orders(axes) -> list[tuple[str, str]]:
    """Validated (higher, lower) pairs."""
    out = []
    for item in get_config().order:
        hi, lo = item.get("higher"), item.get("lower")
        if not hi or not lo:
            raise ValueError(f"order entry needs higher/lower: {item!r}")
        for k in (hi, lo):
            if k not in axes:
                raise ValueError(f"order refers to {k!r}, which is not a space axis")
        out.append((hi, lo))
    return out


def get_space_samples() -> list[dict]:
    """Draw `space_trials` distinct points; fail loudly on bad specs."""
    cfg = get_config()
    axes = _axes_with_weights()
    if not axes:
        raise ValueError("[space] is empty - nothing to sample")

    total = 1
    for v, _ in axes.values():
        total *= len(v)
    n = min(cfg.space_trials, total)
    if n < cfg.space_trials:
        log.warning("space holds only %d raw combinations; asked for %d",
                    total, cfg.space_trials)

    names = list(axes)
    cons = _orders(axes)
    rng = random.Random(cfg.space_seed)
    seen: set[tuple] = set()
    samples: list[dict] = []
    rejected = 0
    # Rejection sampling over the feasible region: constraints are applied to
    # whole tuples, so the draws stay uniform over what remains feasible
    # instead of biasing each axis separately.
    for _ in range(n * 200):
        if len(samples) >= n:
            break
        key = tuple(rng.choices(v, weights=w)[0] if w else rng.choice(v)
                    for v, w in (axes[k] for k in names))
        cand = dict(zip(names, key))
        if any(cand[hi] < cand[lo] for hi, lo in cons):
            rejected += 1
            continue
        if key in seen:
            continue
        seen.add(key)
        samples.append(cand)
    if rejected:
        log.info("space: rejected %d draws violating %d order constraint(s)",
                 rejected, len(cons))
    if not samples:
        raise RuntimeError(
            "no feasible point: the order constraints exclude every combination")
    if len(samples) < n:
        # Constraints shrink the feasible region; asking for more distinct
        # points than it holds is a space-definition problem, not a crash.
        log.warning("feasible region holds only %d distinct points; using all "
                    "of them (asked for %d)", len(samples), n)

    # FpsgoParams has extra="forbid" and ge/le bounds: this catches a typo or
    # an out-of-range axis here instead of after a full charge + run.
    for p in samples:
        FpsgoParams(**p)

    log.info("space: %d axes, %s combinations, drew %d points (seed %s)",
             len(axes), total, len(samples), cfg.space_seed)
    for k, (v, w) in axes.items():
        log.info("  %-22s %3d values  %s .. %s%s", k, len(v), v[0], v[-1],
                 "  (weighted)" if w else "")
    # Realized coverage: a weighted axis or a constraint can skew the counts,
    # and a batch where one level never appears cannot say anything about it.
    from collections import Counter
    for k in names:
        c = Counter(p[k] for p in samples)
        shown = ", ".join(f"{v}×{c[v]}" for v in sorted(c))
        log.info("  coverage %-14s %s", k, shown)
    return samples
