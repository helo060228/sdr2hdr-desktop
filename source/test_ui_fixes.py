"""Exercise the desktop controls without starting hardware detection or power actions."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import app


class LayoutTransitionTests(unittest.TestCase):
    """Run the real geometry callbacks, including resizes delivered during a reflow."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0)
        self.root.tk.call("tk", "scaling", 120 / 72)
        self.addCleanup(self.destroy_window)
        # unittest's "-s source" points at a real directory, which looks like
        # a folder dropped on the executable if passed through to the GUI.
        with patch.object(app.App, "detect_encoders_async"), patch.object(app.sys, "argv", ["app.py"]):
            self.ui = app.App(self.root)
        self.root.geometry("1225x1100+32+30")
        self.root.update()

    def destroy_window(self):
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()

    def assert_settled(self):
        self.root.update()
        ui = self.ui
        width = ui.viewport.winfo_width()
        height = max(ui.viewport.winfo_height(), ui.box.winfo_reqheight())
        self.assertEqual((ui.box.winfo_width(), ui.box.winfo_height()), (width, height))
        self.assertEqual(ui.viewport.cget("scrollregion"), f"0 0 {width} {height}")
        self.assertIsNone(ui._resize_after_id)
        self.assertTrue(ui.open_button.winfo_ismapped())
        self.assertEqual(bool(ui.advanced_border.winfo_ismapped()), ui.advanced_expanded)
        if ui.advanced_expanded:
            for slider in (ui.gamma_scale, ui.base_scale, ui.peak_scale):
                self.assertTrue(slider.winfo_ismapped())
                self.assertGreater(slider.winfo_width(), 40)

    def test_drawer_scrollbar_and_manual_resize(self):
        ui = self.ui
        ui.toggle_advanced_panel(True)
        self.assert_settled()
        for height in (1100, 1050, 1100, 1050):
            self.root.geometry(f"1225x{height}")
            self.assert_settled()
            # The scrollbar takes 15 px on the original 125% Windows setup.
            # Its appearance must not take 1225px across a font-size threshold.
            self.assertEqual(ui._applied_scale, 1.0)
        before = self.root.geometry()
        ui.toggle_advanced_panel(False)
        self.assert_settled()
        self.assertEqual(self.root.geometry(), before)

    def test_resize_while_measuring_is_not_lost(self):
        ui = self.ui
        ui.toggle_advanced_panel(True)
        self.assert_settled()
        self.root.after_idle(lambda: self.root.geometry("1100x800"))
        ui.sync_layout()
        self.assert_settled()
        self.assertEqual(self.root.winfo_width(), 1100)

    @unittest.skipUnless(os.name == "nt", "Windows window placement")
    def test_zoomed_and_normal_fullscreen_round_trips(self):
        ui = self.ui
        ui.toggle_advanced_panel(True)
        self.assert_settled()
        normal = self.root.geometry()
        ui.curve_gamma.set(2.15)
        for state in ("normal", "zoomed"):
            self.root.state(state)
            self.assert_settled()
            original = self.root.winfo_width(), self.root.winfo_height()
            ui.toggle_fullscreen()
            self.assert_settled()
            ui.exit_fullscreen()
            self.assert_settled()
            self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), original)
            self.assertEqual(self.root.state(), state)
            self.assertEqual(ui.curve_gamma.get(), 2.15)
            self.assertEqual(ui._drop_hwnd, app.ctypes.windll.user32.GetParent(self.root.winfo_id()))
        self.root.state("normal")
        self.assert_settled()
        self.assertEqual(self.root.geometry(), normal)


class DesktopFlowTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0)
        self.root.tk.call("tk", "scaling", 96 / 72)
        self.addCleanup(self.root.destroy)
        with patch.object(app.App, "detect_encoders_async"), patch.object(app.App, "_install_win32_drop_target"):
            self.ui = app.App(self.root)
        self.root.update_idletasks()
        for pending in self.root.tk.call("after", "info"):
            self.root.after_cancel(pending)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.root, "after"))
        stack.enter_context(patch.object(app, "trigger_power_action", side_effect=AssertionError("Unexpected power action")))
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.source = self.folder / "in.mp4"
        self.source.touch()
        self.ui.input.set(str(self.source))
        self.ui.output.set(str(self.folder / "out.mp4"))

    def select_style(self, key):
        self.ui.hdr_style.set(next(k for k, v in app.STYLE_LABELS.items() if v == key))
        self.ui._on_style_selected()

    def test_vulkan_path_follows_the_running_job(self):
        ui = self.ui
        ui.encoder.set(next(k for k, v in app.ENCODER_LABELS.items() if v == "vulkan"))
        self.assertNotIn("零拷贝", ui.encoder.get())
        self.select_style("adaptive")
        self.assertIn("NVIDIA", ui.encoding_note.get())
        ui._begin_run_state(True, False)
        for index, zero_copy in enumerate((True, False), 1):
            ui.queue.put(dict(stage="queue_task_start", task_id=str(index), index=index, total_count=2,
                              name="test.mp4"))
            plan = dict(encoder="vulkan", hdr_style="adaptive", gpu_filter=True, adaptive_gpu=True,
                        vulkan_hwdec=zero_copy, vulkan_zero_copy=zero_copy)
            ui.queue.put(dict(stage="encoding", plan=plan, message="start"))
            ui.queue.put(dict(stage="encoding", seconds=1, total=10, percent=10, message="tick"))
            ui.poll()
            self.assertIn(f"[队列 {index}/2]", ui.status.get())
            self.assertIn("GPU 自适应高光", ui.status.get())
            self.assertEqual("零拷贝" in ui.status.get(), zero_copy)
            self.assertEqual("软件解码" in ui.status.get(), not zero_copy)
            self.assertIn("1.0 / 10.0", ui.detail.get())
        ui.queue.put(dict(stage="verifying", percent=99, message="正在检查文件"))
        ui.poll()
        self.assertIn("正在检查文件", ui.status.get())

    def test_power_requires_a_successful_batch(self):
        with patch.object(self.ui, "_maybe_schedule_power_action") as schedule:
            for success, failures, stopped in ((1, 1, False), (0, 1, False), (1, 0, True), (2, 0, False)):
                self.ui._begin_run_state(True, False)
                self.ui.queue.put(dict(stage="queue_finished", succeeded=success, failed=failures,
                                       stopped_by_user=stopped))
                self.ui.poll()
                self.assertEqual(schedule.called, success == 2)
                schedule.reset_mock()

    def test_rtx_partial_button_follows_the_active_task(self):
        self.ui._begin_run_state(True, False)
        with patch.object(app, "inspect_input", return_value={"kind": "sdr"}):
            for style in ("balanced", "rtx_hdr", "adaptive"):
                self.ui._prepare_opts_for_source(app.Options("in.mp4", "out.mp4", hdr_style=style))
                self.ui.poll()
                self.assertEqual(self.ui.save_partial_button.instate(["disabled"]), style == "rtx_hdr")
                if style == "rtx_hdr":
                    self.ui.stop_and_keep()
                    self.assertFalse(self.ui.keep_partial.is_set())

    def test_queue_preserves_custom_directory_and_uses_report_path(self):
        target = self.folder / "exports" / "chosen.mp4"
        target.parent.mkdir()
        target.touch()
        self.ui.output.set(str(target))
        self.ui.add_to_queue()
        task = self.ui.task_queue[0]
        self.assertEqual(Path(task.output), target.with_name("chosen_2.mp4"))
        self.assertEqual(Path(self.ui.output.get()), target.with_name("chosen_3.mp4"))
        self.ui.add_to_queue()
        self.assertEqual(Path(self.ui.output.get()), target.with_name("chosen_4.mp4"))
        report = self.folder / "exports" / "chosen_2_3.hdr.json"
        report.touch()
        self.ui.queue.put(dict(stage="queue_task_done", task_id=task.task_id,
                               result={"output": task.output, "report_path": str(report)}))
        self.ui.poll()
        self.assertEqual(task.report_path, str(report))
        with patch.object(app.os, "startfile", create=True) as opened:
            self.ui.report_button.invoke()
            opened.assert_called_once_with(str(report))

    def test_missing_report_and_manual_source_change(self):
        ui = self.ui
        ui._remember_output({"output": "previous.mp4", "report_path": "previous.hdr.json"})
        ui.queue.put(dict(stage="finished", result={"output": "new.mp4", "report_warning": "record error"}))
        ui.poll()
        self.assertIn("record error", ui.detail.get())
        self.assertTrue(ui.report_button.instate(["disabled"]))
        ui.input_kind = "hdr10"
        ui.tracks_source_path = ui.input.get()
        ui.set_busy(False)
        self.assertTrue(ui.style_combo.instate(["disabled"]))
        ui.input.set(str(self.folder / "new_sdr.mp4"))
        self.assertIsNone(ui.tracks_source_path)
        self.assertTrue(ui.style_combo.instate(["readonly", "!disabled"]))

    def test_preview_export_and_queue_settings_are_separate(self):
        ui = self.ui
        self.assertEqual(app.STYLE_LABELS[ui.hdr_style.get()], "balanced")
        self.assertFalse(ui.denoise.get() or ui.deband.get())
        self.select_style("adaptive")
        ui.toggle_advanced_panel(force=True)
        ui._on_gamma_slider(2.15)
        ui._on_base_slider(225)
        ui._on_peak_slider(900)
        ui.denoise_check.invoke()
        self.assertFalse(ui._collect_current_config()["deband"])
        ui.deband_check.invoke()
        ui.add_to_queue()
        ui._append_files_to_queue([self.source])
        captured = []

        def fake_convert(opts, *_):
            captured.append(opts)
            return {"output": opts.output}

        # Run the real worker bodies synchronously and let the real GUI consume their messages.
        with patch.object(app, "inspect_input", return_value={"kind": "sdr"}), \
             patch.object(app, "convert", side_effect=fake_convert), \
             patch.object(app.threading.Thread, "start", app.threading.Thread.run):
            ui.start(preview=True, preview_duration=4, compare_preview=True)
            ui.poll()
            ui.start()
            ui.poll()
            self.select_style("rtx_hdr")
            self.assertFalse(ui._collect_current_config()["denoise"])
            self.assertFalse(ui._collect_current_config()["deband"])
            ui.start_queue()
            ui.poll()
        self.assertEqual([o.compare_preview for o in captured], [True, False, False, False])
        for opts in captured:
            self.assertEqual(opts.hdr_style, "adaptive")
            self.assertEqual((opts.curve_gamma, opts.curve_base_nits, opts.curve_peak_nits), (2.15, 225, 900))
            self.assertTrue(opts.denoise and opts.deband)

    def test_long_preview_name_and_comparison_eligibility(self):
        ui = self.ui
        ui.input.set("x" * 185 + ".mp4")
        ui.tracks_source_path = ui.input.get()
        ui.input_duration = 125

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        for style, quality, kind, allowed in (
            ("adaptive", "标准画质", "sdr", True),
            ("balanced", "画面无损编码", "sdr", False),
            ("rtx_hdr", "标准画质", "sdr", False),
            ("balanced", "标准画质", "hdr10", False),
        ):
            ui.input_kind = kind
            self.select_style(style)
            ui.quality.set(quality)

            def check_dialog(dlg):
                dlg.attributes("-alpha", 0)
                dlg.update()
                buttons = [item for item in descendants(dlg) if isinstance(item, ttk.Button)]
                checkboxes = [item for item in descendants(dlg) if isinstance(item, ttk.Checkbutton)]
                self.assertEqual(bool(checkboxes), allowed)
                if allowed:
                    checkboxes[0].invoke()
                start = next(b for b in buttons if b.cget("text") == "开始试转")
                self.assertGreaterEqual(start.winfo_height(), start.winfo_reqheight())
                start.invoke()

            with patch.object(tk.Toplevel, "wait_window", check_dialog), patch.object(ui, "start") as start:
                ui.open_preview_dialog()
                self.assertEqual(start.call_args.kwargs["compare_preview"], allowed)
