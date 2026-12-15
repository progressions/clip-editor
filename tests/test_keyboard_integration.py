"""Exercise keyboard editing/history on a real window with external I/O stubbed."""
import unittest
from pathlib import Path
from unittest.mock import patch

from clip_editor.project import ClipInst, MediaItem
from clip_editor.ui import EditorWindow, Gdk, Gtk


class KeyboardEditingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            raise unittest.SkipTest('GTK display unavailable')

    def setUp(self):
        for name in ('_restore_autosave', '_schedule_autosave', '_schedule_checkpoint',
                     '_load_media', '_apply_timeline_frame', '_refresh_cache_bar',
                     '_install_media_list', '_flush_autosave'):
            patcher = patch.object(EditorWindow, name, return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.win = EditorWindow()
        self.addCleanup(self.win.destroy)
        self.addCleanup(self.win._on_close)
        self.win.media = [MediaItem(id='v', path=Path('/tmp/keyboard-fixture.mp4'), kind='video')]
        self.win.media_info = {'v': {'duration': 20, 'has_audio': True, 'width': 320, 'height': 240}}
        self.win.video_path = self.win.media[0].path
        self.win.video_info = self.win.media_info['v']
        self.win.video_clips = [ClipInst(start=0, out_s=5, media_id='v'),
                               ClipInst(start=5, out_s=5, media_id='v')]
        self.win.sel_v, self.win.sel_vs, self.win.sel_kind = 0, {0}, 'video'
        self.win._refresh_fit()
        self.win._history = []
        self.win._hist_i = -1
        self.win._checkpoint()
        self.win.timeline.grab_focus()

    def key(self, key):
        return self.win._on_key_pressed(None, key, 0, 0)

    def test_reverse_selected_clips_and_undo_redo(self):
        w = self.win
        w.sel_vs = {0, 1}
        spans = [c.used_times(20) for c in w.video_clips]
        w._sync_speed_controls()
        w.reverse_check.set_active(True)
        self.assertTrue(all(c.reverse for c in w.video_clips))
        self.assertEqual([c.used_times(20) for c in w.video_clips], spans)
        self.assertEqual(len(w._history), 2)
        self.assertTrue(all(c.reverse for c in w.timeline.aclips))
        w._on_undo()
        self.assertFalse(any(c.reverse for c in w.video_clips))
        w._on_redo()
        self.assertTrue(all(c.reverse for c in w.video_clips))
        self.assertEqual([c.used_times(20) for c in w.video_clips], spans)

    def test_reverse_full_source_creates_history_and_preserves_external_audio(self):
        w = self.win
        w.video_clips = [ClipInst(out_s=20, media_id='v')]
        w.audio_clips = [ClipInst(start=0, out_s=20, media_id='v')]
        w.sel_a = 0
        w.follow_in.set_active(True)
        w._refresh_fit()
        w._checkpoint()
        old_key = w._snapshot_key()
        w.reverse_check.set_active(True)
        self.assertNotEqual(old_key, w._snapshot_key())
        self.assertFalse(w.audio_clips[0].reverse)
        self.assertEqual(w.audio_clips[0].used_times(20), (0, 20))
        w._on_undo()
        self.assertFalse(w.video_clips[0].reverse)

    def test_reversing_trimmed_video_does_not_move_following_audio(self):
        w = self.win
        w.video_clips = [ClipInst(start=2, in_s=1, out_s=5, media_id='v')]
        w.audio_clips = [ClipInst(start=2, out_s=20, media_id='v')]
        w.sel_a = 0
        w.follow_in.set_active(True)
        w._refresh_fit()
        span = w.audio_clips[0].used_times(20)
        w.reverse_check.set_active(True)
        self.assertEqual(w.audio_clips[0].used_times(20), span)

    def test_reverse_play_requests_render_before_native_playback(self):
        w = self.win
        w.video_clips[0].set_reverse(True, 20)
        with patch.object(w, '_start_playthrough_render') as render:
            w._begin_timeline_play(1)
        render.assert_called_once()
        self.assertEqual(w._play_after_render, 1)
        self.assertFalse(w.playing)

    def test_reverse_seek_maps_to_source_and_trim_maps_to_playback_order(self):
        w = self.win
        c = w.video_clips[0]
        c.set_reverse(True, 20)
        self.assertAlmostEqual(w._source_time(c, 1, 20), 4 - 1 / 30)
        w._sync_timeline_clips()
        w.timeline.set_playhead(1)
        w._set_clip_bound(True)
        self.assertAlmostEqual(w.video_clips[0].in_s, 16)

    def test_media_browser_search_places_at_playhead_on_active_track_and_undo(self):
        w = self.win
        w.timeline.nav_kind, w.timeline.nav_track = 'video', 2
        w.timeline.set_playhead(3)
        w._open_media_browser()
        w.media_search.set_text('keyboard-fixture')
        self.assertTrue(w._on_media_browser_key(None, Gdk.KEY_Return, 0, 0))
        self.assertEqual(len(w.video_clips), 3)
        placed = w.video_clips[-1]
        self.assertEqual((placed.media_id, placed.track, placed.start), ('v', 2, 3))
        w._on_undo()
        self.assertEqual(len(w.video_clips), 2)

    def test_media_browser_filter_no_results_and_render_lock_do_not_place(self):
        w = self.win
        w._open_media_browser()
        w.media_search.set_text('does-not-exist')
        w._on_media_browser_key(None, Gdk.KEY_Return, 0, 0)
        self.assertEqual(len(w.video_clips), 2)
        self.assertIsNone(w.media_browser_list.get_selected_row())
        w.media_search.set_text('')
        w._filter_media_browser()
        w.exporting = True
        w._on_media_browser_key(None, Gdk.KEY_Return, 0, 0)
        self.assertEqual(len(w.video_clips), 2)
        w.exporting = False
        w._on_media_browser_key(None, Gdk.KEY_Escape, 0, 0)

    def test_media_browser_keyboard_reaches_items_beyond_visible_rows(self):
        import time
        from clip_editor.ui import GLib
        w = self.win
        w.media = [MediaItem(f'v{i}', Path(f'/tmp/video-{i:02}.mp4'), 'video')
                   for i in range(40)]
        w.present()
        context = GLib.MainContext.default()
        deadline = time.monotonic() + .4
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            time.sleep(.005)
        w.timeline.grab_focus()
        self.assertTrue(self.key(Gdk.KEY_b))
        for _ in range(30):
            w._on_media_browser_key(None, Gdk.KEY_Down, 0, 0)
        context = GLib.MainContext.default()
        deadline = time.monotonic() + .4
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            time.sleep(.005)
        self.assertEqual(w.media_browser_list.get_selected_row().media_id, 'v30')
        self.assertGreater(w.media_browser_scroll.get_vadjustment().get_value(), 0)
        w.media_search.set_text('video-39')
        w._filter_media_browser()
        self.assertEqual(w.media_browser_list.get_selected_row().media_id, 'v39')
        w._on_media_browser_key(None, Gdk.KEY_Escape, 0, 0)
        self.assertEqual(len(w.video_clips), 2)

    def test_move_and_undo_are_atomic_and_escape_preserves_selection(self):
        self.key(Gdk.KEY_m)
        self.assertEqual(self.win.keyboard_mode, 'move')
        self.key(Gdk.KEY_l)
        self.assertEqual(self.win.video_clips[0].start, 1)
        self.assertEqual(len(self.win._history), 2)
        self.key(Gdk.KEY_Escape)
        self.assertEqual(self.win.keyboard_mode, '')
        self.assertEqual(self.win.sel_v, 0)
        self.win._on_undo()
        self.assertEqual(self.win.video_clips[0].start, 0)
        self.win._on_redo()
        self.assertEqual(self.win.video_clips[0].start, 1)

    def test_source_audio_detaches_only_when_changed_and_undo_restores_link(self):
        self.key(Gdk.KEY_j)
        self.assertEqual(self.win.sel_kind, 'audio')
        self.key(Gdk.KEY_m)
        self.key(Gdk.KEY_h)
        self.assertTrue(self.win.use_video_soundtrack)
        self.assertEqual(self.win.audio_clips, [])
        self.key(Gdk.KEY_l)
        self.assertFalse(self.win.use_video_soundtrack)
        self.assertEqual(self.win.audio_clips[0].start, 1)
        self.assertEqual(self.win.video_clips[0].start, 0)
        self.assertEqual(len(self.win._history), 2)
        self.win._on_undo()
        self.assertTrue(self.win.use_video_soundtrack)
        self.assertEqual(self.win.audio_clips, [])

    def test_track_change_and_focus_loss_exit_mode(self):
        self.key(Gdk.KEY_m)
        self.key(Gdk.KEY_j)
        self.assertEqual(self.win.keyboard_mode, '')

    def test_increment_ladder_and_boundary_move(self):
        self.key(Gdk.KEY_m)
        self.key(Gdk.KEY_Up)
        self.assertEqual(self.win.keyboard_increment, 10)
        self.key(Gdk.KEY_Down)
        self.key(Gdk.KEY_Down)
        self.assertEqual(self.win.keyboard_increment, .1)
        self.key(Gdk.KEY_Down)
        self.assertEqual(self.win.keyboard_increment, 'clip')
        self.key(Gdk.KEY_l)
        self.assertEqual(self.win.video_clips[0].start, 5)
        self.key(Gdk.KEY_Escape)
        self.key(Gdk.KEY_m)
        self.assertEqual(self.win.keyboard_increment, 'clip')
        self.key(Gdk.KEY_m)
        self.win.command_entry.grab_focus()
        # Focus controller leave is delivered by GTK's focus transition.
        self.assertEqual(self.win.keyboard_mode, '')

    def test_right_trim_on_audio_ripples_and_undo_restores_everything(self):
        self.key(Gdk.KEY_j)
        self.key(Gdk.KEY_bracketright)
        self.key(Gdk.KEY_h)
        self.assertAlmostEqual(self.win.audio_clips[0].out_s, 4.9)
        self.assertAlmostEqual(self.win.audio_clips[1].start, 4.9)
        self.assertEqual(self.win.video_clips[1].start, 5)
        self.assertEqual(len(self.win._history), 2)
        self.win._on_undo()
        self.assertEqual(self.win.audio_clips, [])
        self.assertTrue(self.win.use_video_soundtrack)

    def test_seek_mode_moves_playhead_without_editing_clips(self):
        before = [c.copy() for c in self.win.video_clips]
        self.key(Gdk.KEY_s)
        self.assertEqual(self.win.keyboard_mode, 'seek')
        self.key(Gdk.KEY_l)
        self.assertAlmostEqual(self.win.timeline.playhead, .1)
        self.key(Gdk.KEY_Down)
        self.key(Gdk.KEY_l)
        self.assertAlmostEqual(self.win.timeline.playhead, 4 / 30)
        self.key(Gdk.KEY_Down)
        self.key(Gdk.KEY_l)
        self.assertAlmostEqual(self.win.timeline.playhead, 5)
        self.assertEqual(self.win.video_clips, before)
        self.assertEqual(len(self.win._history), 1)

    def test_split_uses_playback_speed_and_selects_right_piece(self):
        self.win.video_clips[0].speed = 2
        self.win.timeline.nav_kind = 'video'
        self.win.timeline.nav_track = 1
        self.win.timeline.set_playhead(2)
        self.key(Gdk.KEY_t)
        left, right = self.win.video_clips[:2]
        self.assertAlmostEqual(left.out_s, 4)
        self.assertAlmostEqual(right.in_s, 4)
        self.assertAlmostEqual(right.start, -2)
        self.assertEqual(self.win.sel_v, 1)
        # Speed and split are separate edits, even before the debounce fires.
        self.assertEqual(len(self.win._history), 3)
        self.win._on_undo()
        self.assertEqual(len(self.win.video_clips), 2)
        self.assertEqual(self.win.video_clips[0].speed, 2)
        self.win._on_undo()
        self.assertEqual(self.win.video_clips[0].speed, 1)

    def test_audio_reorder_and_undo(self):
        self.key(Gdk.KEY_j)
        self.key(Gdk.KEY_r)
        self.key(Gdk.KEY_l)
        self.assertEqual([c.start for c in self.win.audio_clips], [5, 0])
        self.assertEqual(self.win.timeline.audio_kind, 'replace')
        self.assertEqual([c.start for c in self.win.timeline.aclips], [5, 0])
        self.assertEqual([c.start for c in self.win.video_clips], [0, 5])
        self.assertEqual(len(self.win._history), 2)
        self.win._on_undo()
        self.assertEqual(self.win.audio_clips, [])
        self.assertTrue(self.win.use_video_soundtrack)

    def test_question_opens_and_closes_help_without_changing_mode_or_history(self):
        before = [c.copy() for c in self.win.video_clips]
        self.key(Gdk.KEY_m)
        history_len = len(self.win._history)
        self.key(Gdk.KEY_question)
        self.assertTrue(self.win.keyboard_help.get_visible())
        self.assertEqual(self.win.keyboard_mode, 'move')
        self.assertEqual(self.win.video_clips, before)
        self.assertEqual(len(self.win._history), history_len)
        self.assertIn('Timeline navigation', self.win.keyboard_help_body.get_text())
        self.key(Gdk.KEY_Escape)
        self.assertFalse(self.win.keyboard_help.get_visible())
        self.assertEqual(self.win.keyboard_mode, 'move')
        self.key(Gdk.KEY_question)
        self.assertTrue(self.win.keyboard_help.get_visible())
        self.key(Gdk.KEY_question)
        self.assertFalse(self.win.keyboard_help.get_visible())

    def test_clickable_help_preserves_timeline_focus_and_mode(self):
        self.key(Gdk.KEY_m)
        self.assertFalse(self.win.btn_keyboard_help.get_focus_on_click())
        self.assertFalse(self.win.btn_keyboard_help.get_focusable())
        self.win.btn_keyboard_help.emit('clicked')
        self.assertTrue(self.win.keyboard_help.get_visible())
        self.assertIs(self.win.get_focus(), self.win.timeline)
        self.assertEqual(self.win.keyboard_mode, 'move')
        self.assertEqual(self.win.sel_vs, {0})
        self.assertTrue(self.win.keyboard_help.has_css_class('clip-pop'))
        self.win.btn_keyboard_help.emit('clicked')
        self.assertFalse(self.win.keyboard_help.get_visible())

    def test_help_lists_current_shortcuts_and_does_not_capture_text_input(self):
        self.key(Gdk.KEY_question)
        text = self.win.keyboard_help_body.get_text()
        for hint in ('Space', 'editor controls', 'except the command line', 'zoom in', 'fit timeline',
                     'Enter', 'safe zones', 'export', 'Ctrl+Shift+S', 'rp', ':grain 0–100'):
            self.assertIn(hint, text)
        self.key(Gdk.KEY_Escape)
        self.win.command_entry.grab_focus()
        self.assertFalse(self.key(Gdk.KEY_question))
        self.assertFalse(self.win.keyboard_help.get_visible())
        self.win.btn_keyboard_help.emit('clicked')
        self.assertTrue(self.win.keyboard_help.get_visible())
        self.assertTrue(self.key(Gdk.KEY_Escape))
        self.assertFalse(self.win.keyboard_help.get_visible())
        self.assertTrue(self.win.command_entry.has_focus() or
                        self.win.get_focus().is_ancestor(self.win.command_entry))

    def test_shift_question_and_close_cleanup(self):
        self.assertTrue(self.win._on_key_pressed(
            None, Gdk.KEY_question, 0, Gdk.ModifierType.SHIFT_MASK))
        self.assertTrue(self.win.keyboard_help.get_visible())
        self.assertLessEqual(self.win.keyboard_help_scroll.get_min_content_height(), 440)
        self.win._on_close()
        self.assertIsNone(self.win.keyboard_help.get_parent())
