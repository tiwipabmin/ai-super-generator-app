"""ข้อความบนจอของแผนตัดต่อ (พาดหัว/จุดขาย/ป้าย) → ไฟล์ ASS พร้อมแอนิเมชัน ให้ ffmpeg (libass) ฝังลงวิดีโอ

AI และผู้ใช้เลือกได้เฉพาะชื่อรูปแบบ/ตำแหน่ง/แอนิเมชันสำเร็จรูป ขนาดและการเคลื่อนไหวจริงกำหนดที่นี่
"""
import os
import shutil
import unicodedata

FONT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Kanit-SemiBold.ttf")
FONT_NAME = "Kanit SemiBold"
ASS_NAME = "texts.ass"

# ขนาดตัวอักษร = สัดส่วนของด้านสั้นของวิดีโอ (แนวตั้งและแนวนอนจึงดูใหญ่ใกล้เคียงกัน)
SIZES = {"hook": 0.150, "point": 0.105, "tag": 0.090}
MIN_SCALE = 0.45     # ย่อตัวอักษรได้ไม่เกินนี้เพื่อให้พอดีจอ
CHAR_W = 0.42        # ความกว้างเฉลี่ยต่อตัวอักษรเทียบกับ Fontsize ของ Kanit (เผื่อไว้เล็กน้อย)
SIDE = 0.07          # ระยะขอบซ้าย/ขวา
# ขอบบนของแถวบน/กลาง และขอบล่างของแถวล่าง (สัดส่วนของความสูง)
ANCHOR_TALL = {"top": 0.16, "center": 0.37, "bottom": 0.70}  # แนวตั้ง: เลี่ยงปุ่มและแคปชันของ Reels/TikTok/Shorts
ANCHOR_WIDE = {"top": 0.08, "center": 0.33, "bottom": 0.88}
MAX_Y = 0.96


def _width(line: str) -> int:
    """จำนวนตัวอักษรที่กินความกว้าง (ไม่นับสระบน/ล่างและวรรณยุกต์ไทย)"""
    return sum(1 for ch in line if unicodedata.category(ch) not in ("Mn", "Me", "Cf"))


def _wrap(line: str, limit: float) -> list[str]:
    """ตัดบรรทัดที่ช่องว่างเท่านั้น — ภาษาไทยไม่มีช่องว่างระหว่างคำ จึงไม่เดาจุดตัดคำ"""
    out, cur = [], ""
    for word in line.split(" "):
        if cur and _width(cur) + 1 + _width(word) > limit:
            out.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}" if cur else word
    return out + [cur]


def fit(text: str, size: float, max_width: float) -> tuple[list[str], int]:
    """ตัดบรรทัดที่ช่องว่างก่อน แล้วย่อตัวอักษรถ้ายังกว้างเกิน → (บรรทัด, ขนาด)"""
    limit = max_width / (size * CHAR_W)
    lines = [part for ln in text.split("\n") for part in _wrap(ln, limit)]
    widest = max(_width(ln) for ln in lines)
    return lines, max(8, round(size * max(MIN_SCALE, min(1.0, limit / widest))))


def _escape(line: str) -> str:
    # กันข้อความผู้ใช้กลายเป็นคำสั่ง ASS: \N, {\...} (U+2060 มองไม่เห็นและกันไม่ให้ \ จับคู่กับตัวถัดไป)
    return line.replace("\\", "\\\u2060").replace("{", "\\{").replace("}", "\\}")


def _time(t: float) -> str:
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _colour(rgb: str) -> str:
    return f"&H00{rgb[5:7]}{rgb[3:5]}{rgb[1:3]}".upper()  # ASS เรียงเป็น BBGGRR


