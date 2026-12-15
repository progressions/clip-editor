"""Measure GTK undo/redo handlers with an unchanged eight-video bin.

Run on a desktop with python -m benchmarks.undo. Uses temporary test media,
a private autosave path, and no external project or Eagle output.
"""
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from statistics import median
from unittest.mock import patch

from clip_editor import preview, project
from clip_editor.project import ClipInst, MediaItem, Project
from clip_editor.ui import EditorWindow, Gdk


def main():
    if Gdk.Display.get_default() is None:
        raise SystemExit("A GTK display is required")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        source = root / "0.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=320x180:rate=24:duration=2", "-c:v", "libx264", str(source),
        ], check=True)
        media = [MediaItem(str(i), root / f"{i}.mp4", "video") for i in range(8)]
        for item in media[1:]:
            shutil.copyfile(source, item.path)
        clips = [ClipInst(start=i, out_s=1, media_id=item.id) for i, item in enumerate(media)]
        with patch.object(project, "STATE_DIR", root), \
                patch.object(project, "AUTOSAVE_PATH", root / "autosave.clip.json"), \
                patch.object(preview, "PREVIEW_CACHE_DIR", root / "cache"):
            win = EditorWindow()
            win._open_from_cli = True
            try:
                win._apply_project(Project(video=source, media=media, video_clips=clips))
                win._reset_history_to_current()
                win.video_clips[0].transform_x = 10
                win._checkpoint()
                times = []
                for _ in range(3):
                    for operation, expected in ((win._on_undo, 0), (win._on_redo, 10)):
                        start = time.perf_counter()
                        operation()
                        times.append(time.perf_counter() - start)
                        assert win.video_clips[0].transform_x == expected
                print(f"GTK undo/redo (8 videos): {median(times) * 1000:.3f} ms")
            finally:
                win._on_close()
                win.destroy()


if __name__ == "__main__":
    main()
