"""ffmpeg helpers — ตรวจไฟล์, ดึงเฟรมสุดท้าย, รวมคลิป + ผสมเพลงประกอบ"""
import logging
import os
import re
import shutil
import subprocess
import tempfile

from django.conf import settings

log = logging.getLogger(__name__)


class FFmpegMissing(RuntimeError):
    pass


def ffmpeg_exe() -> str:
    if settings.FFMPEG_BINARY:
        return settings.FFMPEG_BINARY
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    raise FFmpegMissing("ไม่พบ ffmpeg — รัน `pip install imageio-ffmpeg` หรือติดตั้ง ffmpeg ให้อยู่ใน PATH")


def _run(args: list[str], timeout=900, cwd: str | None = None) -> subprocess.CompletedProcess:
    kwargs = {"cwd": cwd} if cwd else {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):  # Windows: ไม่ต้องเด้งหน้าต่าง console
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run([ffmpeg_exe(), "-hide_banner", *args], capture_output=True, timeout=timeout, **kwargs)


def probe(path: str) -> dict:
    """อ่านข้อมูลไฟล์จาก stderr ของ `ffmpeg -i` (imageio-ffmpeg ไม่มี ffprobe)"""
    p = _run(["-i", path], timeout=60)
    err = p.stderr.decode("utf-8", "replace")
    info = {"width": None, "height": None, "has_audio": "Audio:" in err, "duration": None}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        h, mi, s = m.groups()
        info["duration"] = int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.search(r"Video:.*?\s(\d{2,5})x(\d{2,5})[\s,]", err)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    return info


def last_frame(video_path: str, out_path: str) -> None:
    p = _run(["-y", "-sseof", "-0.3", "-i", video_path, "-frames:v", "1", "-q:v", "2", out_path], timeout=120)
    if p.returncode != 0:
        # สำรอง: ไล่อ่านทั้งไฟล์แล้วเก็บเฟรมสุดท้าย
        p = _run(["-y", "-i", video_path, "-update", "1", "-q:v", "2", out_path], timeout=300)
        if p.returncode != 0:
            raise RuntimeError("ดึงเฟรมสุดท้ายไม่สำเร็จ: " + p.stderr.decode("utf-8", "replace")[-400:])


def poster(video_path: str, out_path: str, at: float = 0.0) -> bool:
    """ภาพตัวอย่าง (jpg กว้างไม่เกิน 640px) ของวิดีโอ ณ วินาทีที่ at — คืน False เมื่อทำไม่ได้"""
    p = _run(["-y", "-ss", f"{max(0.0, at):.2f}", "-i", video_path, "-frames:v", "1",
              "-vf", "scale='min(640,iw)':-2", "-q:v", "4", out_path], timeout=60)
    return p.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0


