"""Build and run the single ffmpeg export command."""

from __future__ import annotations

import os
import selectors
import subprocess
import threading
import time
import uuid
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from clip_editor.aspects import cover_crop, cover_source_placement, dest_size, normalize_resolution
from clip_editor.eagle import inbox_dir
from clip_editor.preview import (
    FINAL_PROFILE,
    EncodeProfile,
    profile_dest_size,
    rebase_clips_for_window,
)
from clip_editor.probe import ProbeError, gate_h264, probe, which_ffmpeg
from clip_editor.project import (
    TRANSITION_DISSOLVE,
    TRANSITION_NONE,
    TRANSITION_WHITE_FLASH,
    ClipInst,
    MediaItem,
    apply_legacy_crossfade,
    atempo_chain,
    clamp_clip_fades,
    next_media_id,
    normalize_grain_strength,
    normalize_speed,
    normalize_transition,
)

ProgressCb = Callable[[float, str], None]


class ExportError(RuntimeError):
    pass


def _dur_for(c: ClipInst, src_dur: float | dict[str, float]) -> float:
    if isinstance(src_dur, dict):
        if c.media_id and c.media_id in src_dur:
            return float(src_dur[c.media_id] or 0.0)
        if "" in src_dur:
            return float(src_dur[""] or 0.0)
        if len(src_dur) == 1:
            return float(next(iter(src_dur.values())) or 0.0)
        return 0.0
    return float(src_dur or 0.0)


def _flatten_clips(
    clips: list[ClipInst], src_dur: float | dict[str, float]
) -> list[tuple]:
    """Return timeline/source bounds, media id, transform, transition, speed, fades.

    Row: ``(t0, t1, sinn, sout, mid, tx, ty, scale, transition, transition_s,
    speed, fade_in_s, fade_out_s, volume, reverse, grain_strength)``.
    ``t1 - t0`` is timeline length ``(sout - sinn) / speed``. Later clips
    overwrite earlier ones on overlap, matching playback.
    """
    segs: list[tuple] = []
    latest_end = 0.0
    for c in clips:
        dur = _dur_for(c, src_dur)
        inn = max(0.0, float(c.in_s))
        out = float(c.out_s) if c.out_s > inn else (dur if dur > inn else inn)
        if dur > 0:
            out = min(out, dur)
        if out <= inn + 0.04:
            continue
        speed = normalize_speed(c.speed)
        source_len = out - inn
        timeline_len = source_len / speed
        t0 = float(c.start) + inn
        t1 = t0 + timeline_len
        if t1 <= 0.02:
            continue
        if t0 < 0:
            # Shift source in-point so timeline starts at 0.
            skip_tl = -t0
            skip_src = skip_tl * speed
            inn += skip_src
            t0 = 0.0
            source_len = out - inn
            if source_len <= 0.04:
                continue
            timeline_len = source_len / speed
            t1 = t0 + timeline_len
        if out <= inn + 0.04:
            continue
        mid = c.media_id or ""
        ttype, tdur = TRANSITION_NONE, 0.0
        if c.transition != TRANSITION_NONE:
            ttype, tdur = normalize_transition(c.transition, c.transition_s)
        fade_in_s = fade_out_s = 0.0
        if c.fade_in_s or c.fade_out_s:
            fade_in_s, fade_out_s = clamp_clip_fades(c.fade_in_s, c.fade_out_s, timeline_len)
        # A chronological append cannot overwrite any earlier row. Track the
        # furthest end, since the last inserted clip may be an earlier overlay.
        append_only = t0 + 0.001 >= latest_end
        latest_end = max(latest_end, t1)
        nxt = segs if append_only else []
        for row in (() if append_only else segs):
            st0, st1, sinn, sout, smid, sx, sy, scale = row[:8]
            if st1 <= t0 + 0.001 or st0 >= t1 - 0.001:
                nxt.append(row)
                continue
            st_type = row[8] if len(row) > 8 else TRANSITION_NONE
            st_dur = row[9] if len(row) > 9 else 0.0
            st_speed = float(row[10]) if len(row) > 10 else 1.0
            st_fi = float(row[11]) if len(row) > 11 else 0.0
            st_fo = float(row[12]) if len(row) > 12 else 0.0
            st_volume = float(row[13]) if len(row) > 13 else 1.0
            st_reverse = bool(row[14]) if len(row) > 14 else False
            st_grain = normalize_grain_strength(row[15]) if len(row) > 15 else 0.0
            # Overlap remap in timeline space → source via this remnant's speed.
            if st0 < t0 - 0.001:
                keep_tl = t0 - st0
                keep_src = keep_tl * st_speed
                # Truncated end: drop fade-out on the left remnant.
                nxt.append(
                    (
                        st0,
                        t0,
                        sinn,
                        sinn + keep_src,
                        smid,
                        sx,
                        sy,
                        scale,
                        st_type,
                        st_dur,
                        st_speed,
                        st_fi,
                        0.0,
                        st_volume,
                        st_reverse,
                        st_grain,
                    )
                )
            if st1 > t1 + 0.001:
                skip_tl = t1 - st0
                skip_src = skip_tl * st_speed
                # Truncated start: drop fade-in on the right remnant.
                nxt.append(
                    (
                        t1,
                        st1,
                        sinn + skip_src,
                        sout,
                        smid,
                        sx,
                        sy,
                        scale,
                        st_type,
                        st_dur,
                        st_speed,
                        0.0,
                        st_fo,
                        st_volume,
                        st_reverse,
                        st_grain,
                    )
                )
        nxt.append(
            (
                t0,
                t1,
                inn,
                out,
                mid,
                float(c.transform_x),
                float(c.transform_y),
                max(0.05, float(c.scale)),
                ttype,
                tdur,
                speed,
                fade_in_s,
                fade_out_s,
                float(c.volume),
                c.reverse,
                normalize_grain_strength(c.grain_strength),
            )
        )
        segs = nxt
    segs = [s for s in segs if s[1] > s[0] + 0.04]
    segs.sort(key=lambda row: row[0])
    return segs


