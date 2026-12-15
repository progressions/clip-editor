"""Compiled transition previews: range math, cache, and proxy helpers.

Preview renders reuse ``export.build_cmd`` / ``run_export`` with
``PREVIEW_PROFILE``. Files land only under ``~/.cache/clip-editor/previews/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from typing import Any

from clip_editor.aspects import dest_size, even, normalize_resolution
from clip_editor.eagle import inbox_dir
from clip_editor.probe import file_identity
from clip_editor.project import (
    TRANSITION_NONE,
    ClipInst,
    MediaItem,
    normalize_grain_strength,
    normalize_transition,
)

PREVIEW_CACHE_DIR = Path.home() / ".cache" / "clip-editor" / "previews"
PREVIEW_PAD_S = 2.0
PREVIEW_CACHE_KEEP = 40
PREVIEW_SHORT_AXIS = 540
SEGMENT_MIN_S = 0.04


@dataclass(frozen=True, slots=True)
class EncodeProfile:
    name: str
    preset: str
    crf: int
    proxy: bool = False
    audio_bitrate: str = "128k"


FINAL_PROFILE = EncodeProfile(name="final", preset="slow", crf=20, proxy=False)
PREVIEW_PROFILE = EncodeProfile(
    name="preview", preset="veryfast", crf=27, proxy=True
)


def proxy_dest_size(aspect: str, short_axis: int = PREVIEW_SHORT_AXIS) -> tuple[int, int]:
    """Even pixel size preserving aspect with ``short_axis`` on the short side."""
    # Medium aspect geometry only — preview proxies stay fixed-size regardless
    # of the project's Low/Medium/High export resolution.
    fw, fh = dest_size(aspect, "medium")
    short_axis = max(64, int(short_axis))
    if fw <= fh:
        dw = even(short_axis)
        dh = even(int(round(short_axis * fh / fw)))
    else:
        dh = even(short_axis)
        dw = even(int(round(short_axis * fw / fh)))
    return max(2, dw), max(2, dh)


def profile_dest_size(
    aspect: str,
    profile: EncodeProfile,
    resolution: str | None = None,
) -> tuple[int, int]:
    if profile.proxy:
        return proxy_dest_size(aspect)
    return dest_size(aspect, resolution)


def _clip_used_range(
    clip: ClipInst, src_dur: float
) -> tuple[float, float, float, float]:
    """Return ``(t0, t1, inn, out)`` on the timeline / in source."""
    inn = max(0.0, float(clip.in_s))
    out = float(clip.out_s) if clip.out_s > inn else (src_dur if src_dur > inn else inn)
    if src_dur > 0:
        out = min(out, src_dur)
    if out <= inn:
        return float(clip.start), float(clip.start), inn, inn
    speed = clip.playback_speed()
    t0 = float(clip.start) + inn
    t1 = t0 + (out - inn) / speed
    return t0, t1, inn, out


def timeline_end(
    video_clips: list[ClipInst],
    src_durs: dict[str, float] | float,
    audio_clips: list[ClipInst] | None = None,
) -> float:
    end = 0.0
    for c in video_clips:
        dur = _dur_lookup(c, src_durs)
        t0, t1, _, _ = _clip_used_range(c, dur)
        end = max(end, t1)
    for c in audio_clips or []:
        dur = _dur_lookup(c, src_durs)
        t0, t1, _, _ = _clip_used_range(c, dur)
        end = max(end, t1)
    return max(end, 0.05)


def _dur_lookup(clip: ClipInst, src_durs: dict[str, float] | float) -> float:
    if isinstance(src_durs, dict):
        if clip.media_id and clip.media_id in src_durs:
            return float(src_durs[clip.media_id] or 0.0)
        if len(src_durs) == 1:
            return float(next(iter(src_durs.values())) or 0.0)
        return 0.0
    return float(src_durs or 0.0)


def cut_time_after_clip(
    video_clips: list[ClipInst],
    index: int,
    src_durs: dict[str, float] | float,
) -> float | None:
    """Timeline time of the selected clip's outgoing edge, or None."""
    if not 0 <= index < len(video_clips):
        return None
    dur = _dur_lookup(video_clips[index], src_durs)
    _t0, t1, inn, out = _clip_used_range(video_clips[index], dur)
    if out <= inn + 0.04:
        return None
    return t1