def _place(items: list[dict], width: int, height: int) -> None:
    """กำหนด y (ขอบบน) ให้แต่ละข้อความ — ข้อความที่แสดงพร้อมกันไม่ทับกัน แถวล่างเรียงขึ้น แถวอื่นเรียงลง"""
    anchors = ANCHOR_TALL if height > width else ANCHOR_WIDE
    rows = [it["position"].split("-")[0] for it in items]
    for i, it in enumerate(items):
        up = rows[i] == "bottom"
        busy = sorted(((o["y"], o["y"] + o["h"]) for o in items[:i] if o["end"] > it["start"] and o["start"] < it["end"]),
                      reverse=up)
        y = anchors[rows[i]] * height - (it["h"] if up else 0)
        for top, bottom in busy:
            if y < bottom and y + it["h"] > top:
                y = top - it["h"] if up else bottom
        it["y"] = y
    # เรียงแล้วล้นจอ → เลื่อนทั้งกลุ่มที่เวลาต่อเนื่องกันเท่ากัน (ไม่ทับกัน และไม่กระทบข้อความช่วงอื่น)
    groups: list[list[dict]] = []
    for it in sorted(items, key=lambda t: t["start"]):
        if groups and it["start"] < max(o["end"] for o in groups[-1]):
            groups[-1].append(it)
        else:
            groups.append([it])
    for group in groups:
        over = max(it["y"] + it["h"] for it in group) - MAX_Y * height
        room = min(it["y"] for it in group) - (1 - MAX_Y) * height
        shift = -min(over, max(room, 0)) if over > 0 else max(-room, 0)
        for it in group:
            it["y"] += shift


def _animate(name: str, x: float, y: float, w: int, h: int, dur_ms: int) -> str:
    ms = min(260, dur_ms // 3)
    x, y = round(x), round(y)
    out = min(200, dur_ms // 4)
    if name == "pop":
        a, b = ms * 6 // 10, ms
        return (f"\\pos({x},{y})\\fad({min(80, a)},{out})\\fscx40\\fscy40"
                f"\\t(0,{a},\\fscx112\\fscy112)\\t({a},{b},\\fscx100\\fscy100)")
    if name in ("slide-left", "slide-right"):
        return f"\\move({x + (-w if name == 'slide-left' else w)},{y},{x},{y},0,{ms})\\fad(0,{out})"
    if name == "slide-up":
        return f"\\move({x},{y + round(h * 0.06)},{x},{y},0,{ms})\\fad({ms},{out})"
    if name == "fade":
        return f"\\pos({x},{y})\\fad({ms},{out})"
    return f"\\pos({x},{y})"


def build_ass(texts: dict, width: int, height: int) -> str:
    short = min(width, height)
    styles, events, items = [], [], []
    for name, ratio in SIZES.items():
        size = ratio * short
        boxed = name == "point"
        back = _colour(texts["accent"]) if boxed else "&H00202020"
        pad = max(2, round(size * (0.16 if boxed else 0.045)))
        styles.append(f"Style: {name},{FONT_NAME},{round(size)},&H00FFFFFF,&H00FFFFFF,{back},{back},0,0,0,0,100,100,0,0,"
                      f"{3 if boxed else 1},{pad},0,5,0,0,0,1")
    for it in texts["items"]:
        base = SIZES[it["style"]] * short
        pad = base * (0.16 if it["style"] == "point" else 0.045)
        lines, size = fit(it["text"], base, width * (1 - 2 * SIDE) - 2 * pad)
        items.append({**it, "lines": lines, "size": size, "pad": pad, "h": len(lines) * size + 2 * pad + short * 0.018})
    _place(items, width, height)
    for it in items:
        left = it["position"].endswith("-left")
        x = width * SIDE + it["pad"] if left else width / 2
        # จุดยึดกึ่งกลางแนวตั้ง (an4/an5) → แอนิเมชันเด้งขยายจากกลางข้อความ
        tags = (f"\\an{4 if left else 5}\\q2\\fs{it['size']}"
                + _animate(it["animation"], x, it["y"] + it["h"] / 2, width, height, round((it["end"] - it["start"]) * 1000)))
        events.append(f"Dialogue: 1,{_time(it['start'])},{_time(it['end'])},{it['style']},,0,0,0,,{{{tags}}}"
                      + "\\N".join(_escape(ln) for ln in it["lines"]))
    return "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}", "WrapStyle: 2",
        "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding", *styles, "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text", *events, ""])


def copy_font(folder: str) -> None:
    """วางฟอนต์ไว้ในโฟลเดอร์ที่ ffmpeg รัน (อ้างด้วย fontsdir=. เลี่ยงการ escape path ของ Windows) — ใช้ทั้งซับและข้อความบนจอ"""
    shutil.copy(FONT_FILE, folder)


def write_ass(texts: dict, width: int, height: int, folder: str) -> None:
    """เขียนไฟล์ ASS และวางฟอนต์ไว้ในโฟลเดอร์ที่ ffmpeg รัน"""
    with open(os.path.join(folder, ASS_NAME), "w", encoding="utf-8") as fh:
        fh.write(build_ass(texts, width, height))
    copy_font(folder)
