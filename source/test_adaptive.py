"""Check rendered pixels, the reference half of the preview, and lossless replay."""
from array import array
from pathlib import Path
import subprocess
import tempfile
import unittest

import adaptive
import hdr_core as core


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hdr-adaptive-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.src = self.directory / "source.mp4"
        self.out = self.directory / "out.mp4"
        self.params = core.resolve_curve_params("adaptive")
        self.opts = core.Options(str(self.src), str(self.out), encoder="cpu", hdr_style="adaptive")

    def ffmpeg(self, *args):
        return subprocess.check_output(
            [core.find_tool("ffmpeg"), "-v", "error", *args], cwd=self.directory,
            creationflags=core.CREATE_NO_WINDOW, timeout=60,
        )

    def render(self, gpu):
        p = dict(width=320, height=180, primaries="bt709", matrix="bt709",
                 transfer="bt709", range="limited")
        for branch in adaptive.BRANCHES:
            if gpu:
                core.write_colorimetric_shader(self.directory / core.STYLE_SHADER_NAMES[branch],
                                                branch, curve_params=self.params)
            else:
                core._write_colorimetric_lut(self.directory / core.STYLE_LUT_NAMES[branch],
                                              branch, curve_params=self.params)
        vf = core._sdr_filters(self.opts, p, 320, 180, gpu=gpu)
        pattern = ("color=black:s=320x180:r=1:d=3,"
                   "drawbox=x=154:y=84:w=12:h=12:c=white:t=fill:enable='eq(n,0)',"
                   "drawbox=x=80:y=52:w=160:h=76:c=white:t=fill:enable='eq(n,1)',"
                   "drawbox=x=0:y=0:w=iw:h=ih:c=white:t=fill:enable='eq(n,2)'")
        pixels = self.ffmpeg("-f", "lavfi", "-i", pattern, "-vf", vf, "-pix_fmt",
                             "yuv420p10le", "-f", "rawvideo", "-")
        codes = array("H", pixels)
        frame = 320 * 180 * 3 // 2
        self.assertEqual(len(codes), frame * 3)
        center = 90 * 320 + 160
        spot, panel, field = [codes[i * frame + center] for i in range(3)]
        self.assertAlmostEqual(codes[0], 64, delta=1)
        self.assertGreater(core.pq_decode((spot - 64) / 876), 900)
        self.assertLess(core.pq_decode((field - 64) / 876), 380)
        self.assertLess(abs(codes[frame + 90 * 320 + 80] - panel), 10)
        self.assertGreater(panel, field)
        return spot, panel, field

    def test_adaptation_and_black_level(self):
        expected = self.render(False)
        if core.detect_gpu_filter().get("libplacebo_shader"):
            for a, b in zip(expected, self.render(True)):
                self.assertAlmostEqual(a, b, delta=3)

    def test_shadows_skin_and_neutral_ramp(self):
        for branch in adaptive.BRANCHES:
            def level(y, rgb):
                return adaptive.target_nits(y, *rgb, self.params, branch)

            ramp = [level(i / 1000, (0.5, 0.5, 0.5)) for i in range(1001)]
            self.assertEqual(ramp[0], 0)
            self.assertTrue(all(a < b for a, b in zip(ramp, ramp[1:])))
            self.assertGreater(ramp[20], 235 * 0.02)
            skin = (0.98, 0.88, 0.82)
            self.assertLess(level(0.8, skin), ramp[800])
            self.assertLess(level(0.81, skin) - level(0.79, skin), ramp[810] - ramp[790])

    def test_hdr_comparison_has_two_synchronized_pq_halves(self):
        self.ffmpeg("-f", "lavfi", "-i", "color=white:s=640x360:r=24:d=1",
                    "-color_trc", "bt709", "-colorspace", "bt709", "-color_primaries", "bt709",
                    "-c:v", "libx264", str(self.src))
        self.opts.compare_preview = True
        with self.assertRaises(core.ConversionError):
            core.convert(self.opts)
        self.opts.duration = 0.5
        self.opts.start = 0.25
        self.opts.quality = "lossless"
        with self.assertRaises(core.ConversionError):
            core.convert(self.opts)
        self.opts.quality = "fine"
        result = core.convert(self.opts)
        self.assertTrue(all(result["validation"]["checks"].values()))
        self.assertEqual((result["plan"]["width"], result["plan"]["height"]), (640, 180))
        raw = self.ffmpeg("-i", str(self.out), "-pix_fmt", "yuv420p10le", "-f", "rawvideo", "-")
        self.assertEqual(len(raw), 640 * 180 * 3 * 12)
        codes = array("H", raw)
        for i in range(12):
            pos = i * 640 * 180 * 3 // 2 + 90 * 640
            left, right = [core.pq_decode((codes[pos + x] - 64) / 876) for x in (160, 480)]
            self.assertAlmostEqual(left, 240, delta=10)
            self.assertAlmostEqual(right, 342, delta=15)

    def test_filter_switches_and_lossless_reference(self):
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x180:d=0.5:r=24", "-c:v", "libx264",
                    "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", str(self.src))
        self.opts.quality = "lossless"
        self.opts.denoise = self.opts.deband = True
        result = core.convert(self.opts)
        self.assertEqual(result["validation"]["lossless_pixels"]["frames_compared"], 12)
        self.assertTrue(result["validation"]["lossless_pixels"]["all_frames_equal"])

    def test_rgb_input_with_cleanup_and_comparison(self):
        self.ffmpeg("-f", "lavfi", "-i", "testsrc=s=320x180:d=0.5:r=24",
                    "-c:v", "libx264rgb", "-pix_fmt", "bgr24", str(self.src))
        self.opts.denoise = self.opts.deband = self.opts.compare_preview = True
        self.opts.duration = 0.25
        result = core.convert(self.opts)
        self.assertEqual(result["plan"]["source"]["matrix"], "gbr")
        self.assertTrue(all(result["validation"]["checks"].values()))
