"""Media replacement, timeline indexing and baked playback regressions."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from clip_editor import preview
from clip_editor.export import _flatten_clips
from clip_editor.probe import ProbeError, gate_h264, probe
from clip_editor.project import TRANSITION_DISSOLVE, ClipInst, MediaItem
from clip_editor.ui import EditorWindow


class MediaCacheTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "source.mp4"
        self.source.write_bytes(b"original")
        self.media = [MediaItem("v", self.source, "video")]
        self.clips = [ClipInst(start=i, out_s=1, media_id="v") for i in range(50)]

    def replace_source(self):
        replacement = self.source.with_suffix(".new")
        replacement.write_bytes(b"replaced")
        mtime = self.source.stat().st_mtime_ns
        os.utime(replacement, ns=(mtime, mtime))
        replacement.replace(self.source)

    def segments(self):
        return preview.build_timeline_segments(
            video_clips=self.clips, audio_clips=[], src_durs=10,
            aspect="1:1", pan_x=.5, pan_y=.5, audio_follows_in=False,
            use_video_soundtrack=True, audio_offset=0, media=self.media,
        )

    def test_probe_caches_successful_versions_and_isolates_mutations(self):
        with patch("clip_editor.probe._run_ffprobe", side_effect=[
            ProbeError("unreadable"), {"format": {"duration": "5"}},
            {"format": {"duration": "7"}},
        ]) as run:
            with self.assertRaises(ProbeError):
                probe(self.source)
            gate_h264(self.source)
            info = probe(self.source)
            self.assertNotIn("gate_ok", info)
            self.assertEqual(info["duration"], 5)
            self.replace_source()
            self.assertEqual(probe(self.source)["duration"], 7)
            self.source.unlink()
            with self.assertRaises(ProbeError):
                probe(self.source)
            self.assertEqual(run.call_count, 3)

    def test_index_reads_each_range_and_file_once_per_refresh(self):
        with patch.object(preview, "_clip_used_range", wraps=preview._clip_used_range) as used, \
                patch.object(preview, "file_identity", wraps=preview.file_identity) as identity:
            before = self.segments()
            self.assertEqual(used.call_count, len(self.clips))
            identity.assert_called_once_with(self.source)
        self.replace_source()
        self.assertNotEqual(before[0].fingerprint, self.segments()[0].fingerprint)

    def test_edit_history_reuses_unchanged_bin_but_reloads_replacements(self):
        win = SimpleNamespace(
            _applying_history=True, media=self.media, media_info={"v": {}},
            _media_versions={"v": EditorWindow._visual_key(self.source)},
            _visual_key=EditorWindow._visual_key, _clear_visuals=Mock(), _queue_visuals=Mock(),
        )
        with patch("clip_editor.ui.probe", return_value={}) as read, \
                patch("clip_editor.ui._load_frame") as frame:
            EditorWindow._install_media_list(win, [self.media[0].copy()])
            read.assert_not_called()
            frame.assert_not_called()
            self.replace_source()
            EditorWindow._install_media_list(win, [self.media[0].copy()])
            read.assert_called_once_with(self.source)
            frame.assert_called_once_with(self.source)

    def test_only_segments_in_current_playthrough_are_usable(self):
        baked = set(self.segments())
        self.clips[1].reverse = True
        win = SimpleNamespace(
            _proxy_exists=lambda: True, _reverse_proxy_current=False,
            _playthrough_segments=baked, _cache_segments=self.segments(),
        )
        with patch.object(preview.TimelineSegment, "is_green", return_value=True):
            self.assertTrue(EditorWindow._cached_playback_available(win, .5))
            self.assertFalse(EditorWindow._cached_playback_available(win, 1.5))
            self.assertFalse(EditorWindow._cached_playback_available(win, 100))

    def test_transition_does_not_join_different_tracks(self):
        self.clips[0].transition = TRANSITION_DISSOLVE
        self.clips[1].track = 2
        self.assertFalse(preview.has_touching_follower(self.clips, 0, 10))
        self.assertEqual(self.segments()[0].render_t1, 1)

    def test_nested_overlays_preserve_priority_and_later_overlap(self):
        self.clips = [ClipInst(start=4, out_s=1, media_id="a"),
                      ClipInst(start=0, out_s=10, media_id="b"),
                      ClipInst(start=1, out_s=1, media_id="c"),
                      ClipInst(start=6, out_s=1, media_id="d")]
        for segment in self.segments():
            a, b = segment.render_t0, segment.render_t1
            naive = [
                c for c in self.clips
                if (r := preview._clip_used_range(c, 10))
                and r[3] > r[2] + preview.SEGMENT_MIN_S
                and r[1] > a + 0.001 and r[0] < b - 0.001
            ]
            self.assertEqual(preview._ClipRanges(self.clips, 10).touching(a, b), naive)
        rows = _flatten_clips(self.clips, 10)
        self.assertEqual([(row[0], row[1], row[4]) for row in rows],
                         [(0, 1, "b"), (1, 2, "c"), (2, 6, "b"), (6, 7, "d"), (7, 10, "b")])