def has_touching_follower(
    video_clips: list[ClipInst],
    index: int,
    src_durs: dict[str, float] | float,
    *,
    eps: float = 0.04,
) -> bool:
    cut = cut_time_after_clip(video_clips, index, src_durs)
    if cut is None:
        return False
    for j, other in enumerate(video_clips):
        if j == index or other.track != video_clips[index].track:
            continue
        dur = _dur_lookup(other, src_durs)
        t0, _t1, inn, out = _clip_used_range(other, dur)
        if out <= inn + 0.04:
            continue
        if abs(t0 - cut) <= eps:
            return True
    return False


def selected_cut_window(
    video_clips: list[ClipInst],
    index: int,
    src_durs: dict[str, float] | float,
    *,
    pad_s: float = PREVIEW_PAD_S,
    audio_clips: list[ClipInst] | None = None,
) -> tuple[float, float, float]:
    """Return ``(window_start, window_end, cut_time)`` clamped to the timeline."""
    cut = cut_time_after_clip(video_clips, index, src_durs)
    if cut is None:
        raise ValueError("selected clip has no usable range")
    if not has_touching_follower(video_clips, index, src_durs):
        raise ValueError("no touching video segment follows the selected clip")
    end = timeline_end(video_clips, src_durs, audio_clips)
    pad = max(0.1, float(pad_s))
    t0 = max(0.0, cut - pad)
    t1 = min(end, cut + pad)
    if t1 <= t0 + 0.1:
        t0 = max(0.0, cut - 0.5)
        t1 = min(end, max(t0 + 0.1, cut + 0.5))
    return t0, t1, cut


def rebase_clips_for_window(
    clips: list[ClipInst],
    window_start: float,
    window_end: float,
    src_durs: dict[str, float] | float,
) -> list[ClipInst]:
    """Keep only the overlap with ``[window_start, window_end)``, shifted to 0.

    Outgoing transitions survive only when the clip's original used end stays
    inside the window (so the real cut is still present).
    """
    t0 = float(window_start)
    t1 = float(window_end)
    out: list[ClipInst] = []
    for c in clips:
        dur = _dur_lookup(c, src_durs)
        used0, used1, _inn, _out = _clip_used_range(c, dur)
        if used1 <= used0 + 0.04:
            continue
        o0 = max(used0, t0)
        o1 = min(used1, t1)
        if o1 <= o0 + 0.04:
            continue
        new_in = _inn + (o0 - used0) * c.playback_speed()
        new_out = _inn + (o1 - used0) * c.playback_speed()
        new_start = o0 - t0 - new_in
        ttype, tdur = normalize_transition(c.transition, c.transition_s)
        fade_in_s = float(getattr(c, "fade_in_s", 0.0) or 0.0)
        fade_out_s = float(getattr(c, "fade_out_s", 0.0) or 0.0)
        # Drop the outgoing transition if we truncated the clip's end.
        if abs(o1 - used1) > 0.02:
            ttype, tdur = TRANSITION_NONE, 0.0
            fade_out_s = 0.0
        # Drop fade-in if we truncated the clip's start.
        if abs(o0 - used0) > 0.02:
            fade_in_s = 0.0
        out.append(
            ClipInst(
                start=new_start,
                in_s=new_in,
                out_s=new_out,
                media_id=c.media_id,
                transform_x=c.transform_x,
                transform_y=c.transform_y,
                scale=c.scale,
                track=c.track,
                volume=c.volume,
                transition=ttype,
                transition_s=tdur,
                speed=c.playback_speed(),
                reverse=c.reverse,
                grain_strength=normalize_grain_strength(c.grain_strength),
                fade_in_s=fade_in_s,
                fade_out_s=fade_out_s,
            )
        )
    return out


