"""Tests for read_post.py. Unit tests need only Python; the end-to-end test needs ffmpeg."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "social-post-reader" / "scripts" / "read_post.py"
spec = importlib.util.spec_from_file_location("read_post", SCRIPT)
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)


class Helpers(unittest.TestCase):
    def test_clean_vtt_removes_timestamps_tags_and_rolling_duplicates(self):
        vtt = ("WEBVTT\nKind: captions\nLanguage: en\n\n"
               "00:00:01.000 --> 00:00:02.000\nhello <c>there</c>\n\n"
               "00:00:02.000 --> 00:00:03.000\nhello there\n\n"
               "00:00:03.000 --> 00:00:04.000\nnice to meet you\n")
        with tempfile.NamedTemporaryFile("w", suffix=".vtt", delete=False) as f:
            f.write(vtt)
        try:
            self.assertEqual(rp.clean_vtt(f.name), "hello there nice to meet you")
        finally:
            os.unlink(f.name)

    def test_explain_error_classifies_common_blocks(self):
        self.assertIn("blocks this computer's network", rp.explain_error("Your IP address is blocked from accessing this post"))
        self.assertIn("logged-in account", rp.explain_error("Sign in to confirm you're not a bot"))
        self.assertIn("rate-limiting", rp.explain_error("HTTP Error 429: Too Many Requests"))
        self.assertIn("normal web page", rp.explain_error("ERROR: Unsupported URL: https://example.com"))

    def test_fmt_ts(self):
        self.assertEqual(rp.fmt_ts(5), "0:05")
        self.assertEqual(rp.fmt_ts(75), "1:15")
        self.assertEqual(rp.fmt_ts(3725), "1:02:05")

    def test_page_parser_reads_meta_text_and_embeds(self):
        p = rp.PageParser()
        p.feed('<html><head><title>Post</title><meta property="og:description" content="A caption">'
               '<script>var x=1</script></head><body><p>Visible text</p>'
               '<iframe src="https://www.youtube.com/embed/abc123"></iframe></body></html>')
        self.assertEqual(p.title, "Post")
        self.assertEqual(p.meta.get("og:description"), "A caption")
        self.assertIn("Visible text", "".join(p.text))
        self.assertNotIn("var x", "".join(p.text))
        self.assertIn("https://www.youtube.com/embed/abc123", p.media)


@unittest.skipIf(os.environ.get("SKIP_E2E") or not shutil.which("ffmpeg"), "needs ffmpeg (set SKIP_E2E=1 to skip)")
class EndToEnd(unittest.TestCase):
    def test_local_video_gives_report_and_frames(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d, "clip.mp4")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=6",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                            "-vf", "drawtext=text='Test Card':fontcolor=white:fontsize=48:x=(w-tw)/2:y=(h-th)/2",
                            "-shortest", str(video)], check=True)
            out = Path(d, "out")
            r = subprocess.run([sys.executable, str(SCRIPT), str(video), "--out", str(out), "--model", "tiny"],
                               capture_output=True, text=True, timeout=900)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            report = (out / "report.md").read_text()
            self.assertIn("## Media: clip.mp4 (video", report)
            self.assertIn("Frames to look at", report)
            self.assertTrue(list(out.glob("frames/clip/sheet_*.jpg")), "no contact sheets made")
            self.assertTrue(r.stdout.strip().endswith(str(out / "report.md")))


if __name__ == "__main__":
    unittest.main()
