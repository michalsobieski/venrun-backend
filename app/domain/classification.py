"""Per-segment locomotion classification.

Locked decision: walking + running claim in one economy; biking is excluded.
The discriminator is cadence, not speed (a slow cyclist overlaps a fast
runner): walk ~100-120 spm, run ~150-185 spm, cycling ~= no step signal with
a smooth speed profile.

Classification is per-SEGMENT, not per-activity, so a rider can't walk ten
minutes then ride the loop closed. Riding windows split the track: loops are
only extracted within contiguous non-riding stretches (the working path
resets across a riding gap).

Gray zones (e-scooter at jogging pace, missing cadence at speed) follow the
friendly-beta posture: accept, shadow-flag, review patterns.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import GameConfig
from .models import Mode, TrackPoint, _haversine_m


@dataclass
class ClassifiedWindow:
    start_idx: int
    end_idx: int  # exclusive
    mode: Mode
    avg_speed_mps: float
    avg_cadence: float | None


def classify_windows(
    points: list[TrackPoint], cfg: GameConfig
) -> list[ClassifiedWindow]:
    """Split the track into ~classify_window_s windows and classify each."""
    windows: list[ClassifiedWindow] = []
    if len(points) < 2:
        return windows

    start = 0
    while start < len(points) - 1:
        end = start + 1
        while (
            end < len(points)
            and (points[end].t - points[start].t).total_seconds()
            < cfg.classify_window_s
        ):
            end += 1
        seg = points[start : min(end + 1, len(points))]
        dist = sum(_haversine_m(a, b) for a, b in zip(seg, seg[1:]))
        dur = max(1e-6, (seg[-1].t - seg[0].t).total_seconds())
        speed = dist / dur
        cadences = [p.cadence_spm for p in seg if p.cadence_spm is not None]
        cadence = sum(cadences) / len(cadences) if cadences else None

        mode = _classify(speed, cadence, cfg)
        windows.append(
            ClassifiedWindow(
                start_idx=start,
                end_idx=min(end, len(points)),
                mode=mode,
                avg_speed_mps=speed,
                avg_cadence=cadence,
            )
        )
        start = end
    return windows


def _classify(speed: float, cadence: float | None, cfg: GameConfig) -> Mode:
    if cadence is not None:
        if cadence >= cfg.run_cadence_min:
            return Mode.RUN
        if cadence >= cfg.walk_cadence_min:
            return Mode.WALK
        # step signal absent/minimal while moving fast -> wheels
        if speed >= cfg.riding_speed_min_mps:
            return Mode.RIDING
        return Mode.WALK if speed < 2.5 else Mode.UNKNOWN
    # No cadence data (some HealthKit sources): speed-only fallback.
    if speed >= cfg.riding_speed_min_mps:
        return Mode.RIDING  # sustained > ~6.5 m/s without cadence: not human-plausible-enough
    return Mode.UNKNOWN  # accept, but weaker signal


def split_claimable_stretches(
    points: list[TrackPoint], windows: list[ClassifiedWindow]
) -> tuple[list[list[TrackPoint]], list[str]]:
    """Return contiguous non-riding stretches of the track, plus shadow-flags.

    RIDING windows are hard gaps (their points contribute nothing to any
    polygon). UNKNOWN windows are claimable but flagged for the review queue.
    """
    stretches: list[list[TrackPoint]] = []
    flags: list[str] = []
    current: list[TrackPoint] = []

    for w in windows:
        seg = points[w.start_idx : w.end_idx + 1]
        if w.mode == Mode.RIDING:
            if current:
                stretches.append(current)
                current = []
            flags.append(
                f"riding_segment:{w.start_idx}-{w.end_idx}:speed={w.avg_speed_mps:.1f}"
            )
            continue
        if w.mode == Mode.UNKNOWN:
            flags.append(
                f"ambiguous_mode:{w.start_idx}-{w.end_idx}:speed={w.avg_speed_mps:.1f}"
            )
        # stitch, avoiding duplicated boundary point
        if current and seg and current[-1] is seg[0]:
            current.extend(seg[1:])
        else:
            current.extend(seg)

    if current:
        stretches.append(current)
    return [s for s in stretches if len(s) >= 2], flags
