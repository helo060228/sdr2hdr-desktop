"""Regression checks for HDR signalling, external engine output and reports."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import hdr_core as core


class MetadataTests(unittest.TestCase):
    def test_report_collision_and_write_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "电影.mp4"
            previous = output.with_suffix(".hdr.json")
            previous.write_text("old report", encoding="utf-8")
            for index, video in enumerate((output, output.with_suffix(".mkv")), 2):
                result = {"output": str(video)}
                core._save_conversion_report(video, result)
                report = Path(result["report_path"])
                self.assertEqual(report.name, f"电影_{index}.hdr.json")
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")), result)
            self.assertEqual(previous.read_text(encoding="utf-8"), "old report")

            failed = {}
            with patch.object(core.json, "dump", side_effect=OSError("disk full")):
                core._save_conversion_report(output, failed)
            self.assertIsNone(failed["report_path"])
            self.assertIn("disk full", failed["report_warning"])
            self.assertFalse(output.with_name("电影_4.hdr.json").exists())

    def test_unmeasured_maxfall_and_custom_algorithm(self):
        for style in ("balanced", "natural"):
            params = core.resolve_curve_params(style, gamma=2.15, base_nits=215, peak_nits=750)
            self.assertEqual(params["content_light"], "750,0")
            description = core._curve_algorithm_description(params)
            for value in ("2.15", "215", "750"):
                self.assertIn(value, description)
        self.assertEqual(core._dv_static_metadata(None)[1], "1000,0")

    def test_vulkan_software_decode_is_not_end_to_end_zero_copy(self):
        info = {"streams": [dict(index=0, codec_type="video", codec_name="h264", width=640,
                                 height=360, pix_fmt="yuv444p", color_range="tv", color_space="bt709",
                                 color_transfer="bt709", color_primaries="bt709")]}
        opts = core.Options("in.mp4", "out.mp4", encoder="vulkan")
        command, plan = core.build_command(
            opts, info, Path(opts.output), detected_encoders={"vulkan": {"available": True}},
            gpu_filter_caps={"libplacebo_shader": True, "vulkan_hwdec": True},
        )
        self.assertNotIn("-hwaccel", command)
        self.assertTrue(plan["gpu_filter"])
        self.assertFalse(plan["vulkan_zero_copy"])

    def test_rtx_sdr_passthrough_rejected_before_remux(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "sdr.mp4"
            output = Path(folder) / "hdr.mp4"
            encoded = core.capture([
                core.find_tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                "color=c=white:s=256x144:r=25:d=0.12", "-c:v", "libx265", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p10le", "-x265-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
                "-colorspace", "bt709", "-color_range", "tv", str(source),
            ])
            self.assertEqual(encoded.returncode, 0, encoded.stderr)

            def passthrough(opts, exe, src, dst, **kwargs):
                return [sys.executable, "-c", "import shutil, sys; shutil.copyfile(*sys.argv[1:])", src, dst]

            engine = {"available": True, "exe_path": str(Path(folder) / "engine.exe")}
            with patch.object(core, "detect_rtx_hdr_engine", return_value=engine), \
                    patch.object(core, "build_rtx_hdr_command", side_effect=passthrough):
                with self.assertRaisesRegex(core.ConversionError, "color_transfer=bt709"):
                    core.convert(core.Options(str(source), str(output), hdr_style="rtx_hdr"))
            self.assertFalse(output.exists())
            self.assertFalse(output.with_suffix(".hdr.json").exists())
