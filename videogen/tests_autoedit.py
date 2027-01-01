"""Tests สำหรับ Auto-edit: ตรวจ schema แผนตัดต่อ, LLM planner (mock), ffmpeg render (ใช้ ffmpeg จริง), API + worker

รัน: python manage.py test videogen  (เทสต์อัปโหลด/รวมคลิปอยู่ใน tests.py)
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
from unittest import mock, skipUnless

from django.core.files import File
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User

from . import editplan, media, sfx, textfx, worker
from .models import EditPlan, Scene, SoundEffect, VideoProject


def _plan(*segments, subs=None, music=None):
    p = {"segments": list(segments)}
    if subs is not None:
        p["subtitles"] = {"items": subs}
    if music is not None:
        p["music"] = music
    return p


class ValidatePlanTests(TestCase):
    durations = [5.0, 4.0, 6.0]

    def test_normalizes_defaults(self):
        plan = editplan.validate_plan(_plan({"clip": 1, "start": 0.5, "end": 3}, {"clip": 0}), self.durations)
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["segments"][0], {"clip": 1, "start": 0.5, "end": 3.0,
                                               "transition": {"type": "cut", "duration": 0.0}})
        # start/end ที่ไม่ระบุ = ทั้งคลิป
        self.assertEqual((plan["segments"][1]["start"], plan["segments"][1]["end"]), (0.0, 5.0))
        self.assertEqual(plan["subtitles"], {"burn": True, "position": "bottom", "font_size": 28, "items": []})
        self.assertEqual(plan["music"], {"enabled": True, "volume": 0.25, "fade_in": 1.0, "fade_out": 2.0})

    def test_first_segment_transition_forced_to_cut(self):
        plan = editplan.validate_plan(_plan({"clip": 0, "start": 0, "end": 2, "transition": {"type": "fade", "duration": 1}}),
                                      self.durations)
        self.assertEqual(plan["segments"][0]["transition"], {"type": "cut", "duration": 0.0})

    def test_transition_default_duration_and_zero_is_cut(self):
        plan = editplan.validate_plan(_plan(
            {"clip": 0}, {"clip": 1, "transition": {"type": "dissolve"}},
            {"clip": 2, "transition": {"type": "fade", "duration": 0}}), self.durations)
        self.assertEqual(plan["segments"][1]["transition"], {"type": "dissolve", "duration": 0.5})
        self.assertEqual(plan["segments"][2]["transition"], {"type": "cut", "duration": 0.0})

    def test_timeline_duration_subtracts_transitions(self):
        plan = editplan.validate_plan(_plan(
            {"clip": 0, "start": 1, "end": 5}, {"clip": 2, "start": 0, "end": 3, "transition": {"type": "fade", "duration": 1}},
            {"clip": 1, "start": 0, "end": 2}), self.durations)
        self.assertAlmostEqual(editplan.timeline_duration(plan), 4 + 3 + 2 - 1)

    def test_end_slightly_past_clip_is_clamped(self):
        plan = editplan.validate_plan(_plan({"clip": 1, "start": 0, "end": 4.03}), self.durations)
        self.assertEqual(plan["segments"][0]["end"], 4.0)

    def _errors(self, plan):
        with self.assertRaises(editplan.PlanError) as ctx:
            editplan.validate_plan(plan, self.durations)
        return " | ".join(ctx.exception.errors)

    def test_rejects_bad_structure(self):
        self.assertIn("JSON object", self._errors([]))
        self.assertIn("non-empty", self._errors({"segments": []}))
        self.assertIn("version", self._errors({"version": 2, "segments": [{"clip": 0}]}))

    def test_rejects_bad_segments(self):
        self.assertIn("clip must be an integer", self._errors(_plan({"clip": 3})))
        self.assertIn("clip must be an integer", self._errors(_plan({"clip": True})))
        self.assertIn("exceeds clip 1 duration", self._errors(_plan({"clip": 1, "start": 0, "end": 4.5})))
        self.assertIn("shorter than", self._errors(_plan({"clip": 0, "start": 2, "end": 2.1})))
        self.assertIn("start must be >= 0", self._errors(_plan({"clip": 0, "start": -1, "end": 2})))
        self.assertIn("numbers", self._errors(_plan({"clip": 0, "start": "0", "end": 2})))
        self.assertIn("transition.type", self._errors(_plan({"clip": 0}, {"clip": 1, "transition": {"type": "spin"}})))

    def test_rejects_transition_longer_than_neighbours(self):
        err = self._errors(_plan({"clip": 0, "start": 0, "end": 1},
                                 {"clip": 1, "transition": {"type": "fade", "duration": 1.5}}))
        self.assertIn("too long", err)

    def test_collects_all_errors(self):
        with self.assertRaises(editplan.PlanError) as ctx:
            editplan.validate_plan(_plan({"clip": 9}, {"clip": 0, "end": 99}), self.durations)
        self.assertEqual(len(ctx.exception.errors), 2)

    def test_subtitles(self):
        plan = editplan.validate_plan(_plan({"clip": 0}, subs=[
            {"start": 0, "end": 2, "text": "  สวัสดี\nครับ "}, {"start": 2, "end": 99, "text": "end"}]), self.durations)
        self.assertEqual(plan["subtitles"]["items"], [{"start": 0.0, "end": 2.0, "text": "สวัสดี ครับ"},
                                                      {"start": 2.0, "end": 5.0, "text": "end"}])  # ตัดที่ท้ายวิดีโอ
        # LLM ส่งมาเป็น array ตรง ๆ ก็รับ
        plan = editplan.validate_plan({"segments": [{"clip": 0}], "subtitles": [{"start": 0, "end": 1, "text": "x"}]},
                                      self.durations)
        self.assertEqual(len(plan["subtitles"]["items"]), 1)

    def test_rejects_bad_subtitles(self):
        self.assertIn("overlap", self._errors(_plan({"clip": 0}, subs=[{"start": 0, "end": 2, "text": "a"},
                                                                      {"start": 1, "end": 3, "text": "b"}])))
        self.assertIn("after the video ends", self._errors(_plan({"clip": 0}, subs=[{"start": 6, "end": 7, "text": "a"}])))
        self.assertIn("empty", self._errors(_plan({"clip": 0}, subs=[{"start": 0, "end": 1, "text": "  "}])))
        self.assertIn("longer than", self._errors(_plan({"clip": 0}, subs=[{"start": 0, "end": 1, "text": "x" * 201}])))
        self.assertIn("position", self._errors({"segments": [{"clip": 0}], "subtitles": {"position": "middle"}}))

    def test_rejects_bad_music(self):
        self.assertIn("volume", self._errors(_plan({"clip": 0}, music={"volume": 2})))
        self.assertIn("fade", self._errors(_plan({"clip": 0}, music={"fade_in": -1})))

    def test_default_plan(self):
        plan = editplan.default_plan([3.0, 4.0], 0.4)
        self.assertEqual([(s["clip"], s["start"], s["end"]) for s in plan["segments"]], [(0, 0.0, 3.0), (1, 0.0, 4.0)])
        self.assertEqual(plan["music"]["volume"], 0.4)


class PlanEditTests(TestCase):
    clips = [{"duration": 5.0, "description": "a cat wakes up", "narration": "ตื่นแล้ว"},
             {"duration": 4.0, "description": "the cat eats"}]
    good = {"segments": [{"clip": 1, "start": 0, "end": 3}, {"clip": 0, "start": 1, "end": 5,
                                                              "transition": {"type": "fade", "duration": 0.5}}],
            "subtitles": {"items": [{"start": 0, "end": 2, "text": "หิวแล้ว"}]}, "music": {"volume": 0.3}}

    @mock.patch("videogen.editplan.client._chat_json")
    def test_returns_validated_plan(self, chat):
        chat.return_value = self.good
        plan = editplan.plan_edit("k", "m", self.clips, "ตัดให้กระชับ", target_duration=6, has_music=True,
                                  style_block="Fast cuts, no fades.")
        self.assertEqual(plan["segments"][1]["transition"]["type"], "fade")
        self.assertTrue(plan["music"]["enabled"])
        api_key, model, system, user = chat.call_args.args
        self.assertEqual((api_key, model), ("k", "m"))
        self.assertIn('"segments"', system)  # schema อยู่ใน system prompt
        self.assertIn("Fast cuts, no fades.", system)
        self.assertIn("clip 0: duration 5.00s; shows: a cat wakes up; narration: \"ตื่นแล้ว\"", user)
        self.assertIn("Target output duration: about 6s", user)
        self.assertIn("ตัดให้กระชับ", user)

    @mock.patch("videogen.editplan.client._chat_json")
    def test_music_disabled_without_track(self, chat):
        chat.return_value = self.good
        self.assertFalse(editplan.plan_edit("k", "m", self.clips)["music"]["enabled"])

    @mock.patch("videogen.editplan.client._chat_json")
    def test_retries_with_validator_errors(self, chat):
        chat.side_effect = [{"segments": [{"clip": 7}]}, self.good]
        plan = editplan.plan_edit("k", "m", self.clips)
        self.assertEqual(len(plan["segments"]), 2)
        retry_prompt = chat.call_args_list[1].args[3]
        self.assertIn("previous plan was rejected", retry_prompt)
        self.assertIn("segments[0].clip must be an integer 0..1", retry_prompt)

    @mock.patch("videogen.editplan.client._chat_json")
    def test_gives_up_after_attempts(self, chat):
        chat.return_value = {"segments": []}
        with self.assertRaises(editplan.PlanError):
            editplan.plan_edit("k", "m", self.clips, attempts=2)
        self.assertEqual(chat.call_count, 2)

    def test_requires_clips(self):
        with self.assertRaises(ValueError):
            editplan.plan_edit("k", "m", [])


class OnScreenTextTests(TestCase):
    clips = [{"duration": 6.0, "description": "bottle"}]

    def _texts(self, *items, **extra):
        return editplan.validate_plan(_plan({"clip": 0}) | {"texts": {"items": list(items), **extra}}, [6.0])["texts"]

    def test_defaults_and_old_plans(self):
        self.assertEqual(editplan.validate_plan(_plan({"clip": 0}), [6.0])["texts"],
                         {"accent": editplan.DEFAULT_ACCENT, "items": []})
        t = self._texts({"start": 1, "end": 99, "text": " a  b \n\n c "}, accent="#ABCDEF")
        self.assertEqual(t["accent"], "#abcdef")
        self.assertEqual(t["items"], [{"start": 1, "end": 6, "text": "a b\nc", "style": "tag", "position": "bottom-left",
                                       "animation": "fade", "sfx": None, "point": None}])

    def test_rejects_bad_values(self):
        ok = {"start": 0, "end": 2, "text": "x"}
        for bad, msg in (({"style": "neon"}, ".style"), ({"position": ["top"]}, ".position"), ({"animation": "spin"}, ".animation"),
                         ({"start": 7, "end": 9}, "within the video"), ({"end": 0.1}, "at least"), ({"text": "\n"}, "empty"),
                         ({"text": "a\nb\nc\nd"}, "lines"), ({"point": 0}, ".point")):
            with self.assertRaises(editplan.PlanError) as cm:
                self._texts({**ok, **bad})
            self.assertIn(msg, cm.exception.errors[0])
        with self.assertRaises(editplan.PlanError):
            self._texts(ok, accent="red")
        with self.assertRaises(editplan.PlanError):
            self._texts(*[ok] * (editplan.MAX_TEXT_STACK + 1))

    def test_split_selling_points(self):
        self.assertEqual(editplan.split_selling_points("1. ไม่เหนียว\n\n- พกง่าย\n• 100 ml\n1.5 ลิตร"),
                         ["ไม่เหนียว", "พกง่าย", "100 ml", "1.5 ลิตร"])

    @mock.patch("videogen.editplan.client._chat_json")
    def test_ai_points_must_cite_the_users_list(self, chat):
        def plan(point):
            return _plan({"clip": 0}) | {"texts": {"items": [{"start": 0, "end": 2, "text": "x", "style": "point", "point": point}]}}
        chat.side_effect = [plan(None), plan(3), plan(2)]
        got = editplan.plan_edit("k", "m", self.clips, attempts=3, selling_points=["ไม่เหนียว", "พกง่าย"])
        self.assertEqual(got["texts"]["items"][0]["point"], 2)
        self.assertIn("2. พกง่าย", chat.call_args_list[0].args[3])
        self.assertIn("texts.items[0].point", chat.call_args_list[1].args[3])

    def test_ass_escapes_user_text(self):
        t = self._texts({"start": 0, "end": 2, "text": r"{\fs900}a\Nb", "animation": "none"})
        line = textfx.build_ass(t, 1080, 1920).strip().splitlines()[-1]
        self.assertTrue(line.endswith("\\{\\\u2060fs900\\}a\\\u2060Nb"), line)

    def test_long_thai_text_shrinks_and_stack_does_not_overlap(self):
        _, normal = textfx.fit("สั้น", 100, 900)
        lines, small = textfx.fit("ข้อความภาษาไทยยาวมากไม่มีช่องว่างเลย", 100, 900)
        self.assertEqual(normal, 100)
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(textfx._width(lines[0]) * small * textfx.CHAR_W, 910)
        self.assertEqual(textfx.fit("aaaaaaaaaaaa bbbbbbbbbbbb", 100, 900)[0], ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        for rows in (["top"] * 3, ["bottom"] * 3, ["center"] * 4, ["center", "center-left", "center", "bottom"]):
            items = [{"position": row, "start": i, "end": 6, "h": 100} for i, row in enumerate(rows)]
            textfx._place(items, 1600, 900)
            self.assertTrue(all(0 <= i["y"] <= 800 for i in items), items)
            ys = sorted(i["y"] for i in items)
            self.assertTrue(all(b - a >= 100 for a, b in zip(ys, ys[1:])), ys)

    def test_crowded_moment_does_not_move_texts_shown_at_other_times(self):
        hook = {"position": "top", "start": 0, "end": 3, "h": 200}
        crowd = [{"position": "center", "start": 3, "end": 6, "h": 180} for _ in range(4)]
        textfx._place([hook, *crowd], 1600, 900)
        self.assertEqual(hook["y"], textfx.ANCHOR_WIDE["top"] * 900)
        self.assertLessEqual(max(i["y"] + i["h"] for i in crowd), 900)


class SfxPlanTests(TestCase):
    def _plan(self, **extra):
        return editplan.validate_plan(_plan({"clip": 0}) | extra, [6.0])

    def test_defaults_and_merged_events(self):
        self.assertEqual(self._plan()["sfx"], {"volume": 0.6, "items": []})
        plan = self._plan(texts=[{"start": 2, "end": 4, "text": "x", "sfx": "pop"}, {"start": 0, "end": 4, "text": "y", "sfx": "none"}],
                          sfx={"volume": 0.3, "items": [{"time": 3, "sound": "user:12"}, {"time": 1, "sound": "spray"}]})
        self.assertEqual(editplan.sound_events(plan), [(1, "spray"), (2, "pop"), (3, "user:12")])

    def test_rejects_bad_sounds(self):
        for extra in ({"sfx": [{"time": 1, "sound": "../../etc/passwd"}]}, {"sfx": [{"time": 1, "sound": "user:x"}]},
                      {"sfx": [{"time": 6, "sound": "pop"}]}, {"sfx": {"volume": 2}}, {"sfx": ["pop"]},
                      {"texts": [{"start": 0, "end": 2, "text": "x", "sfx": "boom"}]}):
            with self.assertRaises(editplan.PlanError):
                self._plan(**extra)

    def test_builtin_files_exist(self):
        for name in editplan.SFX_BUILTIN:
            self.assertTrue((sfx.BUILTIN_DIR / f"{name}.wav").exists(), name)

    @mock.patch("videogen.editplan.client._chat_json")
    def test_ai_can_only_use_listed_user_sounds(self, chat):
        chat.side_effect = [_plan({"clip": 0}) | {"sfx": [{"time": 0, "sound": ref}]} for ref in ("user:9", "user:3")]
        plan = editplan.plan_edit("k", "m", [{"duration": 6.0}], user_sounds={"user:3": "เปิดฝา"})
        self.assertEqual(plan["sfx"]["items"][0]["sound"], "user:3")
        self.assertIn("user:3: เปิดฝา", chat.call_args_list[0].args[3])
        self.assertIn("unknown sound user:9", chat.call_args_list[1].args[3])


def _have_ffmpeg() -> bool:
    try:
        media.ffmpeg_exe()
        return True
    except media.FFmpegMissing:
        return False


def _make_clip(path, seconds, color, audio=True, size="320x240"):
    args = [media.ffmpeg_exe(), "-hide_banner", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    args += ["-c:a", "aac", "-shortest"] if audio else []
    subprocess.run(args + [path], check=True, capture_output=True)


@skipUnless(_have_ffmpeg(), "ffmpeg not available")
class RenderPlanTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp()
        cls.a = os.path.join(cls.tmp, "a.mp4")
        cls.b = os.path.join(cls.tmp, "b.mp4")
        cls.c = os.path.join(cls.tmp, "c (silent).mp4")  # มีช่องว่าง/วงเล็บใน path
        cls.music = os.path.join(cls.tmp, "music.wav")
        _make_clip(cls.a, 3, "red")
        _make_clip(cls.b, 2, "green", size="640x360")  # คนละขนาด → ต้อง scale/pad
        _make_clip(cls.c, 2, "blue", audio=False)
        subprocess.run([media.ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=1", cls.music],
                       check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    def _render(self, plan, music=None):
        paths = [self.a, self.b, self.c]
        plan = editplan.validate_plan(plan, [media.probe(p)["duration"] for p in paths])
        out = os.path.join(self.tmp, "out.mp4")
        media.render_plan(plan, paths, out, music)
        return plan, media.probe(out), out

    def test_trims_reorders_and_transitions(self):
        plan, info, _ = self._render(_plan(
            {"clip": 2, "start": 0, "end": 1.5},
            {"clip": 0, "start": 0.5, "end": 2.5, "transition": {"type": "fade", "duration": 0.5}},
            {"clip": 1, "start": 0, "end": 2, "transition": {"type": "cut"}},
            {"clip": 0, "start": 0, "end": 1, "transition": {"type": "wipeleft", "duration": 0.4}},  # ใช้คลิปซ้ำ
            subs=[{"start": 0, "end": 1.5, "text": "Hello"}, {"start": 2, "end": 3.5, "text": "ภาษาไทย"}],
            music={"volume": 0.3, "fade_in": 0.5, "fade_out": 1}), music=self.music)
        expected = editplan.timeline_duration(plan)
        self.assertAlmostEqual(expected, 1.5 + 2 + 2 + 1 - 0.5 - 0.4)
        self.assertAlmostEqual(info["duration"], expected, delta=0.15)
        self.assertEqual((info["width"], info["height"]), (320, 240))  # ใช้ขนาดของคลิปแรกในแผน
        self.assertTrue(info["has_audio"])

    def test_on_screen_text_is_burned_in(self):
        def frame(plan):
            _, info, out = self._render(plan)
            self.assertAlmostEqual(info["duration"], 3.0, delta=0.15)
            r = subprocess.run([media.ffmpeg_exe(), "-v", "error", "-ss", "1.5", "-i", out, "-frames:v", "1", "-f", "rawvideo",
                                "-pix_fmt", "rgb24", "-"], capture_output=True, check=True)
            return r.stdout
        base = _plan({"clip": 0})
        self.assertNotEqual(frame(base), b"")
        for anim in editplan.TEXT_ANIMATIONS:
            px = frame(base | {"texts": {"accent": "#0000ff", "items": [
                {"start": 0.2, "end": 2.8, "text": "ไม่เหนียว", "style": "point", "animation": anim}]}})
            blue = sum(1 for i in range(0, len(px), 3) if px[i + 2] > 180 and px[i] < 80)
            self.assertGreater(blue, 500, anim)  # พื้นหลังจุดขายสีน้ำเงินบนคลิปสีแดง

    def test_thai_subtitles_use_bundled_font(self):
        """เครื่องที่ไม่มีฟอนต์ไทยต้องไม่ได้ซับเป็นกล่องว่าง — libass ต้องเลือก Kanit ที่มากับแอป"""
        plan = editplan.validate_plan(_plan({"clip": 0}, subs=[{"start": 0, "end": 2, "text": "ภาษาไทย"}]), [3.0])
        real, logs = media._run, []

        def run(args, **kw):
            p = real(["-loglevel", "verbose", *args], **kw)
            logs.append(p.stderr.decode("utf-8", "replace"))
            return p
        with self.settings(VIDEO_SUBTITLE_FONT=""), mock.patch.object(media, "_run", side_effect=run):
            media.render_plan(plan, [self.a], os.path.join(self.tmp, "thai.mp4"))
        picked = re.findall(r"fontselect: .*", logs[-1])
        self.assertTrue(picked, logs[-1][-800:])
        self.assertTrue(all("-> Kanit-SemiBold" in ln for ln in picked), picked)

    def test_sound_effects_play_at_their_time(self):
        plan = editplan.validate_plan(_plan({"clip": 0}) | {
            "texts": [{"start": 0.5, "end": 1.9, "text": "x", "sfx": "ding"}],
            "sfx": {"volume": 1, "items": [{"time": 1.8, "sound": "pop"}, {"time": 1.0, "sound": "user:99"}]}}, [2.0])
        paths, missing = sfx.sound_paths(plan, 0)
        self.assertEqual((set(paths), missing), ({"ding", "pop"}, {"user:99"}))
        out = os.path.join(self.tmp, "sfx.mp4")
        media.render_plan(plan, [self.c], out, sounds=paths)  # คลิปไม่มีเสียง → ที่ได้ยินคือเอฟเฟกต์ล้วน
        self.assertAlmostEqual(media.probe(out)["duration"], 2.0, delta=0.15)

        def peak(start, length):
            err = subprocess.run([media.ffmpeg_exe(), "-ss", str(start), "-t", str(length), "-i", out, "-af", "volumedetect",
                                  "-f", "null", "-"], capture_output=True).stderr.decode()
            return float(re.search(r"max_volume: (\S+) dB", err).group(1))
        self.assertLess(peak(0, 0.4), -50)
        self.assertGreater(peak(0.5, 0.2), -12)
        self.assertGreater(peak(1.8, 0.15), -12)

    def test_soft_subtitles_track(self):
        _, _, out = self._render(_plan({"clip": 0}, subs=[{"start": 0, "end": 1, "text": "soft"}]) |
                                 {"subtitles": {"burn": False, "items": [{"start": 0, "end": 1, "text": "soft"}]}})
        err = subprocess.run([media.ffmpeg_exe(), "-hide_banner", "-i", out], capture_output=True).stderr.decode()
        self.assertIn("Subtitle: mov_text", err)

    def test_stitch_still_concatenates_everything(self):
        out = os.path.join(self.tmp, "stitched.mp4")
        media.stitch([self.a, self.b, self.c], out, self.music, 0.2)
        info = media.probe(out)
        self.assertAlmostEqual(info["duration"], 7.0, delta=0.15)
        self.assertTrue(info["has_audio"])

    def test_srt_format(self):
        path = os.path.join(self.tmp, "x.srt")
        media.write_srt([{"start": 0, "end": 1.5, "text": "a"}, {"start": 3661.25, "end": 3662, "text": "b"}], path)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "1\n00:00:00,000 --> 00:00:01,500\na\n\n2\n01:01:01,250 --> 01:01:02,000\nb\n\n")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class AutoEditApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", password="pw", role=User.Role.PRO)
        prof = self.user.profile
        prof.api_key = "sk-test"
        prof.save()
        self.client.force_login(self.user)
        self.project = VideoProject.objects.create(user=self.user, mode=VideoProject.Mode.SERIES, model="m",
                                                   status=VideoProject.Status.COMPLETED, config={"language": "th"})
        self.scenes = []
        for i in range(2):
            s = Scene.objects.create(project=self.project, index=i, prompt=f"shot {i}", status=Scene.Status.COMPLETED)
            s.file.save(f"s{i}.mp4", File(open(os.devnull, "rb")), save=True)
            self.scenes.append(s)
        self.probe = mock.patch("videogen.media.probe", return_value={"duration": 4.0, "has_audio": True,
                                                                     "width": 320, "height": 240}).start()
        mock.patch("videogen.client.find_video_model", return_value=None).start()  # ไม่ต่อเน็ตใน test
        self.addCleanup(mock.patch.stopall)

    def _post(self, name, body):
        return self.client.post(reverse(name, args=[self.project.pk]), json.dumps(body), content_type="application/json")

    @mock.patch("videogen.editplan.client._chat_json")
    def test_edit_plan_returns_plan_without_applying(self, chat):
        chat.return_value = {"segments": [{"clip": 1, "start": 0, "end": 3}, {"clip": 0}]}
        r = self._post("videogen:api_edit_plan", {"brief": "สั้น ๆ", "target_duration": "6"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertEqual(data["duration"], 7.0)
        self.assertEqual([c["scene_id"] for c in data["clips"]], [s.pk for s in self.scenes])
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)

    @mock.patch("videogen.editplan.client._chat_json", return_value={"segments": [{"clip": 0}]})
    def test_long_brief_reaches_ai_and_history_untruncated(self, chat):
        brief = "ใส่ซับภาษาไทย\n" * 4000 + "จบด้วยโลโก้"
        r = self._post("videogen:api_edit_plan", {"brief": brief})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(brief, chat.call_args.args[3])
        self.assertEqual(EditPlan.objects.get(pk=r.json()["plan_id"]).brief, brief)

    @mock.patch("videogen.editplan.client._chat_json", return_value={"segments": [{"clip": 0}]})
    def test_selling_points_reach_ai_and_history(self, chat):
        r = self._post("videogen:api_edit_plan", {"selling_points": "- ไม่เหนียว\n- พกง่าย"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("1. ไม่เหนียว\n2. พกง่าย", chat.call_args.args[3])
        draft = EditPlan.objects.get(pk=r.json()["plan_id"])
        self.assertEqual(draft.as_dict()["selling_points"], "- ไม่เหนียว\n- พกง่าย")

    def test_apply_rejects_other_users_sound_and_worker_survives_deleted_one(self):
        other = SoundEffect.objects.create(user=User.objects.create_user("v", password="pw"), name="x")
        mine = SoundEffect(user=self.user, name="ของฉัน")
        mine.file.save("m.wav", SimpleUploadedFile("m.wav", b"x"))
        plan = {"segments": [{"clip": 0}, {"clip": 1}], "sfx": [{"time": 1, "sound": other.ref}]}
        self.assertEqual(self._post("videogen:api_edit_plan_apply", {"plan": plan}).status_code, 400)
        plan["sfx"][0]["sound"] = mine.ref
        self.assertEqual(self._post("videogen:api_edit_plan_apply", {"plan": plan}).status_code, 200)
        self.project.refresh_from_db()
        with mock.patch("videogen.media.render_plan") as render:
            self.assertEqual(worker._render_final(self.scenes, "out.mp4", None, self.project.config), ("", True))
            self.assertEqual(render.call_args.kwargs["sounds"], {mine.ref: mine.file.path})
            path = mine.file.path
            mine.delete()
            self.assertFalse(os.path.exists(path))
            self.assertIn("ถูกลบ", worker._render_final(self.scenes, "out.mp4", None, self.project.config)[0])

    def test_brief_field_has_no_maxlength(self):
        html = self.client.get(reverse("videogen:project", args=[self.project.pk])).content.decode()
        self.assertNotIn("maxlength", re.search(r'<textarea[^>]*id="aeBrief"[^>]*>', html).group(0))

    @mock.patch("videogen.editplan.client._chat_json", return_value={"segments": [{"clip": 5}]})
    def test_edit_plan_reports_validator_problems(self, chat):
        r = self._post("videogen:api_edit_plan", {})
        self.assertEqual(r.status_code, 502)
        self.assertTrue(r.json()["problems"])

    def test_apply_validates(self):
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0, "start": 5, "end": 10}]}})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["problems"][0]["title"], "ช่วงวิดีโอที่ 1")  # บอกเป็นภาษาไทยว่าแถวไหน ไม่ใช่ segments[0]
        r = self._post("videogen:api_edit_plan_apply", {"plan": {
            "segments": [{"clip": 0}], "subtitles": {"items": [{"start": 1, "end": 1, "text": "สวัสดี"}]}}})
        self.assertEqual(r.status_code, 400)
        p = r.json()["problems"][0]
        self.assertEqual((p["title"], p["part"], p["index"], p["field"]), ("ซับ “สวัสดี”", "subtitles", 0, "end"))
        self.assertTrue(p["problem"] and p["fix"])

    def test_check_reports_without_saving_and_points_at_the_submitted_row(self):
        plan = {"segments": [{"clip": 0}], "subtitles": {"items": [
            {"start": 3, "end": 2, "text": "ผิด"}, {"start": 0, "end": 1, "text": "ถูก"}]}}  # ระบบเรียงใหม่ แต่ต้องชี้แถว 0 เดิม
        r = self._post("videogen:api_edit_plan_apply", {"plan": plan, "check": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([(p["title"], p["index"]) for p in r.json()["problems"]], [("ซับ “ผิด”", 0)])
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0}]}, "check": True})
        self.assertEqual((r.json()["problems"], r.json()["changes"]), ([], []))
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)
        self.assertEqual(self.project.status, VideoProject.Status.COMPLETED)

    def test_every_problem_a_user_can_cause_is_translated(self):
        seg, over = {"clip": 0}, "ก" * 300
        for plan in (
            {"segments": [{"clip": 0, "start": 2, "end": 1}]},
            {"segments": [{"clip": 0, "start": -1}]},
            {"segments": [seg, {"clip": 1, "transition": {"type": "fade", "duration": -1}}]},
            {"segments": [seg], "subtitles": {"font_size": 5, "items": [{"start": 0, "end": 1, "text": over}]}},
            {"segments": [seg], "texts": {"items": [{"start": 0, "end": 0.1, "text": "x"}, {"start": 0, "end": 2, "text": over}]}},
            {"segments": [seg], "texts": {"items": [{"start": 0, "end": 3, "text": str(n)} for n in range(5)]}},
            {"segments": [seg], "texts": {"items": [{"start": -1, "end": 3, "text": "x"}]}, "sfx": {"volume": 2, "items": [{"time": -1, "sound": "pop"}]}},
            {"segments": [seg], "music": {"volume": 2, "fade_in": 20}},
            {"segments": [seg] * 101},
        ):
            r = self._post("videogen:api_edit_plan_apply", {"plan": plan})
            self.assertEqual(r.status_code, 400)
            for p in r.json()["problems"]:
                self.assertNotRegex(p["problem"], r"must|segments|items|longer|too many")

    # ---------- แก้ช่วงในตัวแก้แผนแล้วส่วนอื่นของแผนไม่พอดี → ถามก่อนแล้วปรับให้ ไม่ใช่ตอบ 400 ----------
    def _apply_needs_fit(self, plan):
        """สั่งใช้แผน → ต้องถามก่อนโดยยังไม่เปลี่ยนอะไร แล้วยืนยัน → คืน (รายการที่ปรับ, แผนที่บันทึก)"""
        r = self._post("videogen:api_edit_plan_apply", {"plan": plan})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertTrue(r.json()["needs_confirm"])
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)
        self.assertEqual(self.project.status, VideoProject.Status.COMPLETED)
        changes = r.json()["changes"]
        r = self._post("videogen:api_edit_plan_apply", {"plan": plan, "fit": True})
        self.assertEqual(r.status_code, 200, r.content)
        self.project.refresh_from_db()
        return changes, self.project.config["edit_plan"]

    def test_apply_after_shortening_segments_drops_items_past_the_end(self):
        changes, plan = self._apply_needs_fit({
            "segments": [{"clip": 0, "start": 0, "end": 3}],  # เดิมมีช่วงที่สองยาวถึงวินาทีที่ 7
            "subtitles": {"items": [{"start": 0, "end": 2, "text": "อยู่"}, {"start": 2, "end": 4, "text": "คร่อม"},
                                    {"start": 4, "end": 6, "text": "เกิน"}]},
            "texts": {"items": [{"start": 0, "end": 7, "text": "ป้าย"}, {"start": 5, "end": 7, "text": "ปิดท้าย"}]},
            "sfx": {"items": [{"time": 1, "sound": "pop"}, {"time": 5, "sound": "ding"}]}})
        self.assertEqual(len(changes), 3)
        self.assertIn("เกิน", changes[0]["title"])
        self.assertEqual([(s["text"], s["end"]) for s in plan["subtitles"]["items"]], [("อยู่", 2.0), ("คร่อม", 3.0)])
        self.assertEqual([(t["text"], t["end"]) for t in plan["texts"]["items"]], [("ป้าย", 3.0)])
        self.assertEqual([s["time"] for s in plan["sfx"]["items"]], [1.0])

    def test_apply_trims_segment_transition_and_overlapping_subtitles(self):
        changes, plan = self._apply_needs_fit({
            "segments": [{"clip": 0, "end": 8}, {"clip": 1, "end": 0.5, "transition": {"type": "fade", "duration": 0.5}}],
            "subtitles": {"items": [{"start": 2, "end": 3, "text": "หลัง"}, {"start": 0, "end": 2.5, "text": "ก่อน"}]}})
        self.assertEqual(len(changes), 3)
        self.assertEqual(plan["segments"][0]["end"], 4.0)
        self.assertEqual(plan["segments"][1]["transition"], {"type": "fade", "duration": 0.25})
        self.assertEqual([(s["text"], s["end"]) for s in plan["subtitles"]["items"]], [("ก่อน", 2.0), ("หลัง", 3.0)])

    def test_apply_ignores_rounding_from_the_page(self):
        # หน้าเว็บรู้ความยาวคลิปอัปโหลดแบบปัดเป็นวินาทีเต็ม (4.6 → 5) และเคยปัดเวลาเหลือ 2 ตำแหน่ง
        self.probe.return_value = {**self.probe.return_value, "duration": 4.6}
        r = self._post("videogen:api_edit_plan_apply", {"plan": {
            "segments": [{"clip": 0, "start": 0, "end": 5}, {"clip": 1, "start": 0.4, "end": 0.7}],
            "subtitles": {"items": [{"start": 0, "end": 1.24, "text": "ก"}, {"start": 1.23, "end": 2, "text": "ข"}]}}})
        self.assertEqual(r.status_code, 200, r.content)
        self.project.refresh_from_db()
        self.assertEqual(self.project.config["edit_plan"]["segments"][0]["end"], 4.6)

    def test_apply_queues_render_and_worker_uses_plan(self):
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 1}, {"clip": 0, "start": 1}]}})
        self.assertEqual(r.status_code, 200, r.content)
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, VideoProject.Status.RUNNING)
        self.assertEqual(self.project.config["edit_plan_scenes"], [s.pk for s in self.scenes])

        def fake_render(plan, paths, out, music_path=None, **kw):
            with open(out, "wb") as fh:
                fh.write(b"video")

        with mock.patch("videogen.media.render_plan", side_effect=fake_render) as render, \
                mock.patch("videogen.media.stitch") as stitch:
            worker.process_project(self.project)
        stitch.assert_not_called()
        plan, paths = render.call_args.args[:2]
        self.assertEqual([(s["clip"], s["start"]) for s in plan["segments"]], [(1, 0.0), (0, 1.0)])
        self.assertEqual(paths, [s.file.path for s in self.scenes])
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, VideoProject.Status.COMPLETED)
        self.assertTrue(self.project.final_file)

    def test_worker_falls_back_when_scenes_changed(self):
        self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 1}]}})
        self.project.refresh_from_db()
        self.scenes[1].status = Scene.Status.FAILED
        self.scenes[1].save()

        def fake_stitch(paths, out, *a, **kw):
            with open(out, "wb") as fh:
                fh.write(b"video")

        with mock.patch("videogen.media.render_plan") as render, \
                mock.patch("videogen.media.stitch", side_effect=fake_stitch) as stitch:
            worker.process_project(self.project)
        render.assert_not_called()
        self.assertEqual(stitch.call_args.args[0], [self.scenes[0].file.path])
        self.project.refresh_from_db()
        self.assertIn("แผนตัดต่อ AI", self.project.error)  # แจ้งผู้ใช้ว่าไม่ได้ใช้แผน

    def test_clear_removes_plan(self):
        self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0}]}})
        self.project.status = VideoProject.Status.COMPLETED
        self.project.save()
        r = self._post("videogen:api_edit_plan_apply", {"clear": True})
        self.assertEqual(r.status_code, 200)
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)
        self.assertEqual(self.project.status, VideoProject.Status.RUNNING)

    def test_rejects_while_active(self):
        self.project.status = VideoProject.Status.RUNNING
        self.project.save()
        self.assertEqual(self._post("videogen:api_edit_plan_apply", {"clear": True}).status_code, 400)

    # ---------- สิทธิ์: Member ใช้ AI Auto-edit ไม่ได้ ----------
    @mock.patch("videogen.client._chat_json")
    def test_member_cannot_plan_or_apply(self, chat):
        self.user.role = User.Role.MEMBER
        self.user.save()
        r = self._post("videogen:api_edit_plan", {"brief": "x"})
        self.assertEqual(r.status_code, 403)
        chat.assert_not_called()  # ไม่เรียก AI = ไม่มีค่าใช้จ่าย
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0}]}})
        self.assertEqual(r.status_code, 403)
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)
        self.assertEqual(self._post("videogen:api_edit_plan_apply", {"clear": True}).status_code, 200)

    # ---------- รวมคลิปเมื่อแผนไม่ตรงกับคลิปแล้ว → ต้องถามผู้ใช้ก่อน ----------
    def _apply_and_render(self, plan):
        self.assertEqual(self._post("videogen:api_edit_plan_apply", {"plan": plan}).status_code, 200)
        with mock.patch("videogen.media.render_plan", side_effect=self._fake_out), mock.patch("videogen.media.stitch"):
            worker.process_project(VideoProject.objects.get(pk=self.project.pk))
        self.project.refresh_from_db()

    @staticmethod
    def _fake_out(*args, **kw):
        with open(args[2], "wb") as fh:
            fh.write(b"video")

    def _reorder(self, ids):
        r = self._post("videogen:api_clips_order", {"order": ids})
        self.assertEqual(r.status_code, 200, r.content)

    def test_merge_asks_before_dropping_plan_after_reorder(self):
        self._apply_and_render({"segments": [{"clip": 0}, {"clip": 1, "start": 1}]})
        a, b = [s.pk for s in self.scenes]
        self._reorder([b, a])
        r = self._post("videogen:api_merge", {})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.json()["needs_confirm"])
        self.assertTrue(r.json()["can_keep"])
        self.assertTrue(r.json()["reordered"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, VideoProject.Status.COMPLETED)  # ยังไม่เริ่มรวม
        self.assertIn("edit_plan", self.project.config)

        # ใช้แผนเดิม → render ตามลำดับฉากในแผน (a แล้ว b) ไม่ใช่ลำดับใหม่
        self.assertEqual(self._post("videogen:api_merge", {"edit_plan": "keep"}).status_code, 200)
        with mock.patch("videogen.media.render_plan", side_effect=self._fake_out) as render, \
                mock.patch("videogen.media.stitch") as stitch:
            worker.process_project(VideoProject.objects.get(pk=self.project.pk))
        stitch.assert_not_called()
        self.assertEqual(render.call_args.args[1], [s.file.path for s in self.scenes])
        self.project.refresh_from_db()
        self.assertEqual(self.project.error, "")

    def test_merge_drop_plan_stitches_current_order(self):
        self._apply_and_render({"segments": [{"clip": 0}]})
        a, b = [s.pk for s in self.scenes]
        self._reorder([b, a])
        self.assertEqual(self._post("videogen:api_merge", {"edit_plan": "drop"}).status_code, 200)
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan", self.project.config)
        self.assertNotIn("edit_plan_scenes", self.project.config)

    def test_merge_cannot_keep_plan_when_clip_removed(self):
        extra = Scene.objects.create(project=self.project, index=2, prompt="x", status=Scene.Status.COMPLETED)
        extra.file.save("s2.mp4", File(open(os.devnull, "rb")), save=True)
        self._apply_and_render({"segments": [{"clip": 2}, {"clip": 0}]})
        extra.delete()
        r = self._post("videogen:api_merge", {"edit_plan": "keep"})
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.json()["can_keep"])
        self.assertEqual(r.json()["missing"], 1)

    def test_merge_without_changes_needs_no_confirm(self):
        self._apply_and_render({"segments": [{"clip": 1}, {"clip": 0}]})
        self.assertEqual(self._post("videogen:api_merge", {}).status_code, 200)


class HelperModelTests(TestCase):
    """ตัวช่วย AI ของ Video Generator — Member ใช้ได้เฉพาะโมเดลฟรี"""

    def _user(self, role, model):
        u = User.objects.create_user(f"h{User.objects.count()}", password="pw", role=role)
        prof = u.profile
        prof.default_model = model
        prof.save()
        return u

    @mock.patch("videogen.views._fallback_free_model", return_value="free/fallback:free")
    @mock.patch("videogen.views.openrouter.is_free_model", side_effect=lambda m: m.endswith(":free"))
    def test_member_gets_free_model_only(self, _free, _fallback):
        from .views import _helper_model
        self.assertEqual(_helper_model(self._user(User.Role.MEMBER, "paid/model")), "free/fallback:free")
        self.assertEqual(_helper_model(self._user(User.Role.MEMBER, "")), "free/fallback:free")
        self.assertEqual(_helper_model(self._user(User.Role.MEMBER, "x/y:free")), "x/y:free")
        self.assertEqual(_helper_model(self._user(User.Role.PRO, "paid/model")), "paid/model")
        self.assertEqual(_helper_model(self._user(User.Role.ADMIN, "")), "openrouter/auto")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class EditPlanHistoryTests(TestCase):
    """ตาราง EditPlan — เก็บร่างของ AI, แผนที่สั่งใช้ และสถานะ (ข้อมูลสำหรับเรียนรู้สไตล์ภายหลัง)"""

    setUp = AutoEditApiTests.setUp
    _post = AutoEditApiTests._post
    PLAN = {"segments": [{"clip": 1, "start": 0, "end": 3}, {"clip": 0}]}

    def _done(self):
        """จำลองว่า worker รวมคลิปเสร็จแล้ว (ไม่เขียนทับ config)"""
        VideoProject.objects.filter(pk=self.project.pk).update(status=VideoProject.Status.COMPLETED)

    def _draft(self, brief="สั้น ๆ"):
        with mock.patch("videogen.editplan.client._chat_json", return_value=self.PLAN):
            r = self._post("videogen:api_edit_plan", {"brief": brief, "target_duration": 6})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_plan_request_saves_draft(self):
        data = self._draft()
        d = EditPlan.objects.get(pk=data["plan_id"])
        self.assertEqual(d.status, EditPlan.Status.DRAFT)
        self.assertEqual(d.brief, "สั้น ๆ")
        self.assertEqual(d.target_duration, 6)
        self.assertEqual(d.scene_ids, [s.pk for s in self.scenes])
        self.assertEqual(d.ai_plan, data["plan"])
        self.assertIsNone(d.final_plan)

    def test_apply_unchanged_draft(self):
        data = self._draft()
        r = self._post("videogen:api_edit_plan_apply", {"plan": data["plan"], "plan_id": data["plan_id"]})
        self.assertEqual(r.status_code, 200, r.content)
        d = EditPlan.objects.get(pk=data["plan_id"])
        self.assertEqual(d.status, EditPlan.Status.APPLIED)
        self.assertFalse(d.edited)
        self.assertEqual(d.final_plan, data["plan"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.config["edit_plan_id"], d.pk)

    def test_apply_edited_draft_then_replace_then_clear(self):
        first = self._draft()
        edited = json.loads(json.dumps(first["plan"]))
        edited["segments"][0]["end"] = 2
        self._post("videogen:api_edit_plan_apply", {"plan": edited, "plan_id": first["plan_id"]})
        a = EditPlan.objects.get(pk=first["plan_id"])
        self.assertTrue(a.edited)
        self._done()
        self.assertEqual(a.final_plan["segments"][0]["end"], 2.0)
        self.assertEqual(a.ai_plan["segments"][0]["end"], 3.0)  # ร่างของ AI ยังอยู่ให้เทียบ

        second = self._draft("ใหม่")
        self._done()
        self._post("videogen:api_edit_plan_apply", {"plan": second["plan"], "plan_id": second["plan_id"]})
        a.refresh_from_db()
        self.assertEqual(a.status, EditPlan.Status.REPLACED)
        self.assertIsNotNone(a.closed_at)

        self._done()
        self._post("videogen:api_edit_plan_apply", {"clear": True})
        self.assertEqual(EditPlan.objects.get(pk=second["plan_id"]).status, EditPlan.Status.CLEARED)
        self.project.refresh_from_db()
        self.assertNotIn("edit_plan_id", self.project.config)

    def test_reusing_old_plan_creates_new_row(self):
        first = self._draft()
        self._post("videogen:api_edit_plan_apply", {"plan": first["plan"], "plan_id": first["plan_id"]})
        self._done()
        self._post("videogen:api_edit_plan_apply", {"plan": first["plan"], "plan_id": first["plan_id"]})
        rows = list(self.project.edit_plans.order_by("id"))
        self.assertEqual([r.status for r in rows], [EditPlan.Status.REPLACED, EditPlan.Status.APPLIED])
        self.assertEqual(rows[1].ai_plan, rows[0].ai_plan)
        self.assertEqual(rows[1].brief, "สั้น ๆ")

    def test_handwritten_plan_is_recorded(self):
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0}]}})
        self.assertEqual(r.status_code, 200, r.content)
        row = self.project.edit_plans.get()
        self.assertIsNone(row.ai_plan)
        self.assertTrue(row.edited)

    def test_plan_for_other_clips_is_rejected(self):
        data = self._draft()
        self.scenes[1].delete()
        r = self._post("videogen:api_edit_plan_apply", {"plan": {"segments": [{"clip": 0}]}, "plan_id": data["plan_id"]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("คลิปเปลี่ยนไป", r.json()["error"])

    def test_other_users_plan_id_is_404(self):
        other = User.objects.create_user("o", password="pw")
        op = VideoProject.objects.create(user=other, mode=VideoProject.Mode.SERIES, model="m")
        foreign = EditPlan.objects.create(project=op, scene_ids=[s.pk for s in self.scenes], ai_plan=self.PLAN)
        r = self._post("videogen:api_edit_plan_apply", {"plan": self.PLAN, "plan_id": foreign.pk})
        self.assertEqual(r.status_code, 404)

    def test_merge_drop_clears_applied_plan(self):
        data = self._draft()
        self._post("videogen:api_edit_plan_apply", {"plan": data["plan"], "plan_id": data["plan_id"]})
        self._done()
        a, b = [s.pk for s in self.scenes]
        self._post("videogen:api_clips_order", {"order": [b, a]})
        self.assertEqual(self._post("videogen:api_merge", {"edit_plan": "drop"}).status_code, 200)
        self.assertEqual(EditPlan.objects.get(pk=data["plan_id"]).status, EditPlan.Status.CLEARED)

    def test_project_page_shows_autoedit(self):
        self._draft()
        r = self.client.get(reverse("videogen:project", args=[self.project.pk]))
        self.assertContains(r, 'id="aeCard"')
        self.assertContains(r, 'id="vpAutoedit"')
        self.assertContains(r, "aePlanBtn")
        self.user.role = User.Role.MEMBER
        self.user.save()
        r = self.client.get(reverse("videogen:project", args=[self.project.pk]))
        self.assertContains(r, "เฉพาะบัญชี Pro / Admin")
        self.assertNotContains(r, 'id="aePlanBtn"')


@skipUnless(_have_ffmpeg(), "ffmpeg not available")
@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SoundUploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", password="pw", role=User.Role.PRO)
        self.client.force_login(self.user)

    def _wav(self, seconds):
        return subprocess.run([media.ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", f"sine=duration={seconds}", "-f", "mp3", "-"],
                              capture_output=True, check=True).stdout

    def _upload(self, name, data):
        return self.client.post(reverse("videogen:api_sfx_upload"), {"file": SimpleUploadedFile(name, data)})

    def test_upload_play_and_delete_are_private(self):
        r = self._upload("เปิดฝา.mp3", self._wav(1))
        self.assertEqual(r.status_code, 200, r.content)
        sound = r.json()["sound"]
        self.assertEqual(sound["label"], "เปิดฝา")
        r = self.client.get(sound["url"])
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "audio/wav"))
        self.assertEqual(b"".join(r.streaming_content)[:4], b"RIFF")
        self.client.force_login(User.objects.create_user("v", password="pw", role=User.Role.PRO))
        self.assertEqual(self.client.get(sound["url"]).status_code, 404)
        self.assertEqual(self.client.post(sound["delete_url"]).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(sound["delete_url"]).status_code, 200)
        self.assertFalse(SoundEffect.objects.exists())

    def test_rejects_bad_files(self):
        for name, data in (("a.exe", b"x"), ("a.mp3", b"not audio"), ("a.wav", b""), ("long.mp3", self._wav(17))):
            self.assertEqual(self._upload(name, data).status_code, 400, name)
        self.user.role = User.Role.MEMBER
        self.user.save()
        self.assertEqual(self._upload("a.mp3", self._wav(1)).status_code, 403)
