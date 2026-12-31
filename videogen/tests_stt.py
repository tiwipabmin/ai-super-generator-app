"""Tests ถอดเสียงพูดเป็นซับ: แปลงคำตอบของโมเดล, ย้ายเวลาไปไทม์ไลน์ที่ตัดแล้ว, แคช, API (จำลอง OpenRouter, ใช้ ffmpeg จริงดึงเสียง)"""
import json
import subprocess
import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User, UserSettings

from . import editplan, media, stt
from .models import ClipTranscript, EditPlan, Scene, VideoProject


def _u(start, end, text):
    return {"start": start, "end": end, "text": text}


def _reply(data, status=200):
    r = mock.Mock(status_code=status)
    r.json.return_value = data
    return r


SPEECH = {"text": "สวัสดีครับ วันนี้มาแนะนำ สเปรย์", "usage": {"cost": 0.001},
          "words": [{"word": "สวัสดี", "start": 0.2, "end": 0.6}, {"word": "ครับ", "start": 0.6, "end": 0.9},
                    {"word": "วันนี้", "start": 1.6, "end": 2.0}, {"word": "มาแนะนำ", "start": 2.0, "end": 2.6},
                    {"word": "(เพลง)", "start": 2.6, "end": 2.7, "type": "audio_event"},
                    {"word": "สเปรย์", "start": 2.7, "end": 3.2}]}