def _input_media_id(media: list[MediaItem], path: Path, kind: str) -> str:
    """Bind legacy inputs by path without colliding with existing bin ids."""
    resolved = path.resolve()
    for item in media:
        if item.kind == kind and item.path.resolve() == resolved:
            return item.id
    mid = next_media_id(media)
    media.append(MediaItem(mid, path, kind))
    return mid


def build_cmd(
    video: Path,
    out: Path,
    *,
    audio: Path | None,
    aspect: str,
    pan_x: float,
    pan_y: float,
    in_s: float,
    out_s: float | None,
    audio_follows_in: bool,
    audio_offset: float,
    video_start: float = 0.0,
    audio_start: float = 0.0,
    audio_in: float = 0.0,
    audio_out: float | None = None,
    video_clips: list[ClipInst] | None = None,
    audio_clips: list[ClipInst] | None = None,
    media: list[MediaItem] | None = None,
    use_video_soundtrack: bool = True,
    crossfade_s: float = 0.0,
    resolution: str | None = None,
    src: dict[str, Any] | None = None,
    profile: EncodeProfile = FINAL_PROFILE,
) -> tuple[list[str], dict[str, Any]]:
    """Return (ffmpeg argv, meta dict with crop/duration/dest)."""
    video = Path(video)
    out = Path(out)
    profile = profile or FINAL_PROFILE
    resolution = normalize_resolution(resolution)
    src = src or probe(video)
    if not src.get("has_video"):
        raise ExportError(f"no video stream: {video}")
    src_w = int(src["width"])
    src_h = int(src["height"])
    src_dur = float(src["duration"] or 0.0)
    if src_w < 2 or src_h < 2:
        raise ExportError(f"bad video size {src_w}x{src_h}")
    if src_dur <= 0:
        raise ExportError(f"unknown duration for {video}")

    # Explicit timelines own their bounds. Legacy CLI/server arguments are
    # translated once, then use the same compositor as previews and effects.
    media = list(media or [])
    # Validate before generating legacy ids so an offline clip cannot silently
    # bind to the primary input just because it was assigned the same id.
    known_ids = {item.id for item in media}
    for clip in (video_clips or []) + (audio_clips or []):
        if clip.media_id and clip.media_id not in known_ids:
            raise ExportError(f"unknown timeline media id: {clip.media_id}")
    video_id = _input_media_id(media, video, "video")
    if video_clips is None:
        in_s = max(0.0, float(in_s or 0.0))
        if in_s >= src_dur:
            raise ExportError(f"in-point {in_s:.3f}s is past duration {src_dur:.3f}s")
        end = min(float(out_s) if out_s is not None else src_dur, src_dur)
        if end <= in_s + 0.04:
            raise ExportError("out-point must be after in-point")
        video_clips = [ClipInst(start=float(video_start or 0.0), in_s=in_s, out_s=end)]
    video_clips = [c.copy() for c in video_clips]
    for clip in video_clips:
        if not clip.media_id:
            clip.media_id = video_id

    audio_path = Path(audio) if audio else None
    audio_id = _input_media_id(media, audio_path, "audio") if audio_path is not None else ""
    if audio_path is not None and audio_clips is None:
        if audio_follows_in:
            # Driver audio shares the picture's source-time origin. The common
            # timeline builder clips it to the visible picture windows below.
            origin = video_clips[0].start if video_clips else float(video_start or 0.0)
            audio_clips = [ClipInst(start=origin)]
        else:
            audio_clips = [ClipInst(
                start=float(audio_start or 0.0),
                in_s=max(0.0, float(audio_in or 0.0)),
                out_s=float(audio_out) if audio_out is not None else 0.0,
            )]
    audio_clips = [c.copy() for c in (audio_clips or [])]
    for clip in audio_clips:
        if not clip.media_id:
            clip.media_id = audio_id or video_id

    dw, dh = profile_dest_size(aspect, profile, resolution)
    crop = cover_crop(src_w, src_h, dw, dh, pan_x, pan_y)
    return _build_timeline_cmd(
        video, out, audio_path=audio_path, aspect=aspect, resolution=resolution,
        pan_x=pan_x, pan_y=pan_y, audio_follows_in=audio_follows_in,
        audio_offset=audio_offset, video_clips=video_clips, audio_clips=audio_clips,
        media=media, src=src, src_w=src_w, src_h=src_h, src_dur=src_dur,
        dw=dw, dh=dh, crop=crop, use_replacement=audio_path is not None,
        use_source_audio=audio_path is None and use_video_soundtrack,
        crossfade_s=crossfade_s, profile=profile,
    )


