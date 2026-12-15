"""Run from the source root with python -m benchmarks.timeline."""
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from clip_editor.export import _flatten_clips
from clip_editor.preview import build_timeline_segments
from clip_editor.project import ClipInst, MediaItem


def measure(label, operation, expected):
    seconds = []
    for _ in range(3):
        start = perf_counter()
        result = operation()
        seconds.append(perf_counter() - start)
        assert len(result) == expected
    print(f"{label}: {median(seconds) * 1000:.3f} ms", flush=True)


def main():
    with TemporaryDirectory() as directory:
        media = []
        for i in range(500):
            path = Path(directory) / f"source-{i}.mp4"
            path.touch()
            media.append(MediaItem(str(i), path, "video"))
        clips = [ClipInst(start=i, out_s=1, media_id=str(i % len(media)))
                 for i in range(5000)]
        for count in (50, 500):
            measure(f"preview segments ({count} clips, {count} files)",
                    lambda: build_timeline_segments(
                        video_clips=clips[:count], audio_clips=[], src_durs=2.0,
                        media=media[:count], aspect="9:16", pan_x=.5, pan_y=.5,
                        audio_follows_in=False, use_video_soundtrack=True, audio_offset=0,
                    ), count)
        for count in (500, 5000):
            measure(f"flatten ({count} sequential clips)",
                    lambda: _flatten_clips(clips[:count], 2.0), count)


if __name__ == "__main__":
    main()
