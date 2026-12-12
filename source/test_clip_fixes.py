"""Real media regression tests for HDR10 clipping, stream selection and muxing."""
import tempfile
from pathlib import Path
import unittest

import hdr_core as core
import test_conversion


class ClipTests(unittest.TestCase):
    @classmethod
    def ffmpeg(cls, *args):
        result = core.capture([core.find_tool("ffmpeg"), "-nostdin", "-v", "error", *map(str, args)])
        if result.returncode:
            raise RuntimeError(result.stderr)

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="hdr-clip-tests-")
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cue = cls.folder / "crossing.srt"
        cue.write_text("1\n00:00:01,000 --> 00:00:08,000\nHello\n", encoding="utf-8")
        cls.mp4 = cls.folder / "long-gop.mp4"
        cls.mkv = cls.folder / "long-gop.mkv"
        params = ("log-level=error:pools=2:frame-threads=1:repeat-headers=1:scenecut=0:"
                  "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited:"
                  f"master-display={core.MASTERING_DISPLAY}:max-cll=1000,250")
        cls.ffmpeg("-f", "lavfi", "-i", "testsrc2=s=256x144:r=24:d=9",
                   "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=9",
                   "-i", cue, "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
                   "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                   "-g", "144", "-x265-params", params, "-tag:v", "hvc1",
                   "-c:a", "aac", "-c:s", "mov_text", cls.mp4)
        cls.ffmpeg("-i", cls.mp4, "-map", "0", "-c:v", "copy", "-c:a", "copy", "-c:s", "srt", cls.mkv)

    def test_hdr_clip_is_frame_exact_and_audio_starts_with_video(self):
        for source in (self.mp4, self.mkv):
            with self.subTest(container=source.suffix):
                dest = self.folder / ("precise" + source.suffix)
                result = core.convert(core.Options(str(source), str(dest), copy_hdr_video=True,
                                                   start=3.5, duration=2, audio_effect="surround"))
                validation = result["validation"]
                self.assertTrue(result["plan"]["exact_hdr_clip"])
                self.assertEqual(validation["lossless_pixels"]["frames_compared"], 48)
                self.assertAlmostEqual(validation["video_duration_seconds"], 2, delta=.05)
                self.assertAlmostEqual(float(validation["format"]["duration"]), 2, delta=.06)
                info = core.probe(dest)
                self.assertAlmostEqual(float(core._audio_streams(info)[0]["start_time"]), 0, delta=.05)
                self.assertEqual(len(core._subtitle_streams(info)), 1)

    def test_mp4_edit_list_and_rotation(self):
        preroll = self.folder / "preroll.mp4"
        self.ffmpeg("-ss", "3.5", "-i", self.mp4, "-t", "2", "-map", "0:v",
                    "-c:v", "copy", "-tag:v", "hvc1", preroll)
        checks = core._hdr_probe_checks(preroll)[0]
        self.assertTrue(checks["mastering_metadata"] and checks["content_light_metadata"])
        rotated = self.folder / "rotated.mp4"
        self.ffmpeg("-display_rotation:v:0", "90", "-i", self.mp4, "-map", "0:v", "-c:v", "copy", rotated)
        dest = self.folder / "upright.mp4"
        report = core.convert(core.Options(str(rotated), str(dest), copy_hdr_video=True, start=2.5, duration=1))
        v = report["validation"]["stream"]
        self.assertEqual((v["width"], v["height"]), (144, 256))
        self.assertTrue(report["validation"]["lossless_pixels"]["all_frames_equal"])

    def test_full_copy_mkv_subtitles_and_missing_tracks(self):
        dest = self.folder / "full.mkv"
        report = core.convert(core.Options(str(self.mp4), str(dest), copy_hdr_video=True))
        self.assertEqual(report["video_codec"], "copy")
        info = core.probe(dest)
        self.assertEqual(core._subtitle_streams(info)[0]["codec_name"], "subrip")
        self.assertEqual(len(core._audio_streams(info)), 2)
        dropped = self.folder / "missing.mkv"
        self.ffmpeg("-i", dest, "-map", "0:v", "-map", "0:a:0", "-c", "copy", dropped)
        with self.assertRaisesRegex(core.ConversionError, "音轨数量.*字幕数量"):
            core.validate_export(dropped, report["plan"])

    def test_copy_without_static_metadata(self):
        bare = self.folder / "no-static.mp4"
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=s=256x144:r=24:d=1",
                    "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                    "-x265-params", "pools=2:log-level=error:colorprim=bt2020:transfer=smpte2084:"
                    "colormatrix=bt2020nc:range=limited:hdr10=0:cll=0", "-tag:v", "hvc1", bare)
        dest = self.folder / "no-static-out.mp4"
        report = core.convert(core.Options(str(bare), str(dest), copy_hdr_video=True))
        self.assertFalse(report["plan"]["require_mastering_metadata"])
        self.assertFalse(report["plan"]["require_content_light_metadata"])
        self.assertTrue(report["validation"]["checks"]["PQ"])
        with self.assertRaisesRegex(core.ConversionError, "mastering_metadata"):
            core.validate_export(dest, {**report["plan"], "require_mastering_metadata": True})

    def test_delayed_audio_uses_interval_intersection(self):
        source = self.folder / "delayed.mp4"
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=s=256x144:r=24:d=9",
                    "-itsoffset", "5", "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=4",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", source)
        for start, count in ((0, 0), (5.5, 1)):
            with self.subTest(start=start):
                dest = self.folder / f"audio-{start}.mp4"
                report = core.convert(core.Options(str(source), str(dest), encoder="cpu", quality="fast",
                                                   start=start, duration=2))
                self.assertEqual(report["plan"]["expected_audio_count"], count)
                self.assertEqual(len(core._audio_streams(core.probe(dest))), count)
                self.assertTrue(report["validation"]["checks"]["audio_count"])

    def test_dolby_vision_clip_uses_hdr10_base_layer(self):
        fixtures = test_conversion.ConversionTests()
        fixtures.dir = self.folder
        source = fixtures.make_dolby_vision_source("8.1", name="dv.mp4")
        dest = self.folder / "dv-clip.mp4"
        report = core.convert(core.Options(str(source), str(dest), start=.08, duration=.2))
        self.assertEqual(report["plan"]["video_operation"], "dv_strip")
        self.assertTrue(report["validation"]["checks"]["no_dovi"])
        self.assertEqual(report["validation"]["lossless_pixels"]["frames_compared"], 5)