def _media_digest(media: list[MediaItem]) -> str:
    rows = [(m.id, m.kind, str(m.path.absolute()), file_identity(m.path)) for m in media]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def render_fingerprint(
    *,
    aspect: str,
    pan_x: float,
    pan_y: float,
    audio_follows_in: bool,
    use_video_soundtrack: bool,
    audio_offset: float,
    video_clips: list[ClipInst],
    audio_clips: list[ClipInst],
    media: list[MediaItem],
    kind: str,
    window: tuple[float, float] | None = None,
    resolution: str = "medium",
    _media_hash: str | None = None,
) -> str:
    """Stable hash of every field that changes the rendered pixels/audio."""
    payload: dict[str, Any] = {
        "compositor_version": 3,
        "resolution": normalize_resolution(resolution),
        "aspect": aspect,
        "pan_x": round(float(pan_x), 6),
        "pan_y": round(float(pan_y), 6),
        "audio_follows_in": bool(audio_follows_in),
        "use_video_soundtrack": bool(use_video_soundtrack),
        "audio_offset": round(float(audio_offset), 6),
        "kind": kind,
        "window": None
        if window is None
        else [round(float(window[0]), 6), round(float(window[1]), 6)],
        "media": _media_hash or _media_digest(media),
        "video_clips": [
            {
                "start": round(float(c.start), 6),
                "in_s": round(float(c.in_s), 6),
                "out_s": round(float(c.out_s), 6),
                "media_id": c.media_id,
                "transform_x": round(float(c.transform_x), 6),
                "transform_y": round(float(c.transform_y), 6),
                "scale": round(float(c.scale), 6),
                "track": int(c.track),
                "volume": round(float(c.volume), 6),
                "transition": c.transition,
                "transition_s": round(float(c.transition_s), 6),
                "speed": round(float(c.playback_speed()), 6),
                "reverse": c.reverse,
                "grain_strength": round(normalize_grain_strength(c.grain_strength), 6),
                "fade_in_s": round(float(getattr(c, "fade_in_s", 0.0) or 0.0), 6),
                "fade_out_s": round(float(getattr(c, "fade_out_s", 0.0) or 0.0), 6),
            }
            for c in video_clips
        ],
        "audio_clips": [
            {
                "start": round(float(c.start), 6),
                "in_s": round(float(c.in_s), 6),
                "out_s": round(float(c.out_s), 6),
                "media_id": c.media_id,
                "track": int(c.track),
                "volume": round(float(c.volume), 6),
                "speed": round(float(c.playback_speed()), 6),
                "reverse": c.reverse,
                "fade_in_s": round(float(getattr(c, "fade_in_s", 0.0) or 0.0), 6),
                "fade_out_s": round(float(getattr(c, "fade_out_s", 0.0) or 0.0), 6),
            }
            for c in audio_clips
        ],
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class TimelineSegment:
    """One non-overlapping timeline span for the render-cache bar (#532)."""

    t0: float
    t1: float
    render_t0: float
    render_t1: float
    fingerprint: str

    @property
    def path(self) -> Path:
        return preview_out_path(self.fingerprint, "seg")

    @property
    def marker_path(self) -> Path:
        return self.path.with_suffix(".ok")

    def is_green(self) -> bool:
        try:
            return self.marker_path.is_file()
        except OSError:
            return False


def mark_segments_green(segments: list[TimelineSegment]) -> None:
    """Record that these ranges were covered by a successful preview bake."""
    preview_cache_dir()
    for seg in segments:
        try:
            seg.marker_path.write_text("", encoding="utf-8")
        except OSError:
            continue


def _unique_times(values: list[float], *, eps: float = 0.001) -> list[float]:
    if not values:
        return []
    ordered = sorted(float(v) for v in values)
    out = [ordered[0]]
    for t in ordered[1:]:
        if t - out[-1] > eps:
            out.append(t)
    return out


def clips_touching_window(
    clips: list[ClipInst],
    t0: float,
    t1: float,
    src_durs: dict[str, float] | float,
    *,
    eps: float = 0.001,
) -> list[ClipInst]:
    """Clips whose used range overlaps ``[t0, t1)``."""
    a, b = float(t0), float(t1)
    hit: list[ClipInst] = []
    for c in clips:
        u0, u1, inn, out = _clip_used_range(c, _dur_lookup(c, src_durs))
        if out <= inn + SEGMENT_MIN_S:
            continue
        if u1 > a + eps and u0 < b - eps:
            hit.append(c)
    return hit


class _ClipRanges:
    """Index source-clamped ranges once per refresh, in timeline order."""

    def __init__(self, clips: list[ClipInst], src_durs: dict[str, float] | float):
        self.rows = []
        self.end = 0.05
        for i, clip in enumerate(clips):
            start, end, inn, out = _clip_used_range(clip, _dur_lookup(clip, src_durs))
            self.end = max(self.end, end)
            if out > inn + SEGMENT_MIN_S:
                self.rows.append((start, end, i, clip))
        self.rows.sort()
        self.starts = [row[0] for row in self.rows]
        self.max_ends = list(accumulate((row[1] for row in self.rows), max))

    def touching(self, a: float, b: float) -> list[ClipInst]:
        # Discard whole prefixes/suffixes even for nested or out-of-order clips.
        lo = bisect_right(self.max_ends, a + 0.001)
        hi = bisect_left(self.starts, b - 0.001)
        hits = [(i, c) for _, end, i, c in self.rows[lo:hi] if end > a + 0.001]
        hits.sort()  # Preserve the original compositing priority.
        return [c for _, c in hits]

    def transition_cuts(self, eps: float = 0.04) -> list[float]:
        cuts = []
        for _, end, index, clip in self.rows:
            if normalize_transition(clip.transition, clip.transition_s)[0] == TRANSITION_NONE:
                continue
            lo = bisect_left(self.starts, end - eps)
            hi = bisect_right(self.starts, end + eps)
            if any(self.rows[j][2] != index and self.rows[j][3].track == clip.track
                   and abs(self.starts[j] - end) <= eps
                   for j in range(lo, hi)):
                cuts.append(end)
        return sorted(cuts)


def build_timeline_segments(
    *,
    video_clips: list[ClipInst],
    audio_clips: list[ClipInst],
    src_durs: dict[str, float] | float,
    aspect: str,
    pan_x: float,
    pan_y: float,
    audio_follows_in: bool,
    use_video_soundtrack: bool,
    audio_offset: float,
    media: list[MediaItem],
    resolution: str = "medium",
) -> list[TimelineSegment]:
    """Cover used video ranges with fingerprintable segments.

    Gaps with no video stay off the bar (gray). Render windows grow by
    ``PREVIEW_PAD_S`` only at cuts that have an outgoing transition.
    """
    video = _ClipRanges(video_clips, src_durs)
    used = [(a, b) for a, b, _, _ in video.rows if b > a + SEGMENT_MIN_S]
    if not used:
        return []
    audio = _ClipRanges(audio_clips, src_durs)
    bounds = _unique_times([t for pair in used for t in pair])
    end = max(video.end, audio.end)
    cuts = video.transition_cuts()
    media_hash = _media_digest(media)

    def pad(edge: float) -> float:
        i = bisect_left(cuts, edge)
        if ((i and abs(cuts[i - 1] - edge) <= 0.04)
                or (i < len(cuts) and abs(cuts[i] - edge) <= 0.04)):
            return PREVIEW_PAD_S
        return 0.0

    segs: list[TimelineSegment] = []
    cursor = 0
    covered_until = float("-inf")
    for a, b in zip(bounds, bounds[1:]):
        if b - a < SEGMENT_MIN_S:
            continue
        while cursor < len(used) and used[cursor][0] < b - 0.001:
            covered_until = max(covered_until, used[cursor][1])
            cursor += 1
        if covered_until <= a + 0.001:
            continue
        pad0, pad1 = pad(a), pad(b)
        render_t0 = max(0.0, a - pad0)
        render_t1 = min(end, b + pad1)
        if render_t1 <= render_t0 + SEGMENT_MIN_S:
            render_t1 = min(end, render_t0 + SEGMENT_MIN_S + 0.1)
        v_touch = video.touching(render_t0, render_t1)
        a_touch = audio.touching(render_t0, render_t1)
        fp = render_fingerprint(
            aspect=aspect,
            pan_x=pan_x,
            pan_y=pan_y,
            audio_follows_in=audio_follows_in,
            use_video_soundtrack=use_video_soundtrack,
            audio_offset=audio_offset,
            video_clips=v_touch,
            audio_clips=a_touch,
            media=media,
            kind="seg",
            _media_hash=media_hash,
            resolution=resolution,
            window=(render_t0, render_t1),
        )
        segs.append(
            TimelineSegment(
                t0=a,
                t1=b,
                render_t0=render_t0,
                render_t1=render_t1,
                fingerprint=fp,
            )
        )
    return segs


def segment_at(
    timeline_t: float, segments: list[TimelineSegment]
) -> TimelineSegment | None:
    t = float(timeline_t)
    i = bisect_right(segments, t, key=lambda seg: seg.t0 - 0.001) - 1
    if i >= 0:
        seg = segments[i]
        if t < seg.t1 - 0.001 or (i == len(segments) - 1 and abs(t - seg.t1) <= 0.02):
            return seg
    return None


def playback_source(
    timeline_t: float, segments: list[TimelineSegment]
) -> str:
    """``cache`` if the playhead sits in a green segment, else ``edit``."""
    seg = segment_at(timeline_t, segments)
    if seg is not None and seg.is_green():
        return "cache"
    return "edit"


def dirty_segments(segments: list[TimelineSegment]) -> list[TimelineSegment]:
    return [s for s in segments if not s.is_green()]


def preview_cache_dir() -> Path:
    PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return PREVIEW_CACHE_DIR


def preview_out_path(fingerprint: str, kind: str) -> Path:
    safe_kind = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in kind)[:32]
    return preview_cache_dir() / f"{fingerprint[:20]}_{safe_kind}.mp4"