class UnitTests(TestCase):
    def test_words_keep_the_original_text_and_spacing(self):
        units = stt.to_units(SPEECH)
        self.assertEqual("".join(u["text"] for u in units), SPEECH["text"])
        self.assertEqual(units[1], _u(0.6, 0.9, "ครับ "))

    def test_broken_thai_words_fall_back_to_segments(self):
        data = {"text": "ผมแบน ทุกที", "words": [{"word": "ผม�", "start": 0, "end": 1}, {"word": "�ทุก", "start": 1, "end": 2}],
                "segments": [{"start": 0, "end": 2, "text": " ผมแบน ทุกที"}]}
        units = stt.to_units(data)
        self.assertEqual([u["text"].strip() for u in units], ["ผมแบน", "ทุกที"])
        self.assertEqual((units[0]["start"], units[-1]["end"]), (0, 2))

    def test_model_without_timestamps_is_reported(self):
        with self.assertRaises(stt.SttError):
            stt.to_units({"text": "มีแต่ข้อความ"})
        self.assertEqual(stt.to_units({"text": ""}), [])

    def test_lines_break_on_pause_and_length(self):
        lines = stt.group_lines(stt.to_units(SPEECH), 40)
        self.assertEqual([ln["text"].strip() for ln in lines], ["สวัสดีครับ", "วันนี้มาแนะนำ สเปรย์"])
        long = stt.group_lines([_u(i * 0.2, i * 0.2 + 0.2, "คำไทย") for i in range(10)], 12)
        self.assertTrue(all(stt.width(ln["text"]) <= 12 for ln in long))

    def test_line_length_follows_the_screen(self):
        self.assertLess(stt.line_chars((1080, 1920), 28), stt.line_chars((1920, 1080), 28))

    def test_speech_moves_with_cuts_reorder_and_transitions(self):
        plan = editplan.validate_plan({"segments": [
            {"clip": 1, "start": 0, "end": 2},
            {"clip": 0, "start": 1.5, "end": 4, "transition": {"type": "fade", "duration": 0.5}}]}, [4.0, 2.0])
        items = stt.place_speech(plan, {0: stt.to_units(SPEECH), 1: [_u(0.5, 1.0, "ก่อน")]}, 40)
        self.assertEqual([i["text"] for i in items], ["ก่อน", "วันนี้มาแนะนำ สเปรย์"])  # "สวัสดีครับ" ถูกตัดออก
        self.assertAlmostEqual(items[1]["start"], 1.5 + 0.1)
        self.assertAlmostEqual(items[1]["end"], 1.5 + 1.7)
        editplan.validate_plan({**plan, "subtitles": {"items": items}}, [4.0, 2.0])

    def test_overlapping_speech_still_makes_a_valid_plan(self):
        plan = editplan.validate_plan({"segments": [{"clip": 0}, {"clip": 0, "transition": {"type": "fade", "duration": 1}}]}, [3.0])
        items = stt.place_speech(plan, {0: [_u(0, 0.1, "ก"), _u(1.8, 3.0, "ข")]}, 40)
        editplan.validate_plan({**plan, "subtitles": {"items": items}}, [3.0])
        self.assertGreaterEqual(len(items), 3)

    def test_settings_choices_match_methods(self):
        self.assertEqual([k for k, _ in UserSettings._meta.get_field("stt_method").choices], list(stt.METHODS))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SttApiTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.clips = [cls._clip("sine=frequency=300:duration=4"), cls._clip("anullsrc=d=4")]

    @staticmethod
    def _clip(audio):
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            subprocess.run([media.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=180x320:r=10:d=4", "-f", "lavfi", "-i", audio,
                            "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", f.name], check=True)
            return f.read()

    def setUp(self):
        self.user = User.objects.create_user("u", password="pw", role=User.Role.PRO)
        prof = self.user.profile
        prof.api_key = "sk-test"
        prof.save()
        self.client.force_login(self.user)
        self.project = VideoProject.objects.create(user=self.user, mode="series", model="m", status="completed", config={})
        self.scenes = []
        for i, data in enumerate(self.clips):
            s = Scene(project=self.project, index=i, prompt="x", status="completed", duration=4)
            s.file.save(f"{i}.mp4", SimpleUploadedFile("a.mp4", data))
            self.scenes.append(s)
        self.api = mock.patch("videogen.stt.requests.post", return_value=_reply(SPEECH)).start()
        self.addCleanup(mock.patch.stopall)

    def _post(self, name, pk, body):
        return self.client.post(reverse(f"videogen:{name}", args=[pk]), json.dumps(body), content_type="application/json")

    def _transcribe_all(self, **opt):
        return [self._post("api_transcribe", s.pk, opt).json() for s in self.scenes]

    def test_request_shape_cache_and_silence(self):
        first, silent = self._transcribe_all(method="economy", language="th")
        self.assertEqual((first["text"], first["cost"], first["fresh"]), (SPEECH["text"], 0.001, True))
        self.assertEqual((silent["ok"], silent["text"]), (True, ""))
        self.assertEqual(self.api.call_count, 1)  # คลิปเงียบไม่ถูกส่งไป
        body = self.api.call_args.kwargs["json"]
        self.assertEqual((body["model"], body["language"], body["response_format"]), ("openai/whisper-large-v3", "th", "verbose_json"))
        self.assertTrue(self.api.call_args.args[0].endswith("/audio/transcriptions"))
        again = self._transcribe_all(method="economy", language="th")[0]
        self.assertEqual((again["cost"], again["fresh"], self.api.call_count), (0, False, 1))
        self._transcribe_all(method="accurate", language="auto")
        self.assertEqual(self.api.call_count, 2)
        self.assertNotIn("language", self.api.call_args.kwargs["json"])

    def test_new_clip_file_is_transcribed_again(self):
        self._transcribe_all()
        s = self.scenes[0]
        s.file.save("new.mp4", SimpleUploadedFile("a.mp4", self.clips[0]))
        self._transcribe_all()
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(ClipTranscript.objects.count(), 2)

    def test_long_audio_is_sent_in_chunks_with_shifted_times(self):
        with mock.patch.object(stt, "CHUNK_SECONDS", 3):
            units, cost = stt.transcribe_file("k", "m", self.scenes[0].file.path, "th")
        self.assertEqual((self.api.call_count, cost), (2, 0.002))
        self.assertAlmostEqual(units[5]["start"], 3.2)

    def test_errors_and_permissions(self):
        self.api.return_value = _reply({"error": {"message": "no"}}, 402)
        r = self._post("api_transcribe", self.scenes[0].pk, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("เครดิต", r.json()["error"])
        self.assertFalse(ClipTranscript.objects.exists())
        for bad in ({"method": "x"}, {"language": "xx"}, {"method": ["accurate"]}, []):
            self.assertEqual(self._post("api_transcribe", self.scenes[0].pk, bad).status_code, 400)
        self.client.force_login(User.objects.create_user("v", password="pw", role=User.Role.PRO))
        self.assertEqual(self._post("api_transcribe", self.scenes[0].pk, {}).status_code, 404)
        self.assertEqual(self._post("api_speech_subtitles", self.project.pk, {}).status_code, 404)
        self.user.role = User.Role.MEMBER
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self._post("api_transcribe", self.scenes[0].pk, {}).status_code, 403)

    @mock.patch("videogen.editplan.client._chat_json")
    def test_plan_uses_real_speech_instead_of_ai_subtitles(self, chat):
        chat.return_value = {"segments": [{"clip": 0, "start": 1.5, "end": 4}],
                             "subtitles": {"position": "top", "items": [{"start": 0, "end": 1, "text": "คำที่ AI แต่ง"}]}}
        body = {"speech": {"method": "accurate", "language": "th"}}
        self.assertEqual(self._post("api_edit_plan", self.project.pk, body).status_code, 400)  # ยังไม่ได้ถอด
        self._transcribe_all()
        r = self._post("api_edit_plan", self.project.pk, body)
        self.assertEqual(r.status_code, 200, r.content)
        subs = r.json()["plan"]["subtitles"]
        self.assertEqual(" ".join(i["text"] for i in subs["items"]), "วันนี้มาแนะนำ สเปรย์")
        self.assertEqual(subs["position"], "top")
        self.assertIn("สวัสดีครับ", chat.call_args.args[3])
        self.assertEqual(EditPlan.objects.get().ai_plan["subtitles"], subs)

    @mock.patch("videogen.editplan.client._chat_json")
    def test_no_speech_at_all_keeps_ai_subtitles(self, chat):
        self.scenes[0].delete()
        self.scenes = self.scenes[1:]
        chat.return_value = {"segments": [{"clip": 0}], "subtitles": {"items": [{"start": 0, "end": 1, "text": "จาก AI"}]}}
        self._transcribe_all()
        r = self._post("api_edit_plan", self.project.pk, {"speech": {}})
        self.assertEqual(r.json()["plan"]["subtitles"]["items"][0]["text"], "จาก AI")

    def test_rebuild_subtitles_after_editing_cuts(self):
        plan = {"segments": [{"clip": 0, "start": 0, "end": 1.2}], "subtitles": {"font_size": 28, "items": [{"start": 9, "end": 10, "text": "เก่า"}]}}
        self.assertEqual(self._post("api_speech_subtitles", self.project.pk, {"plan": plan}).status_code, 400)
        self._transcribe_all()
        r = self._post("api_speech_subtitles", self.project.pk, {"plan": plan})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([i["text"] for i in r.json()["items"]], ["สวัสดีครับ"])
        self.assertEqual(self._post("api_speech_subtitles", self.project.pk, {"plan": "x"}).status_code, 400)