def _timeline_parts(flat: list[tuple], out_dur: float) -> list[tuple]:
    """Build gap/seg parts.

    Seg: ``(seg, sinn, source_len, mid, tx, ty, scale, ttype, tdur, speed,
    fade_in_s, fade_out_s, volume, reverse, grain_strength)``.
    """
    parts: list[tuple] = []
    t = 0.0
    for row in flat:
        t0, t1, sinn, sout = (
            float(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
        )
        mid = str(row[4]) if len(row) > 4 else ""
        if t0 > t + 0.02:
            parts.append(("gap", t0 - t))
        transform = tuple(row[5:8]) if len(row) >= 8 else (0.0, 0.0, 1.0)
        ttype = row[8] if len(row) > 8 else TRANSITION_NONE
        tdur = float(row[9]) if len(row) > 9 else 0.0
        speed = normalize_speed(row[10] if len(row) > 10 else 1.0)
        fade_in_s = float(row[11]) if len(row) > 11 else 0.0
        fade_out_s = float(row[12]) if len(row) > 12 else 0.0
        source_len = max(0.0, sout - sinn)
        # Prefer source_len from bounds; fall back to timeline*speed if needed.
        if source_len <= 0.04:
            source_len = max(0.0, (t1 - t0) * speed)
        parts.append(
            (
                "seg",
                sinn,
                source_len,
                mid,
                *transform,
                ttype,
                tdur,
                speed,
                fade_in_s,
                fade_out_s,
                float(row[13]) if len(row) > 13 else 1.0,
                bool(row[14]) if len(row) > 14 else False,
                normalize_grain_strength(row[15]) if len(row) > 15 else 0.0,
            )
        )
        t = t1
    if out_dur > t + 0.02:
        parts.append(("gap", out_dur - t))
    if not parts:
        parts.append(("gap", max(out_dur, 0.05)))
    return parts


def _part_fades(part: tuple) -> tuple[float, float]:
    if part[0] != "seg":
        return 0.0, 0.0
    fi = float(part[10]) if len(part) > 10 else 0.0
    fo = float(part[11]) if len(part) > 11 else 0.0
    return max(0.0, fi), max(0.0, fo)


def _append_clip_fades(
    chain: list[str],
    *,
    kind: str,
    timeline_dur: float,
    fade_in_s: float,
    fade_out_s: float,
) -> None:
    """Append ffmpeg fade/afade filters for one prepared segment (#567).

    Video fades go through rgb24 with an explicit black so the frame reaches
    true black (yuv420p studio-range fades can look like dark gray).
    """
    fi, fo = clamp_clip_fades(fade_in_s, fade_out_s, timeline_dur)
    if fi <= 0.0 and fo <= 0.0:
        return
    if kind == "video":
        # Fade in full-range RGB so c=black is display black, then back to yuv420p.
        chain.append("format=rgb24")
        if fi > 0.0:
            chain.append(f"fade=t=in:st=0:d={fi:.6f}:c=black")
        if fo > 0.0:
            st = max(0.0, timeline_dur - fo)
            # Cover through the end so the fade completes (not almost-black).
            d = max(fo, timeline_dur - st + 1e-3)
            chain.append(f"fade=t=out:st={st:.6f}:d={d:.6f}:c=black")
            # Force the final ~1 frame solid black — ffmpeg fade can leave the
            # last sample slightly above 0 depending on fps/rounding.
            hold = max(0.04, 1.0 / 25.0)
            t0 = max(0.0, timeline_dur - hold)
            chain.append(
                "drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:"
                f"enable='gte(t\\,{t0:.6f})'"
            )
        chain.append("format=yuv420p")
    else:
        if fi > 0.0:
            chain.append(f"afade=t=in:st=0:d={fi:.6f}")
        if fo > 0.0:
            st = max(0.0, timeline_dur - fo)
            d = max(fo, timeline_dur - st + 1e-3)
            chain.append(f"afade=t=out:st={st:.6f}:d={d:.6f}")


def _xfade_name(transition: str) -> str | None:
    if transition == TRANSITION_DISSOLVE:
        return "fade"
    if transition == TRANSITION_WHITE_FLASH:
        return "fadewhite"
    return None


def _clamp_transition_duration(
    requested: float, prev_dur: float, next_dur: float
) -> float:
    return min(
        max(0.0, float(requested or 0.0)),
        max(0.0, float(prev_dur) - 0.05),
        max(0.0, float(next_dur) - 0.05),
    )


def _part_outgoing(part: tuple) -> tuple[str, float]:
    if part[0] != "seg":
        return TRANSITION_NONE, 0.0
    if len(part) >= 9:
        return normalize_transition(part[7], part[8])
    return TRANSITION_NONE, 0.0


def _join_transitions_for_parts(parts: list[tuple]) -> list[dict[str, Any]]:
    """Effective transition from parts[i] into parts[i+1] (gaps force hard cuts)."""
    out: list[dict[str, Any]] = []
    for i in range(len(parts) - 1):
        prev, nxt = parts[i], parts[i + 1]
        if prev[0] != "seg" or nxt[0] != "seg":
            out.append(
                {
                    "type": TRANSITION_NONE,
                    "requested_s": 0.0,
                    "duration": 0.0,
                    "applied": False,
                }
            )
            continue
        ttype, requested = _part_outgoing(prev)
        effective = _clamp_transition_duration(
            requested if ttype != TRANSITION_NONE else 0.0,
            _part_duration(prev),
            _part_duration(nxt),
        )
        applied = ttype != TRANSITION_NONE and effective > 0.001
        out.append(
            {
                "type": ttype if applied else TRANSITION_NONE,
                "requested_s": requested if ttype != TRANSITION_NONE else 0.0,
                "duration": effective if applied else 0.0,
                "applied": applied,
            }
        )
    return out


def _transitions_by_boundary_time(
    parts: list[tuple], joins: list[dict[str, Any]]
) -> dict[float, dict[str, Any]]:
    by_t: dict[float, dict[str, Any]] = {}
    t = 0.0
    for i, part in enumerate(parts[:-1]):
        t += _part_duration(part)
        by_t[round(t, 3)] = joins[i]
    return by_t


def _lookup_transition_at(
    by_t: dict[float, dict[str, Any]], boundary: float
) -> dict[str, Any]:
    key = round(boundary, 3)
    if key in by_t:
        return by_t[key]
    for k, val in by_t.items():
        if abs(k - boundary) <= 0.02:
            return val
    return {
        "type": TRANSITION_NONE,
        "requested_s": 0.0,
        "duration": 0.0,
        "applied": False,
    }


def _encode_tail(
    out: Path, out_dur: float, *, profile: EncodeProfile = FINAL_PROFILE
) -> list[str]:
    return [
        "-c:v",
        "libx264",
        "-preset",
        profile.preset,
        "-crf",
        str(int(profile.crf)),
        "-pix_fmt",
        "yuv420p",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-movflags",
        "+faststart",
        "-t",
        f"{out_dur:.6f}",
        "-f",
        "mp4",
        str(out),
    ]


def _part_speed(part: tuple) -> float:
    if part[0] != "seg":
        return 1.0
    if len(part) >= 10:
        return normalize_speed(part[9])
    return 1.0


def _part_duration(part: tuple) -> float:
    """Timeline duration of a gap or seg (source_len / speed for segs)."""
    if part[0] == "gap":
        return max(0.0, float(part[1]))
    source_len = max(0.0, float(part[2]))
    return source_len / _part_speed(part)


def _join_parts(
    filters: list[str],
    parts: list[tuple],
    labels: list[str],
    *,
    kind: str,
    crossfade_s: float = 0.0,
    join_transitions: list[dict[str, Any]] | None = None,
) -> tuple[str, float, list[dict[str, Any]]]:
    """Join prepared timeline parts with optional per-cut transitions.

    ``join_transitions[i]`` describes the cut from ``parts[i]`` into
    ``parts[i + 1]``. Gaps force hard cuts. When omitted, a legacy
    ``crossfade_s`` applies dissolve to every touching media pair.
    """
    if not labels:
        raise ExportError(f"no {kind} parts to join")
    if len(labels) == 1:
        return labels[0], _part_duration(parts[0]), []

    if join_transitions is None:
        legacy = max(0.0, float(crossfade_s or 0.0))
        join_transitions = []
        for i in range(len(parts) - 1):
            prev, nxt = parts[i], parts[i + 1]
            if legacy > 0.001 and prev[0] == "seg" and nxt[0] == "seg":
                dur = _clamp_transition_duration(
                    legacy, _part_duration(prev), _part_duration(nxt)
                )
                join_transitions.append(
                    {
                        "type": TRANSITION_DISSOLVE if dur > 0.001 else TRANSITION_NONE,
                        "requested_s": legacy,
                        "duration": dur if dur > 0.001 else 0.0,
                        "applied": dur > 0.001,
                    }
                )
            else:
                join_transitions.append(
                    {
                        "type": TRANSITION_NONE,
                        "requested_s": 0.0,
                        "duration": 0.0,
                        "applied": False,
                    }
                )
    elif len(join_transitions) != len(parts) - 1:
        raise ExportError(
            f"{kind} join_transitions length {len(join_transitions)} "
            f"!= {len(parts) - 1}"
        )

    current = labels[0]
    duration = _part_duration(parts[0])
    previous = parts[0]
    applied: list[dict[str, Any]] = []

    for i, (part, label) in enumerate(zip(parts[1:], labels[1:]), start=1):
        part_dur = _part_duration(part)
        info = join_transitions[i - 1]
        ttype = str(info.get("type") or TRANSITION_NONE)
        transition = float(info.get("duration") or 0.0)
        if previous[0] != "seg" or part[0] != "seg":
            ttype = TRANSITION_NONE
            transition = 0.0
        else:
            transition = _clamp_transition_duration(
                transition if ttype != TRANSITION_NONE else 0.0,
                _part_duration(previous),
                part_dur,
            )
            if transition <= 0.001:
                ttype = TRANSITION_NONE
                transition = 0.0

        # Full `kind`, not kind[0]: the audio callers pass "audio1"/"audio2", so
        # every track emitted the same [ajoinN] names. ffmpeg accepts that only
        # because each label is consumed before the next track reuses it -- an
        # emission-order dependency nothing enforces. Distinct names per track
        # remove it.
        out_label = f"{kind}join{i}"
        xfade = _xfade_name(ttype) if transition > 0.001 else None
        if xfade is not None:
            if kind.startswith("video"):
                offset = max(0.0, duration - transition)
                filters.append(
                    f"{current}{label}xfade=transition={xfade}:"
                    f"duration={transition:.6f}:offset={offset:.6f}[{out_label}]"
                )
            else:
                # Visual dissolve / white flash both use an audio acrossfade when
                # audio is continuous across the same cut.
                filters.append(
                    f"{current}{label}acrossfade=d={transition:.6f}:c1=tri:c2=tri"
                    f"[{out_label}]"
                )
            duration += part_dur - transition
            applied.append(
                {
                    "type": ttype,
                    "requested_s": float(info.get("requested_s") or transition),
                    "duration": transition,
                    "applied": True,
                }
            )
        else:
            if kind.startswith("video"):
                filters.append(f"{current}{label}concat=n=2:v=1:a=0[{out_label}]")
            else:
                filters.append(f"{current}{label}concat=n=2:v=0:a=1[{out_label}]")
            duration += part_dur
            applied.append(
                {
                    "type": TRANSITION_NONE,
                    "requested_s": float(info.get("requested_s") or 0.0),
                    "duration": 0.0,
                    "applied": False,
                }
            )
        current = f"[{out_label}]"
        previous = part

    return current, duration, applied


def _build_timeline_cmd(
    video: Path,
    out: Path,
    *,
    audio_path: Path | None,
    aspect: str,
    resolution: str,
    pan_x: float,
    pan_y: float,
    audio_follows_in: bool,
    audio_offset: float,
    video_clips: list[ClipInst],
    audio_clips: list[ClipInst] | None,
    src: dict[str, Any],
    src_w: int,
    src_h: int,
    src_dur: float,
    dw: int,
    dh: int,
    crop: Any,
    use_replacement: bool,
    use_source_audio: bool,
    crossfade_s: float = 0.0,
    media: list[MediaItem],
    profile: EncodeProfile = FINAL_PROFILE,
) -> tuple[list[str], dict[str, Any]]:
    profile = profile or FINAL_PROFILE
    if profile.proxy and any(normalize_grain_strength(c.grain_strength) > 0
                             for c in video_clips):
        # Coarse proxy compression otherwise erases light grain.
        profile = replace(profile, crf=min(profile.crf, FINAL_PROFILE.crf))
    by_id = {m.id: m for m in media}
    used_ids = {c.media_id for c in video_clips + (audio_clips or [])}
    probes: dict[str, dict[str, Any]] = {}
    durs: dict[str, float] = {}
    for m in media:
        if m.id not in used_ids:
            continue
        try:
            info = probe(m.path)
        except ProbeError as exc:
            raise ExportError(str(exc)) from exc
        probes[m.id] = info
        durs[m.id] = float(info.get("duration") or 0.0)
    # Higher video tracks take priority wherever their clips are present.
    vwork = sorted(video_clips, key=lambda clip: int(clip.track))
    if crossfade_s and float(crossfade_s) > 0.001:
        apply_legacy_crossfade(vwork, float(crossfade_s))
    vflats = {
        track: _flatten_clips([c for c in vwork if int(c.track) == track], durs)
        for track in (1, 2)
    }
    vflats = {track: rows for track, rows in vflats.items() if rows}
    vflat = _flatten_clips(vwork, durs if durs else src_dur)
    if not vflat:
        raise ExportError("no video on the timeline")
    # All exports end with the picture. Independent audio keeps its own source
    # clock and placement; driver audio is also restricted to picture windows.
    out_dur = max(vflat[-1][1], 0.05)
    audio_windows = [(0.0, out_dur)]
    if audio_follows_in:
        audio_windows = []
        for row in vflat:
            if audio_windows and row[0] <= audio_windows[-1][1] + 0.001:
                audio_windows[-1] = (audio_windows[-1][0], row[1])
            else:
                audio_windows.append((row[0], row[1]))
    aflats: dict[int, list[tuple]] = {}
    if use_replacement and audio_clips:
        for track in (1, 2):
            awork = [c for c in audio_clips if int(c.track) == track]
            if not awork:
                continue
            bounded = []
            for start, end in audio_windows:
                for clip in rebase_clips_for_window(awork, start, end, durs):
                    clip.start += start
                    bounded.append(clip)
            # An authored track outside the picture becomes silence, so audio
            # streams do not disappear just because its clips were trimmed out.
            aflats[track] = _flatten_clips(bounded, durs)
    elif use_source_audio:
        flat = [row for row in vflat if probes.get(row[4], {}).get("has_audio")]
        if flat:
            aflats[1] = flat
    v_parts = _timeline_parts(vflat, out_dur)
    v_parts_by_track = {track: _timeline_parts(rows, out_dur) for track, rows in vflats.items()}
    a_parts_by_track = {
        track: _timeline_parts(aflat, out_dur) for track, aflat in aflats.items()
    }

    inputs: list[Path] = []
    idx_of: dict[str, int] = {}
    input_index: dict[Path, int] = {}

    def add_input(mid: str) -> int:
        if mid in idx_of:
            return idx_of[mid]
        path = by_id[mid].path.resolve()
        if path not in input_index:
            input_index[path] = len(inputs)
            inputs.append(path)
        idx_of[mid] = input_index[path]
        return idx_of[mid]

    for rows in vflats.values():
        for row in rows:
            add_input(str(row[4]))
    for aflat in aflats.values():
        for row in aflat:
            add_input(str(row[4]))
    fps = float(src.get("fps") or 30) or 30.0
    if fps < 1:
        fps = 30.0

    v_mids = [str(p[3]) for parts in v_parts_by_track.values() for p in parts if p[0] == "seg"]
    v_idx_count = Counter(idx_of.get(mid, 0) for mid in v_mids)
    filters: list[str] = []
    v_split_at = {i: 0 for i in v_idx_count}
    for i, n in v_idx_count.items():
        if n > 1:
            filters.append(
                f"[{i}:v]split={n}" + "".join(f"[vin{i}_{k}]" for k in range(n))
            )

    frame_w, frame_h = dest_size(aspect, resolution)
    video_outputs: list[str] = []
    video_duration = 0.0
    v_applied: list[dict[str, Any]] = []
    for track, parts in sorted(v_parts_by_track.items()):
        labels: list[str] = []
        for i, part in enumerate(parts):
            lab = f"v{track}s{i}"
            tl_dur = _part_duration(part)
            canvas = (
                f"color=c=black@0.0:s={dw}x{dh}:r={fps:.4f}:d={tl_dur:.6f},"
                "format=yuva420p,settb=AVTB,setpts=PTS-STARTPTS,setsar=1"
            )
            if part[0] == "gap":
                filters.append(f"{canvas}[{lab}]")
            else:
                sinn, sdur, mid = float(part[1]), float(part[2]), str(part[3])
                tx, ty, clip_scale = map(float, part[4:7])
                speed = _part_speed(part)
                ii = idx_of.get(mid, 0)
                info = probes.get(mid) or src
                iw, ih = int(info.get("width") or src_w), int(info.get("height") or src_h)
                placement = cover_source_placement(
                    iw, ih, dw, dh, pan_x, pan_y,
                    tx * dw / frame_w, ty * dh / frame_h, clip_scale,
                )
                reverse = bool(part[13]) if len(part) > 13 else False
                if reverse:
                    duration = float(info.get("duration") or src_dur or 0)
                    sinn = max(0.0, duration - sinn - sdur)
                chain = [
                    f"trim=start={sinn:.6f}:duration={sdur:.6f}",
                    *(["reverse"] if reverse else []),
                    f"setpts=(PTS-STARTPTS)/{speed:.6f}",
                    f"scale={placement.w}:{placement.h}:flags=lanczos",
                    f"fps={fps:.4f}", "settb=AVTB", "setsar=1", "format=yuva420p",
                ]
                grain = normalize_grain_strength(part[14]) if len(part) > 14 else 0.0
                if grain > 0.0:
                    # Luma-only temporal noise leaves chroma and layer alpha intact.
                    chain.append(f"noise=c0s={max(1, round(grain))}:c0f=t+u:"
                                 "c1s=0:c2s=0:c3s=0")
                fi, fo = _part_fades(part)
                fi, fo = clamp_clip_fades(fi, fo, tl_dur)
                # Fade layer opacity, so lower tracks remain visible.
                if fi > 0:
                    chain.append(f"fade=t=in:st=0:d={fi:.6f}:alpha=1")
                if fo > 0:
                    chain.append(f"fade=t=out:st={max(0, tl_dur-fo):.6f}:"
                                 f"d={max(.001, fo-1/fps):.6f}:alpha=1")
                if v_idx_count[ii] > 1:
                    k = v_split_at[ii]
                    v_split_at[ii] += 1
                    pad = f"[vin{ii}_{k}]"
                else:
                    pad = f"[{ii}:v]"
                filters.append(f"{pad}{','.join(chain)}[{lab}fg]")
                filters.append(f"{canvas}[{lab}bg]")
                filters.append(
                    f"[{lab}bg][{lab}fg]overlay=x={placement.x}:y={placement.y}:"
                    f"shortest=1:eof_action=pass:format=auto,format=yuva420p[{lab}]"
                )
            labels.append(f"[{lab}]")
        joined, duration, applied = _join_parts(
            filters, parts, labels, kind=f"video{track}",
            join_transitions=_join_transitions_for_parts(parts),
        )
        video_duration = max(video_duration, duration)
        v_applied.extend(applied)
        video_outputs.append(joined)
    filters.append(
        f"color=c=black:s={dw}x{dh}:r={fps:.4f}:d={video_duration:.6f},"
        "format=yuv420p,settb=AVTB[canvas]"
    )
    background = "[canvas]"
    for i, layer in enumerate(video_outputs):
        lab = "v" if i == len(video_outputs) - 1 else f"composite{i}"
        filters.append(f"{background}{layer}overlay=eof_action=pass:repeatlast=0:"
                       f"format=auto,format=yuv420p[{lab}]")
        background = f"[{lab}]"
    # Source audio retains the established top-visible-track routing.
    v_cut_by_t = _transitions_by_boundary_time(v_parts, _join_transitions_for_parts(v_parts))

    have_audio = bool(a_parts_by_track) and (use_replacement or use_source_audio)
    if have_audio:
        all_a_parts = [p for parts in a_parts_by_track.values() for p in parts]
        a_mids = [str(p[3]) for p in all_a_parts if p[0] == "seg"]
        a_idx_count = Counter(idx_of.get(mid, 0) for mid in a_mids)
        a_split_at = {i: 0 for i in a_idx_count}
        for i, n in a_idx_count.items():
            if n > 1:
                filters.append(
                    f"[{i}:a]asplit={n}" + "".join(f"[ain{i}_{k}]" for k in range(n))
                )
        track_outputs: list[str] = []
        for track, a_parts in sorted(a_parts_by_track.items()):
            a_labs: list[str] = []
            for i, part in enumerate(a_parts):
                lab = f"a{track}s{i}"
                if part[0] == "gap":
                    d = float(part[1])
                    filters.append(
                        f"anullsrc=r=48000:cl=stereo:d={d:.6f},"
                        f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[{lab}]"
                    )
                else:
                    sinn, sdur, mid = float(part[1]), float(part[2]), str(part[3])
                    speed = _part_speed(part)
                    ii = idx_of.get(mid, 0)
                    reverse = bool(part[13]) if len(part) > 13 else False
                    if reverse:
                        sinn = max(0.0, durs.get(mid, src_dur) - sinn - sdur)
                    off = max(0.0, float(audio_offset or 0.0))
                    if a_idx_count[ii] > 1:
                        k = a_split_at[ii]
                        a_split_at[ii] = k + 1
                        pad = f"[ain{ii}_{k}]"
                    else:
                        pad = f"[{ii}:a]"
                    # Pitch follows rate (atempo); documented default for #531.
                    achain = [
                        f"atrim=start={sinn + off:.6f}:duration={sdur:.6f}",
                        *(["areverse"] if reverse else []),
                        "asetpts=PTS-STARTPTS",
                        *atempo_chain(speed),
                        f"volume={float(part[12]) if len(part) > 12 else 1.0:.6f}",
                        "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo",
                    ]
                    fade_in_s, fade_out_s = _part_fades(part)
                    _append_clip_fades(
                        achain,
                        kind="audio",
                        timeline_dur=_part_duration(part),
                        fade_in_s=fade_in_s,
                        fade_out_s=fade_out_s,
                    )
                    achain.append(f"apad=whole_dur={_part_duration(part):.6f}")
                    filters.append(f"{pad}{','.join(achain)}[{lab}]")
                a_labs.append(f"[{lab}]")
            if len(a_labs) > 1:
                a_joins: list[dict[str, Any]] = []
                t_cursor = 0.0
                for i in range(len(a_parts) - 1):
                    t_cursor += _part_duration(a_parts[i])
                    prev, nxt = a_parts[i], a_parts[i + 1]
                    if prev[0] == "seg" and nxt[0] == "seg":
                        # Match the video cut at this timeline boundary when audio
                        # is continuous across the same cut.
                        a_joins.append(_lookup_transition_at(v_cut_by_t, t_cursor))
                    else:
                        a_joins.append(
                            {
                                "type": TRANSITION_NONE,
                                "requested_s": 0.0,
                                "duration": 0.0,
                                "applied": False,
                            }
                        )
                a_label, _, _ = _join_parts(
                    filters,
                    a_parts,
                    a_labs,
                    kind=f"audio{track}",
                    join_transitions=a_joins,
                )
            else:
                a_label = a_labs[0]
            track_out = f"atrack{track}"
            filters.append(f"{a_label}anull[{track_out}]")
            track_outputs.append(f"[{track_out}]")
        if len(track_outputs) == 1:
            filters.append(f"{track_outputs[0]}anull[a]")
        else:
            filters.append(
                "".join(track_outputs)
                + f"amix=inputs={len(track_outputs)}:duration=longest:normalize=0[a]"
            )

    out_dur = max(0.05, video_duration)

    cmd = [
        which_ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-progress",
        "pipe:1",
        "-nostats",
        "-loglevel",
        "error",
    ]
    for p in inputs:
        cmd += ["-i", str(p)]
    cmd += ["-filter_complex", ";".join(filters)]
    if have_audio:
        cmd += ["-map", "[v]", "-map", "[a]"]
        cmd += [
            "-c:a",
            "aac",
            "-b:a",
            profile.audio_bitrate,
            "-ar",
            "48000",
            "-ac",
            "2",
        ]
        cmd += ["-disposition:a", "default"]
    else:
        cmd += ["-map", "[v]", "-an"]
    cmd += _encode_tail(out, out_dur, profile=profile)
    effective = [row for row in v_applied if row.get("applied")]
    meta = {
        "crop": {"x": crop.x, "y": crop.y, "w": crop.w, "h": crop.h},
        "dest": {
            "width": dw,
            "height": dh,
            "aspect": aspect,
            "resolution": resolution,
        },
        "in_s": vflat[0][2],
        "out_s": vflat[-1][3],
        "duration": out_dur,
        "audio": str(audio_path) if audio_path else None,
        "audio_follows_in": bool(audio_follows_in),
        "audio_offset": float(audio_offset or 0.0) if have_audio else None,
        "video_start": float(video_clips[0].start) if video_clips else 0.0,
        "audio_start": float(audio_clips[0].start) if audio_clips else 0.0,
        "clips": len(vflat),
        "inputs": len(inputs),
        "crossfade_s": max(
            (float(row["duration"]) for row in effective),
            default=max(0.0, float(crossfade_s or 0.0)),
        ),
        "transitions": v_applied,
        "profile": profile.name,
    }
    return cmd, meta


def _parse_progress_line(line: str) -> tuple[float | None, bool]:
    line = line.strip()
    if line == "progress=end":
        return None, True
    # FFmpeg emits the same microsecond count under both key names.
    if line.startswith(("out_time_us=", "out_time_ms=")):
        try:
            us = int(line.split("=", 1)[1])
            if us >= 0:
                return us / 1_000_000.0, False
        except ValueError:
            return None, False
    return None, False


class ExportCancelled(ExportError):
    """Raised when ``cancel_event`` is set during ``run_export``."""


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ExportCancelled("preview render cancelled")


def _encode(cmd: list[str], duration: float, timeout: float,
            cancel_event: threading.Event | None, progress: ProgressCb | None) -> None:
    """Drain both pipes while enforcing a deadline even if FFmpeg goes silent."""
    _check_cancel(cancel_event)
    deadline = time.monotonic() + timeout
    stderr = bytearray()
    pending = b""
    last = 0.0
    with selectors.DefaultSelector() as streams, subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as proc:
        try:
            assert proc.stdout is not None and proc.stderr is not None
            streams.register(proc.stdout, selectors.EVENT_READ)
            streams.register(proc.stderr, selectors.EVENT_READ)
            while streams.get_map() or proc.poll() is None:
                _check_cancel(cancel_event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExportError(f"ffmpeg timed out after {timeout:g}s")
                wait = min(remaining, 0.1)
                if not streams.get_map():
                    try:
                        proc.wait(timeout=wait)
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                for key, _ in streams.select(wait):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        streams.unregister(key.fd)
                    elif key.fileobj is proc.stderr:
                        stderr.extend(chunk[:8192 - len(stderr)])
                    elif progress and duration > 0:
                        *lines, pending = (pending + chunk).split(b"\n")
                        pending = pending[:8192]
                        for line in lines:
                            now, _ = _parse_progress_line(line.decode("ascii", "replace"))
                            if now is not None and now > last:
                                progress(min(1.0, now / duration), "encoding")
                                last = now
        finally:
            # Popen.__exit__ reaps the child, including on a callback failure.
            if proc.poll() is None:
                proc.kill()
    _check_cancel(cancel_event)
    if proc.returncode:
        detail = stderr.decode("utf-8", "replace").strip()[:800]
        raise ExportError(f"ffmpeg failed (exit {proc.returncode}): {detail}")


def run_export(
    video: Path,
    out: Path,
    *,
    audio: Path | None = None,
    aspect: str = "9:16",
    pan_x: float = 0.5,
    pan_y: float = 0.5,
    in_s: float = 0.0,
    out_s: float | None = None,
    audio_follows_in: bool = False,
    audio_offset: float = 0.0,
    video_start: float = 0.0,
    audio_start: float = 0.0,
    audio_in: float = 0.0,
    audio_out: float | None = None,
    video_clips: list[ClipInst] | None = None,
    audio_clips: list[ClipInst] | None = None,
    media: list[MediaItem] | None = None,
    use_video_soundtrack: bool = True,
    crossfade_s: float = 0.0,
    resolution: str | None = None,
    profile: EncodeProfile = FINAL_PROFILE,
    progress: ProgressCb | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 1800.0,
) -> dict[str, Any]:
    video = Path(video).expanduser().resolve()
    out = Path(out).expanduser().resolve()
    audio_p = Path(audio).expanduser().resolve() if audio else None
    if audio_p is not None and not audio_p.is_file():
        raise ExportError(f"audio not found: {audio_p}")
    if not video.is_file():
        raise ExportError(f"video not found: {video}")

    _check_cancel(cancel_event)
    if out in (video, audio_p) or any(m.path.resolve() == out for m in media or []):
        raise ExportError("export would overwrite source media")
    src = probe(video)
    # Each job owns its temporary file even when a cancelled preview is retried.
    tmp = out.with_name(f".{uuid.uuid4().hex}.mp4.tmp")
    cmd, meta = build_cmd(
        video,
        tmp,
        audio=audio_p,
        aspect=aspect,
        pan_x=pan_x,
        pan_y=pan_y,
        in_s=in_s,
        out_s=out_s,
        audio_follows_in=audio_follows_in,
        audio_offset=audio_offset,
        video_start=video_start,
        audio_start=audio_start,
        audio_in=audio_in,
        audio_out=audio_out,
        video_clips=video_clips,
        audio_clips=audio_clips,
        media=media,
        use_video_soundtrack=use_video_soundtrack,
        crossfade_s=crossfade_s,
        resolution=resolution,
        src=src,
        profile=profile or FINAL_PROFILE,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    if progress:
        progress(0.0, "encoding")
    try:
        _encode(cmd, float(meta["duration"]), timeout, cancel_event, progress)
        if not tmp.is_file() or not tmp.stat().st_size:
            raise ExportError("ffmpeg produced no output")
        gated = gate_h264(tmp)
        if not gated.get("gate_ok"):
            raise ExportError(gated.get("gate_reason") or "H.264 gate failed")
        _check_cancel(cancel_event)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    # Eagle may consume the file immediately after the atomic rename.
    gated.update(path=str(out), name=out.name)
    if progress:
        progress(1.0, "done")
    return {
        "ok": True,
        "out": str(out),
        "cmd": cmd,
        "meta": meta,
        "gate": gated,
    }


def default_out_path(
    video: Path,
    aspect: str,
    *,
    original_name: str | None = None,
    dest_dir: Path | None = None,
) -> Path:
    """Always `{stem}_{9x16}.mp4` (or _2, _3, …). Never keeps a non-mp4 suffix."""
    video = Path(video)
    safe = aspect.replace(":", "x")
    tag = f"_{safe}"
    stem = Path(original_name or video.name).stem
    if stem.endswith(tag):
        out_stem = stem
    else:
        out_stem = f"{stem}{tag}"
    folder = Path(dest_dir) if dest_dir else inbox_dir()
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / f"{out_stem}.mp4"
    if not candidate.exists():
        return candidate
    n = 2
    while True:
        alt = folder / f"{out_stem}_{n}.mp4"
        if not alt.exists():
            return alt
        n += 1