def assert_preview_path_safe(path: Path) -> None:
    """Refuse to write a preview into Eagle intake."""
    resolved = path.expanduser().resolve()
    cache = preview_cache_dir().resolve()
    try:
        resolved.relative_to(cache)
    except ValueError as exc:
        raise ValueError(f"preview path escapes cache dir: {resolved}") from exc
    try:
        intake = inbox_dir().resolve()
    except OSError:
        return
    try:
        resolved.relative_to(intake)
    except ValueError:
        return
    raise ValueError(f"preview path is under intake: {resolved}")


def cleanup_preview_cache(
    *, keep: int = PREVIEW_CACHE_KEEP, max_age_s: float = 7 * 24 * 3600,
    protect: Path | None = None,
) -> list[Path]:
    """Delete old previews; keep the newest ``keep`` mp4s. Returns removed paths."""
    folder = PREVIEW_CACHE_DIR
    files = []
    for path in folder.glob("*.mp4"):
        try:
            files.append((path.stat().st_mtime, path))
        except OSError:
            continue  # Another window may already have evicted this preview.
    files.sort(reverse=True)
    removed: list[Path] = []
    now = time.time()
    for i, (mtime, path) in enumerate(files):
        if path == protect:
            continue
        stale_age = (now - mtime) > max_age_s
        over_keep = i >= keep
        if not (stale_age or over_keep):
            continue
        try:
            path.unlink(missing_ok=True)
            removed.append(path)
        except OSError:
            continue
    # Stray temps
    for tmp in folder.glob("*.mp4.tmp"):
        try:
            if now - tmp.stat().st_mtime > 3600:
                tmp.unlink(missing_ok=True)
                removed.append(tmp)
        except OSError:
            continue
    return removed


