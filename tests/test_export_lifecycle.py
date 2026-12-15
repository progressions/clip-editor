"""Exercise actual child pipes, cancellation and atomic output delivery."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from clip_editor.export import ExportCancelled, ExportError, run_export
from clip_editor.probe import ProbeError
from clip_editor.project import ClipInst, MediaItem


class ExportLifecycleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"source")
        self.out = self.root / "out.mp4"
        self.out.write_bytes(b"previous export")
        self.enterContext(patch("clip_editor.export.probe", return_value={
            "has_video": True, "duration": 2, "width": 64, "height": 64,
        }))

    def encode(self, script, **kwargs):
        def command(video, tmp, **options):
            self.tmp = tmp
            code = ("import sys, os, time; from pathlib import Path; "
                    "Path(sys.argv[1]).write_bytes(b'partial'); " + script)
            return [sys.executable, "-c", code, str(tmp)], {"duration": 2}

        with patch("clip_editor.export.build_cmd", side_effect=command):
            return run_export(self.source, self.out, **kwargs)

    def assert_preserved(self):
        self.assertFalse(self.tmp.exists())
        self.assertEqual(self.out.read_bytes(), b"previous export")
        self.assertEqual(self.source.read_bytes(), b"source")

    def test_cancel_removes_tmp_and_reaps_silent_child(self):
        cancel = threading.Event()
        pid = self.root / "pid"
        def on_progress(fraction, stage):
            if fraction > 0:
                cancel.set()

        with self.assertRaises(ExportCancelled):
            self.encode(f"Path({str(pid)!r}).write_text(str(os.getpid())); "
                        "print('out_time_us=500000', flush=True); time.sleep(5)",
                        cancel_event=cancel, progress=on_progress, timeout=2)
        self.assert_preserved()
        with self.assertRaises(ChildProcessError):
            os.waitpid(int(pid.read_text()), os.WNOHANG)

    def test_timeout_while_silent_or_after_pipes_close(self):
        for script in ("time.sleep(2)", "os.close(1); os.close(2); time.sleep(2)"):
            with self.subTest(script=script), self.assertRaisesRegex(ExportError, "timed out"):
                self.encode(script, timeout=.15)
            self.assert_preserved()

    def test_noisy_failure_with_invalid_utf8(self):
        with self.assertRaisesRegex(ExportError, "bad input"):
            self.encode("os.write(2, b'bad input \\xff' * 50000); sys.exit(2)", timeout=2)
        self.assert_preserved()

    def test_probe_failure_and_late_cancel_preserve_destination(self):
        with patch("clip_editor.export.gate_h264", side_effect=ProbeError("bad output")):
            with self.assertRaises(ProbeError):
                self.encode("pass")
        self.assert_preserved()
        cancel = threading.Event()
        def gate(path):
            cancel.set()
            return {"gate_ok": True}

        with patch("clip_editor.export.gate_h264", side_effect=gate):
            with self.assertRaises(ExportCancelled):
                self.encode("pass", cancel_event=cancel)
        self.assert_preserved()

    def test_progress_units_and_intake_consumed_immediately_after_rename(self):
        progress = Mock()
        def consume(src, dst):
            os.rename(src, dst)
            dst.unlink()

        other = self.root / "out.mp4.tmp"
        other.write_bytes(b"other job")
        with patch("clip_editor.export.gate_h264", return_value={"gate_ok": True}) as gate, \
                patch("clip_editor.export.os.replace", side_effect=consume):
            result = self.encode("print('out_time_ms=500000'); print('out_time_us=500000')",
                                 progress=progress)
        gate.assert_called_once_with(self.tmp)
        self.assertEqual([c.args for c in progress.call_args_list],
                         [(0, "encoding"), (.25, "encoding"), (1, "done")])
        self.assertEqual(result["gate"]["path"], str(self.out))
        self.assertEqual(other.read_bytes(), b"other job")

    def test_refuses_to_replace_sources_or_substitute_offline_clips(self):
        with self.assertRaisesRegex(ExportError, "overwrite source"):
            run_export(self.source, self.source)
        with self.assertRaisesRegex(ExportError, "unknown timeline media id"):
            run_export(self.source, self.out, video_clips=[ClipInst(media_id="m1")],
                       media=[MediaItem("other", self.source, "audio")])