def stitch(scene_paths: list[str], out_path: str, music_path: str | None = None, music_volume: float = 0.25, fps: int = 24) -> None:
    """ต่อทุกคลิปเต็มความยาวแบบ cut + เพลงประกอบ (= แผนตัดต่อพื้นฐาน)"""
    from .editplan import default_plan

    infos = [probe(p) for p in scene_paths]
    plan = default_plan([i["duration"] or 5.0 for i in infos], music_volume)
    render_plan(plan, scene_paths, out_path, music_path, fps=fps, infos=infos)


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(items: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for n, it in enumerate(items, 1):
            fh.write(f"{n}\n{_srt_time(it['start'])} --> {_srt_time(it['end'])}\n{it['text']}\n\n")


def _subtitle_style(subs: dict) -> str:
    from . import textfx

    # libass วัดขนาดตัวอักษรเทียบกับความสูง 288 (PlayResY) → ปรับให้ font_size หมายถึง px ที่ 720p
    size = max(8, round(subs["font_size"] * 288 / 720))
    style = [f"FontSize={size}", "Alignment=" + ("8" if subs["position"] == "top" else "2"),
             "MarginV=20", "Outline=2", "Shadow=0", "BorderStyle=1"]
    # ต้องระบุฟอนต์เสมอ: ฟอนต์เริ่มต้นของ libass (Arial) บน Linux มักถูกแทนด้วยฟอนต์ที่ไม่มีอักษรไทย → ซับเป็นกล่องว่าง
    style.append(f"FontName={getattr(settings, 'VIDEO_SUBTITLE_FONT', '') or textfx.FONT_NAME}")
    return ",".join(style)


def render_plan(plan: dict, clip_paths: list[str], out_path: str, music_path: str | None = None, fps: int = 24,
                infos: list[dict] | None = None, sounds: dict[str, str] | None = None) -> None:
    """ทำตามแผนตัดต่อ (ผ่าน editplan.validate_plan แล้ว): ตัดช่วง → เรียงลำดับ → ทรานซิชัน → ซับไตเติล → ข้อความบนจอ → เพลง → เสียงเอฟเฟกต์

    sounds: {เสียงในแผน: path} — เสียงที่ไม่มีใน dict จะถูกข้าม (ผู้เรียกเป็นคนแจ้งผู้ใช้, ดู sfx.sound_paths)
    """
    from . import textfx
    from .editplan import segment_length, sound_events, timeline_duration

    infos = infos or [probe(p) for p in clip_paths]
    first = next((i for i in infos if i["width"]), {"width": 1280, "height": 720})
    W, H = first["width"] - first["width"] % 2, first["height"] - first["height"] % 2
    segments = plan["segments"]

    args = ["-y"]
    filters = []
    # แต่ละช่วงเป็น input ของตัวเอง (seek ที่ input → เร็ว และใช้คลิปเดิมซ้ำได้)
    for i, seg in enumerate(segments):
        ln = segment_length(seg)
        args += ["-ss", f"{seg['start']:.3f}", "-t", f"{ln:.3f}", "-i", os.path.abspath(clip_paths[seg["clip"]])]
        filters.append(
            f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"setsar=1,fps={fps},format=yuv420p,trim=0:{ln:.3f},setpts=PTS-STARTPTS[v{i}]"
        )
        if infos[seg["clip"]]["has_audio"]:
            filters.append(f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,"
                           f"atrim=0:{ln:.3f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            filters.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{ln:.3f},aformat=sample_fmts=fltp[a{i}]")

    # ต่อทีละช่วง: cut = concat, อย่างอื่น = xfade/acrossfade ทับกันตาม duration
    vacc, aacc, acc_len = "[v0]", "[a0]", segment_length(segments[0])
    for i in range(1, len(segments)):
        t = segments[i]["transition"]
        if t["type"] == "cut":
            # concat เปลี่ยน timebase → ตั้งกลับเป็น 1/fps ไม่งั้น xfade ถัดไปจะไม่ยอมรับ
            filters.append(f"{vacc}{aacc}[v{i}][a{i}]concat=n=2:v=1:a=1[vj{i}][ac{i}]")
            filters.append(f"[vj{i}]settb=1/{fps}[vc{i}]")
        else:
            d = t["duration"]
            filters.append(f"{vacc}[v{i}]xfade=transition={t['type']}:duration={d:.3f}:offset={acc_len - d:.3f}[vc{i}]")
            filters.append(f"{aacc}[a{i}]acrossfade=d={d:.3f}[ac{i}]")
            acc_len -= d
        acc_len += segment_length(segments[i])
        vacc, aacc = f"[vc{i}]", f"[ac{i}]"
    total = timeline_duration(plan)

    next_input = len(segments)
    music = plan.get("music") or {}
    if music_path and music.get("enabled", True):
        args += ["-stream_loop", "-1", "-i", os.path.abspath(music_path)]
        fade_in, fade_out = min(music["fade_in"], total / 2), min(music["fade_out"], total / 2)
        chain = f"[{next_input}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,atrim=0:{total:.3f}"
        if fade_in:
            chain += f",afade=t=in:d={fade_in:.3f}"
        if fade_out:
            chain += f",afade=t=out:st={max(0.0, total - fade_out):.3f}:d={fade_out:.3f}"
        filters.append(chain + f",volume={music['volume']:.2f}[mus]")
        filters.append(f"{aacc}[mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]")
        aacc = "[aout]"
        next_input += 1

    events = [(t, ref) for t, ref in sound_events(plan) if ref in (sounds or {})]
    if events:
        volume, mix = plan["sfx"]["volume"], []
        for ref in dict.fromkeys(ref for _, ref in events):  # เสียงเดียวกันใช้หลายครั้ง = input เดียวแล้ว asplit
            times = [t for t, r in events if r == ref]
            args += ["-i", os.path.abspath(sounds[ref])]
            tags = [f"[fx{next_input}_{k}]" for k in range(len(times))]
            filters.append(f"[{next_input}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                           f"volume={volume:.2f},asplit={len(times)}{''.join(tags)}")
            for k, t in enumerate(times):
                filters.append(f"{tags[k]}adelay={round(t * 1000)}:all=1[fd{next_input}_{k}]")
                mix.append(f"[fd{next_input}_{k}]")
            next_input += 1
        # duration=first → เสียงที่ยาวเกินท้ายวิดีโอถูกตัด; limiter กันเสียงแตกเมื่อหลายเสียงซ้อนกัน
        filters.append(f"{aacc}{''.join(mix)}amix=inputs={len(mix) + 1}:duration=first:dropout_transition=0:normalize=0,"
                       "alimiter=limit=0.95:level=disabled[afx]")
        aacc = "[afx]"

    subs = plan.get("subtitles") or {}
    items = subs.get("items") or []
    with tempfile.TemporaryDirectory() as tmp:
        sub_map = []
        if items:
            write_srt(items, os.path.join(tmp, "subs.srt"))
            if subs.get("burn", True):
                # รัน ffmpeg ใน tmp แล้วอ้างชื่อไฟล์เฉย ๆ — เลี่ยงการ escape path (C:\ ...) ใน filtergraph
                textfx.copy_font(tmp)
                filters.append(f"{vacc}subtitles=subs.srt:fontsdir=.:force_style='{_subtitle_style(subs)}'[vsub]")
                vacc = "[vsub]"
            else:
                args += ["-i", "subs.srt"]
                sub_map = ["-map", f"{next_input}:s", "-c:s", "mov_text"]

        texts = plan.get("texts") or {}
        if texts.get("items"):
            textfx.write_ass(texts, W, H, tmp)
            filters.append(f"{vacc}ass={textfx.ASS_NAME}:fontsdir=.[vtext]")
            vacc = "[vtext]"

        args += ["-filter_complex", ";".join(filters), "-map", vacc, "-map", aacc, *sub_map,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "192k",
                 "-movflags", "+faststart", os.path.abspath(out_path)]
        p = _run(args, timeout=1800, cwd=tmp)
    if p.returncode != 0:
        raise RuntimeError("ตัดต่อวิดีโอไม่สำเร็จ: " + p.stderr.decode("utf-8", "replace")[-800:])


VIDEO_CONTENT_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".webm": "video/webm",
}


def video_content_type(path: str) -> str:
    return VIDEO_CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "video/mp4")


def video_info(path: str) -> dict | None:
    """ข้อมูลคลิปที่อัปโหลด — None ถ้าไม่ใช่วิดีโอที่ ffmpeg เปิดได้"""
    info = probe(path)
    if not info["width"] or not info["height"]:
        return None
    return info