def extract_xfade_signature(filter_complex: str) -> list[tuple[str, str]]:
    """``(transition_name, duration)`` pairs from an ffmpeg filter graph."""
    import re

    return re.findall(
        r"xfade=transition=([A-Za-z0-9_]+):duration=([0-9.]+)",
        filter_complex or "",
    )


def extract_acrossfade_signature(filter_complex: str) -> list[str]:
    import re

    return re.findall(r"acrossfade=d=([0-9.]+)", filter_complex or "")


# Actions that mutate the project or timeline while compiled preview is active.
COMPILED_BLOCKED_ACTIONS = frozenset(
    {
        "grain",
        "trim",
        "move",
        "split",
        "delete",
        "duplicate",
        "track",
        "transform",
        "speed",
        "reverse",
        "transition",
        "audio_route",
        "audio_volume",
        "media_place",
        "undo",
        "redo",
        "pan",
        "aspect",
        "fit",
        "follow_in",
        "clear_audio",
        "set_in_out",
        "drop_media",
        "select_rebind",
    }
)

# Transport / non-mutating actions that stay available in compiled preview.
COMPILED_ALLOWED_ACTIONS = frozenset(
    {
        "seek",
        "play_pause",
        "back_to_edit",
        "save",
        "export",
        "cancel_preview",
        "open_project",
        "new_project",
    }
)


def compiled_allows_action(action: str, *, compiled_mode: bool) -> bool:
    """Return whether ``action`` may run given compiled-preview mode."""
    if not compiled_mode:
        return True
    if action in COMPILED_ALLOWED_ACTIONS:
        return True
    return action not in COMPILED_BLOCKED_ACTIONS


def compiled_playhead_seconds(
    *,
    playing: bool,
    duration: float,
    media_timestamp_us: int | None,
    play_t0: float,
    play_mono: float,
    now_mono: float,
    paused_playhead: float,
) -> float:
    """Timeline time for compiled preview; prefer MediaFile clock when playing."""
    duration = max(0.05, float(duration))
    if playing and media_timestamp_us is not None and media_timestamp_us >= 0:
        return min(max(0.0, media_timestamp_us / 1_000_000.0), duration)
    if playing:
        return min(max(0.0, float(play_t0) + (now_mono - play_mono)), duration)
    return min(max(0.0, float(paused_playhead)), duration)
