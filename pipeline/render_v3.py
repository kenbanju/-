"""会話劇（複数キャラクター）の動画を自動生成するスクリプト（v3：カメラワーク・テロップ・効果音・BGM・図解に対応）。

使い方:
  python pipeline/render_v3.py projects/shinigami/episodes/s01-trailer
  python pipeline/render_v3.py projects/shinigami/episodes/s01-trailer --mock

構成:
  projects/<企画>/world.json                 世界観・キャラクター・声の設定
  projects/<企画>/episodes/<話>/episode.json  台本（場面ごとの絵の指示とセリフ）

環境変数:
  GEMINI_API_KEY      Gemini API キー（--mock のときは不要）
  GEMINI_IMAGE_MODEL  画像生成モデル（既定: gemini-3.1-flash-image）
  VOICEVOX_URL        VOICEVOX エンジンの URL（既定: http://localhost:50021）
"""
import argparse
import base64
import glob
import json
import os
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOICEVOX_URL = os.environ.get("VOICEVOX_URL", "http://localhost:50021")
GEMINI_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image")
SIZES = {"short": (1080, 1920, "9:16", "ASPECT_RATIO_NINE_BY_SIXTEEN"),
         "long": (1920, 1080, "16:9", "ASPECT_RATIO_SIXTEEN_BY_NINE")}


def log(msg):
    print(msg, flush=True)


def find_font():
    for p in ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
              "/usr/share/fonts/**/NotoSansCJK*Bold*.tt*", "/usr/share/fonts/**/*CJK*.tt*"]:
        hits = sorted(glob.glob(p, recursive=True))
        if hits:
            return hits[0]
    sys.exit("日本語フォントが見つかりません（fonts-noto-cjk をインストールしてください）")


def http(url, data=None, headers=None, method="POST", timeout=180):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------- 音声（VOICEVOX） ----------
class Voices:
    def __init__(self, mock):
        self.mock = mock
        self.table = {}
        if not mock:
            for sp in json.loads(http(f"{VOICEVOX_URL}/speakers", method="GET")):
                for st in sp["styles"]:
                    self.table.setdefault(sp["name"], {})[st["name"]] = st["id"]

    def resolve(self, voice):
        if self.mock:
            return 0
        if "id" in voice:
            return voice["id"]
        styles = self.table.get(voice["speaker"])
        if not styles:
            log(f"  注意: 話者「{voice['speaker']}」が見つからないため、ずんだもんで代用します")
            styles = self.table.get("ずんだもん") or next(iter(self.table.values()))
        return styles.get(voice.get("style", "ノーマル"), next(iter(styles.values())))

    def synth(self, text, voice, out_wav, speed):
        if self.mock:
            secs = max(1.2, len(text) / 7.0)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "anullsrc=r=24000:cl=mono", "-t", f"{secs:.2f}", out_wav], check=True)
            return
        sid = self.resolve(voice)
        q = urllib.parse.urlencode({"text": text, "speaker": sid})
        query = json.loads(http(f"{VOICEVOX_URL}/audio_query?{q}", data=b""))
        query["speedScale"] = voice.get("speed", speed)
        query["pitchScale"] = voice.get("pitch", 0.0)
        query["intonationScale"] = voice.get("intonation", 1.0)
        query["prePhonemeLength"] = 0.05
        query["postPhonemeLength"] = 0.15
        wav = http(f"{VOICEVOX_URL}/synthesis?speaker={sid}", data=json.dumps(query).encode(),
                   headers={"Content-Type": "application/json"})
        with open(out_wav, "wb") as f:
            f.write(wav)


def seconds(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


# ---------- キャラクターの基準画像 ----------
def fetch_ref(pdir, cid, ch):
    """基準画像を projects/<企画>/refs/<id>.png に用意する（なければ URL から取得）。"""
    path = os.path.join(pdir, "refs", f"{cid}.png")
    if os.path.exists(path):
        return path
    url = ch.get("ref_url")
    if not url:
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    log(f"  基準画像を取得: {ch['name']}")
    data = http(url, method="GET", headers={"User-Agent": "Mozilla/5.0"})
    if not data.startswith(b"\x89PNG"):
        sys.exit(f"{ch['name']} の基準画像を取得できませんでした（PNG ではありません）: {url}")
    with open(path, "wb") as f:
        f.write(data)
    return path


# ---------- 画像（Gemini API） ----------
def gemini_image(prompt, refs, out_png, aspect_enum, aspect_str):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        sys.exit("GEMINI_API_KEY が設定されていません")
    parts = [{"text": prompt}]
    for r in refs:
        with open(r, "rb") as f:
            parts.append({"inline_data": {"mime_type": "image/png",
                                          "data": base64.b64encode(f.read()).decode()}})
    configs = [{"responseFormat": {"image": {"aspectRatio": aspect_enum}}},
               {"imageConfig": {"aspectRatio": aspect_str}}, None]
    url = f"https://generativelanguage.googleapis.com/v1/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    res, attempt = None, 0
    while res is None:
        body = {"contents": [{"parts": parts}]}
        if configs[0]:
            body["generationConfig"] = configs[0]
        try:
            res = json.loads(http(url, json.dumps(body).encode(), headers))
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:800]
            if e.code == 400 and len(configs) > 1:
                log(f"  画像サイズの指定方法を変えて再試行します: {detail[:200]}")
                configs.pop(0)
                continue
            if e.code in (402, 429) and ("limit: 0" in detail or e.code == 402):
                sys.exit("Gemini API のクレジットまたは支払い設定を確認してください。\n" + detail)
            if e.code in (429, 500, 503) and attempt < 3:
                attempt += 1
                time.sleep(15 * attempt)
                continue
            sys.exit(f"Gemini API エラー {e.code}: {detail}")
    for cand in res.get("candidates", []):
        for p in cand.get("content", {}).get("parts", []):
            d = p.get("inlineData") or p.get("inline_data")
            if d and not p.get("thought"):
                with open(out_png, "wb") as f:
                    f.write(base64.b64decode(d["data"]))
                return
    sys.exit(f"画像が返りませんでした: {json.dumps(res)[:500]}")


def mock_image(text, out_png, size, font, refs):
    W, H = size
    img = Image.new("RGB", (W, H), (250, 246, 238))
    x = 40
    for r in refs:
        t = Image.open(r).convert("RGB")
        t.thumbnail((W // 2 - 60, H // 3))
        img.paste(t, (x, H // 6))
        x += t.width + 20
    d = ImageDraw.Draw(img)
    d.multiline_text((60, H // 2), textwrap.fill(text, 16), font=ImageFont.truetype(font, 44),
                     fill=(80, 80, 80), spacing=14)
    img.save(out_png)


# ---------- 画面の合成 ----------
NO_HEAD = "ー、。，．！？!?」』）)…ぁぃぅぇぉっゃゅょァィゥェォッャュョ"


def wrap_ja(text, n):
    """日本語向けの折り返し。句読点や小さい文字が行頭に来ないようにする。"""
    lines, cur = [], ""
    for ch in text:
        if len(cur) >= n and ch not in NO_HEAD:
            lines.append(cur)
            cur = ""
        cur += ch
    if cur:
        lines.append(cur)
    return lines


def fit(src, size):
    W, H = size
    im = Image.open(src).convert("RGB")
    s = max(W / im.width, H / im.height)
    im = im.resize((int(im.width * s), int(im.height * s)))
    base = Image.new("RGB", (W, H), "white")
    base.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
    return base


def compose_card(bg_png, kind, title, sub, series, out_png, size, font, credit):
    """カード画面。kind: end（続きは本編で）/ title（タイトル）/ point（健康のポイント）"""
    W, H = size
    short = H > W
    if bg_png:
        base = fit(bg_png, size).filter(ImageFilter.GaussianBlur(14))
    else:
        base = Image.new("RGB", size, (60, 60, 80))
    d = ImageDraw.Draw(base, "RGBA")
    if kind == "point":
        d.rectangle((0, 0, W, H), fill=(255, 250, 240, 170))
        paras = title.split("\n")
        many = len(paras) > 1
        tf = ImageFont.truetype(font, (56 if short else 52) if many else (76 if short else 68))
        lines = [l for p in paras for l in wrap_ja(p, (15 if short else 26) if many else (11 if short else 18))]
        lh = int(tf.size * 1.35)
        ph = lh * len(lines) + 160
        top = int(H * (0.18 if short else 0.12))
        panel = (60, top, W - 60, top + ph)
        d.rounded_rectangle(panel, radius=40, fill=(255, 255, 255, 250), outline=(30, 30, 30, 255), width=8)
        y = top + 50
        for line in lines:
            tw = d.textlength(line, font=tf)
            d.text(((W - tw) / 2, y), line, font=tf, fill=(30, 30, 30))
            y += lh
        if sub:
            sf = ImageFont.truetype(font, 32)
            sw = d.textlength(sub, font=sf)
            d.text(((W - sw) / 2, y + 20), sub, font=sf, fill=(110, 110, 110))
    else:
        d.rectangle((0, 0, W, H), fill=(20, 20, 30, 150))
        tf = ImageFont.truetype(font, 78 if short else 76)
        lines = wrap_ja(title, 12 if short else 20)
        y = int(H * (0.30 if short else 0.30))
        sf = ImageFont.truetype(font, 44)
        sw = d.textlength(series, font=sf)
        d.text(((W - sw) / 2, y - 110), series, font=sf, fill=(255, 220, 120))
        for line in lines:
            tw = d.textlength(line, font=tf)
            d.text(((W - tw) / 2, y), line, font=tf, fill="white", stroke_width=6, stroke_fill=(20, 20, 20))
            y += int(tf.size * 1.3)
        if sub and kind == "end":
            bf = ImageFont.truetype(font, 64)
            bw = d.textlength(sub, font=bf)
            by = y + 80
            d.rounded_rectangle(((W - bw) / 2 - 50, by - 20, (W + bw) / 2 + 50, by + 90), radius=50,
                                fill=(230, 60, 60, 255))
            bb = d.textbbox((0, 0), sub, font=bf)
            d.text(((W - bw) / 2, by + 35 - (bb[1] + bb[3]) / 2), sub, font=bf, fill="white")
        elif sub:
            bf = ImageFont.truetype(font, 48)
            bw = d.textlength(sub, font=bf)
            d.text(((W - bw) / 2, y + 40), sub, font=bf, fill=(255, 255, 255))
    if credit:
        d.text((30, H - 56), credit, font=ImageFont.truetype(font, 26),
               fill=(80, 80, 80) if kind == "point" else (220, 220, 220))
    base.save(out_png)



# ---------- v3: 効果音・BGM（外部素材なしで合成。差し替え可） ----------
import math
import random
import struct
import wave

SR = 24000


def _write_wav(path, samples):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, s)) * 30000)) for s in samples))


def _tone(f0, f1, dur, decay=6.0, vib=0.0, harm=0.25, vol=0.6):
    n = int(SR * dur)
    out, ph = [], 0.0
    for i in range(n):
        t = i / SR
        f = f0 + (f1 - f0) * (i / max(1, n - 1))
        if vib:
            f *= 1 + 0.06 * math.sin(2 * math.pi * vib * t)
        ph += 2 * math.pi * f / SR
        env = math.exp(-decay * t) * min(1.0, t * 200)
        out.append(vol * env * (math.sin(ph) + harm * math.sin(2 * ph)))
    return out


def _noise(dur, f0, f1, vol=0.4, decay=9.0):
    """紙をめくるような「シャッ」。ノイズを簡単なフィルタで色付けする。"""
    rnd = random.Random(7)
    n = int(SR * dur)
    out, y = [], 0.0
    for i in range(n):
        t = i / SR
        f = f0 + (f1 - f0) * (i / max(1, n - 1))
        a = min(0.95, 2 * math.pi * f / SR)
        y += a * (rnd.uniform(-1, 1) - y)
        env = math.exp(-decay * t) * min(1.0, t * 60)
        out.append(vol * 3 * env * y)
    return out


SE_RECIPES = {
    "pon": lambda: _tone(900, 500, 0.18, decay=18),
    "pi": lambda: _tone(1200, 1200, 0.09, decay=10, vol=0.35),
    "chan": lambda: [a + b for a, b in zip(_tone(1318, 1318, 0.7, decay=5), _tone(1760, 1760, 0.7, decay=6))],
    "don": lambda: _tone(110, 60, 0.35, decay=9, harm=0.6, vol=0.9),
    "boyon": lambda: _tone(260, 180, 0.55, decay=4, vib=9),
    "zun": lambda: _tone(330, 160, 0.8, decay=3, harm=0.4),
    "kira": lambda: [a + b for a, b in zip(_tone(2093, 2637, 0.4, decay=7, vol=0.3), _tone(2637, 3136, 0.4, decay=8, vol=0.25))],
    "suka": lambda: _tone(600, 300, 0.25, decay=12, vol=0.3),
    "mekuri": lambda: _noise(0.28, 1800, 5200, vol=0.35),
    "stamp": lambda: [a + b for a, b in zip(_tone(90, 55, 0.4, decay=10, harm=0.7, vol=0.9), _noise(0.4, 300, 300, vol=0.25, decay=18))],
}


def make_se(name, work):
    path = os.path.join(work, f"se_{name}.wav")
    if not os.path.exists(path):
        if name not in SE_RECIPES:
            return None
        _write_wav(path, SE_RECIPES[name]())
    return path


def make_bgm(kind, work):
    """ゆるいオルゴール風のループ（約10.7秒）。"""
    path = os.path.join(work, f"bgm_{kind}.wav")
    if os.path.exists(path):
        return path
    notes = {"C": [262, 330, 392, 523], "Am": [220, 262, 330, 440], "F": [175, 220, 262, 349], "G": [196, 247, 294, 392]}
    prog = ["C", "Am", "F", "G"] if kind != "night" else ["Am", "F", "C", "G"]
    beat = 60 / 90 / 2
    total = int(SR * beat * 8 * len(prog))
    buf = [0.0] * total
    pos = 0
    for ch in prog:
        arp = notes[ch] + notes[ch][2:0:-1] + [notes[ch][0] * 2, notes[ch][1]]
        for k in range(8):
            f = arp[k % len(arp)]
            seg = _tone(f, f, beat * 3, decay=3.5, harm=0.15, vol=0.25)
            for i, s in enumerate(seg):
                if pos + i < total:
                    buf[pos + i] += s
            pos += int(SR * beat)
    _write_wav(path, [s * 0.8 for s in buf])
    return path


# ---------- v3: 図解（数字は台本の値をそのまま描く） ----------
BG = (251, 246, 236)
INK = (40, 34, 50)
ACCENT = (226, 85, 122)


def _ft(font, size):
    return ImageFont.truetype(font, size)


def make_infographic(spec, assets, out_png, size, font):
    W, H = size
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title = spec.get("title", "")
    if title:
        tf = _ft(font, 64)
        tw = d.textlength(title, font=tf)
        d.text(((W - tw) / 2, 70), title, font=tf, fill=INK)
    kind = spec["type"]
    if kind == "grid":
        total, hit = spec["total"], spec["hit"]
        cols = spec.get("cols", 5)
        rows = math.ceil(total / cols)
        cell = min(300, int((W - 200) / cols), int((H - 380) / rows))
        x0 = (W - cell * cols) / 2
        y0 = 200
        base = Image.open(assets[spec["base"]]).convert("RGB")
        hiti = Image.open(assets[spec["hit_img"]]).convert("RGB")
        for i in range(total):
            src = hiti if i < hit else base
            t = src.copy()
            t.thumbnail((cell - 24, cell - 24))
            cx = int(x0 + (i % cols) * cell)
            cy = int(y0 + (i // cols) * cell)
            col = (255, 228, 236) if i < hit else (255, 255, 255)
            d.rounded_rectangle((cx + 6, cy + 6, cx + cell - 6, cy + cell - 6), radius=24, fill=col,
                                outline=ACCENT if i < hit else (200, 200, 200), width=6 if i < hit else 3)
            img.paste(t, (cx + (cell - t.width) // 2, cy + (cell - t.height) // 2))
    elif kind == "bars":
        items = spec["items"]
        vmax = spec.get("max") or max(v for _, v in items)
        unit = spec.get("unit", "")
        bf = _ft(font, 52)
        top = 230
        gap = min(150, int((H - 420) / max(1, len(items))))
        for i, (label, v) in enumerate(items):
            y = top + i * gap
            d.text((140, y), label, font=bf, fill=INK)
            bx, bw = 640, W - 640 - 320
            d.rounded_rectangle((bx, y, bx + bw, y + 70), radius=20, fill=(232, 226, 240))
            d.rounded_rectangle((bx, y, bx + max(30, int(bw * v / vmax)), y + 70), radius=20,
                                fill=ACCENT if i == spec.get("hi", -1) else (120, 110, 160))
            d.text((bx + bw + 30, y), f"{v:g}{unit}", font=bf, fill=INK)
    note = spec.get("note")
    if note:
        nf = _ft(font, 30)
        nw = d.textlength(note, font=nf)
        d.text(((W - nw) / 2, 155), note, font=nf, fill=(110, 110, 110))
    img.save(out_png)


# ---------- v3.1: 人間の取扱説明書（学習マップ）・トピック見出し・進捗表示 ----------
PAPER = (255, 253, 247)
LOCK = (226, 222, 232)
STAMP = (214, 52, 52)


def _stamp_layer(text, diam, font, angle=-14):
    lay = Image.new("RGBA", (diam + 40, diam + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    d.ellipse((20, 20, 20 + diam, 20 + diam), outline=STAMP + (235,), width=max(6, diam // 18))
    d.ellipse((20 + diam * 0.09, 20 + diam * 0.09, 20 + diam * 0.91, 20 + diam * 0.91), outline=STAMP + (200,), width=max(3, diam // 40))
    f = _ft(font, int(diam * (0.36 if len(text) <= 2 else 0.24)))
    tw = d.textlength(text, font=f)
    bb = d.textbbox((0, 0), text, font=f)
    d.text(((diam + 40 - tw) / 2, (diam + 40) / 2 - (bb[1] + bb[3]) / 2), text, font=f, fill=STAMP + (235,))
    return lay.rotate(angle, resample=Image.BICUBIC, expand=True)


def make_manual(spec, out_png, size, font):
    """取扱説明書の画面。mode: map（全ページの地図）/ memo（今回のページのメモ）"""
    W, H = size
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img, "RGBA")
    mode = spec.get("mode", "map")
    if mode == "map":
        title = spec.get("title", "人間の取扱説明書")
        tf = _ft(font, 60)
        tw = d.textlength(title, font=tf)
        d.text(((W - tw) / 2, 34), title, font=tf, fill=INK)
        chapters = spec["chapters"]
        pages = spec["pages"]
        cw, gin, gout = 150, 18, 44
        total = sum(len(c["pages"]) for c in chapters)
        width = total * cw + sum(len(c["pages"]) - 1 for c in chapters) * gin + (len(chapters) - 1) * gout
        x = (W - width) / 2
        hf, pf, tf2, qf, rf = _ft(font, 30), _ft(font, 32), _ft(font, 34), _ft(font, 110), _ft(font, 28)
        for c in chapters:
            n = len(c["pages"])
            gw = n * cw + (n - 1) * gin
            hb = (x, 140, x + gw, 214)
            sw = c.get("switch")
            d.rounded_rectangle(hb, radius=18, fill=(255, 255, 255), outline=INK, width=3)
            name = c["name"]
            nw = d.textlength(name, font=hf)
            lamp = 0 if sw is None else 44
            tx = x + (gw - nw - lamp) / 2
            d.text((tx, 158), name, font=hf, fill=INK)
            if sw is not None:
                cx, cy = tx + nw + 28, 177
                if sw:
                    d.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=(255, 214, 64, 110))
                    d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=(255, 196, 40), outline=INK, width=2)
                else:
                    d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=(160, 158, 170), outline=INK, width=2)
            for k, no in enumerate(c["pages"]):
                pg = pages[str(no)]
                st = pg.get("state", "lock")
                cx0 = x + k * (cw + gin)
                box = (cx0, 250, cx0 + cw, 640)
                if st == "lock" or st == "next":
                    d.rounded_rectangle(box, radius=16, fill=LOCK, outline=(150, 146, 160) if st == "lock" else ACCENT,
                                        width=3 if st == "lock" else 5)
                    q = "？"
                    qw = d.textlength(q, font=qf)
                    d.text((cx0 + (cw - qw) / 2, 380), q, font=qf, fill=(170, 166, 180))
                else:
                    d.rounded_rectangle(box, radius=16, fill=PAPER, outline=ACCENT if st == "now" else INK,
                                        width=8 if st == "now" else 3)
                    y = 340
                    for ln in wrap_ja(pg["title"], 4):
                        lw = d.textlength(ln, font=tf2)
                        d.text((cx0 + (cw - lw) / 2, y), ln, font=tf2, fill=INK)
                        y += 46
                pl = f"p.{no}"
                plw = d.textlength(pl, font=pf)
                d.text((cx0 + (cw - plw) / 2, 268), pl, font=pf, fill=INK if st != "lock" else (140, 136, 150))
                if st in ("now", "next"):
                    rb = "今回" if st == "now" else "次回"
                    rw = d.textlength(rb, font=rf)
                    d.rounded_rectangle((cx0 + (cw - rw) / 2 - 16, 226, cx0 + (cw + rw) / 2 + 16, 266), radius=12,
                                        fill=ACCENT if st == "now" else (120, 110, 160))
                    d.text((cx0 + (cw - rw) / 2, 230), rb, font=rf, fill=(255, 255, 255))
                if st == "done":
                    lay = _stamp_layer("済", 96, font)
                    img.paste(lay, (int(cx0 + cw / 2 - lay.width / 2), 520), lay)
                    d = ImageDraw.Draw(img, "RGBA")
            x += gw + gout
        cap = spec.get("caption")
        if cap:
            cf = _ft(font, 42)
            cwid = d.textlength(cap, font=cf)
            d.text(((W - cwid) / 2, 672), cap, font=cf, fill=INK)
        mnote = spec.get("note")
        if mnote:
            mf2 = _ft(font, 28)
            mw2 = d.textlength(mnote, font=mf2)
            d.text(((W - mw2) / 2, 742), mnote, font=mf2, fill=(120, 114, 130))
        prog = spec.get("progress")
        if prog:
            pf2 = _ft(font, 32)
            pw = d.textlength(prog, font=pf2)
            d.text((W - pw - 60, 52), prog, font=pf2, fill=(110, 104, 120))
    else:
        title = spec.get("title", "")
        tf = _ft(font, 64)
        tw = d.textlength(title, font=tf)
        d.text(((W - tw) / 2, 40), title, font=tf, fill=INK)
        sub = spec.get("sub", "")
        if sub:
            sf = _ft(font, 36)
            sw = d.textlength(sub, font=sf)
            d.text(((W - sw) / 2, 124), sub, font=sf, fill=(110, 104, 120))
        memos = spec["memos"]
        cur = spec.get("current", 0)
        nf, mf, qf = _ft(font, 54), _ft(font, 44), _ft(font, 60)
        sw_, sh_ = 820, 290
        xs = [(W - 2 * sw_ - 60) / 2, (W - 2 * sw_ - 60) / 2 + sw_ + 60]
        for i, m in enumerate(memos):
            x0, y0 = xs[i % 2], 200 + (i // 2) * (sh_ + 30)
            shown = m.get("open", False)
            box = (x0, y0, x0 + sw_, y0 + sh_)
            if shown:
                d.rounded_rectangle(box, radius=24, fill=PAPER, outline=ACCENT if i + 1 == cur else INK,
                                    width=8 if i + 1 == cur else 3)
            else:
                d.rounded_rectangle(box, radius=24, fill=LOCK, outline=ACCENT if i + 1 == cur else (150, 146, 160),
                                    width=8 if i + 1 == cur else 3)
            num = "①②③④⑤⑥"[i]
            d.text((x0 + 30, y0 + 24), num, font=nf, fill=ACCENT if shown or i + 1 == cur else (150, 146, 160))
            if shown:
                y = y0 + 40
                for ln in [w for para in m["text"].split("\n") for w in wrap_ja(para, 15)]:
                    d.text((x0 + 110, y), ln, font=mf, fill=INK)
                    y += 62
            else:
                q = m.get("hint") or "？？？"
                d.text((x0 + 110, y0 + 40), q, font=qf if q == "？？？" else mf, fill=(150, 146, 160))
        if spec.get("stamp"):
            lay = _stamp_layer(spec["stamp"], 240, font, angle=-16)
            img.paste(lay, (int(W / 2 - lay.width / 2), int(515 - lay.height / 2)), lay)
    img.save(out_png)


def compose_topic(bg_png, spec, out_png, size, font):
    """トピックの見出し（約1.5秒）。今回のページの何個目のメモかを出す。"""
    W, H = size
    base = fit(bg_png, size).filter(ImageFilter.GaussianBlur(16)) if bg_png else Image.new("RGB", size, (60, 60, 80))
    d = ImageDraw.Draw(base, "RGBA")
    d.rectangle((0, 0, W, H), fill=(28, 24, 38, 170))
    lab = spec.get("label", "")
    lf = _ft(font, 40)
    lw = d.textlength(lab, font=lf)
    d.text(((W - lw) / 2, 250), lab, font=lf, fill=(255, 220, 120))
    of, cur = spec.get("of", 4), spec.get("memo", 1)
    r, gap = 22, 70
    x0 = W / 2 - (of - 1) * gap / 2
    for k in range(1, of + 1):
        cx = x0 + (k - 1) * gap
        if k < cur:
            d.ellipse((cx - r, 340 - r, cx + r, 340 + r), fill=(255, 220, 120))
        elif k == cur:
            d.ellipse((cx - r - 6, 340 - r - 6, cx + r + 6, 340 + r + 6), fill=ACCENT, outline=(255, 255, 255), width=4)
        else:
            d.ellipse((cx - r, 340 - r, cx + r, 340 + r), outline=(255, 255, 255, 200), width=4)
    big = "メモ" + "①②③④⑤⑥"[cur - 1]
    bf = _ft(font, 96)
    bw = d.textlength(big, font=bf)
    d.text(((W - bw) / 2, 400), big, font=bf, fill=(255, 255, 255))
    tf = _ft(font, 76)
    y = 560
    for ln in wrap_ja(spec["title"], 20):
        tw = d.textlength(ln, font=tf)
        d.text(((W - tw) / 2, y), ln, font=tf, fill=(255, 255, 255), stroke_width=5, stroke_fill=(20, 20, 20))
        y += 100
    base.save(out_png)


def draw_hud(d, hud, font):
    """左上の小さな進捗表示。返り値は表示の下端（y）と右端（x）。"""
    f = _ft(font, 30)
    parts = []
    txt = f"取説 p.{hud['page']}"
    w = d.textlength(txt, font=f)
    of, cur = hud.get("of", 0), hud.get("memo", 0)
    dots = of * 30 if of else 0
    day = hud.get("day")
    dtxt = f"Day {day}/{hud.get('days', 100)}" if day else ""
    dw = d.textlength(dtxt, font=f) + 150 if day else 0
    x0, y0, h = 30, 24, 56
    width = 24 + w + (20 + dots if of else 0) + (30 + dw if day else 0) + 20
    d.rounded_rectangle((x0, y0, x0 + width, y0 + h), radius=28, fill=(40, 34, 50, 215))
    x = x0 + 24
    d.text((x, y0 + 10), txt, font=f, fill=(255, 255, 255))
    x += w + 20
    for k in range(1, of + 1):
        cx, cy = x + 12, y0 + h / 2
        if k < cur:
            d.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), fill=(255, 220, 120))
        elif k == cur:
            d.ellipse((cx - 11, cy - 11, cx + 11, cy + 11), fill=ACCENT, outline=(255, 255, 255), width=3)
        else:
            d.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), outline=(255, 255, 255, 200), width=3)
        x += 30
    if day:
        x += 10
        d.line((x, y0 + 12, x, y0 + h - 12), fill=(255, 255, 255, 120), width=2)
        x += 20
        d.text((x, y0 + 10), dtxt, font=f, fill=(255, 255, 255))
        x += d.textlength(dtxt, font=f) + 16
        bw = 110
        d.rounded_rectangle((x, y0 + 22, x + bw, y0 + 34), radius=6, fill=(255, 255, 255, 70))
        d.rounded_rectangle((x, y0 + 22, x + max(8, bw * day / hud.get("days", 100)), y0 + 34), radius=6, fill=(255, 220, 120))
    return y0 + h, x0 + width


# ---------- v3: 字幕・テロップのオーバーレイ（透明PNG） ----------
def compose_overlay(name, color, text, telop, tstyle, note, out_png, size, font, credit, show_sub=True, mid=False, hud=None):
    W, H = size
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    short = H > W
    left_bottom, left_right = 0, 0
    if hud:
        left_bottom, left_right = draw_hud(d, hud, font)
    note_y = 24 if not hud else left_bottom + 12
    if note:
        left_right = max(left_right, 30 + d.textlength(note, font=_ft(font, 28)) + 40)
        left_bottom = note_y + 46
    if show_sub and text:
        fs = 54 if short else 46
        per_line = 15 if short else 32
        lines = wrap_ja(text, per_line)
        lh = int(fs * 1.35)
        bh = lh * len(lines) + 44
        top = H - bh - (150 if short else 60)
        box = (120, top, W - 120, top + bh)
        d.rounded_rectangle(box, radius=26, fill=(255, 255, 255, 232), outline=(30, 30, 30, 255), width=4)
        f = _ft(font, fs)
        for i, line in enumerate(lines):
            tw = d.textlength(line, font=f)
            d.text(((W - tw) / 2, top + 22 + i * lh), line, font=f, fill=(25, 25, 25))
        if name:
            nf = _ft(font, int(fs * 0.68))
            nw = d.textlength(name, font=nf)
            tag = (box[0] + 30, box[1] - int(fs * 0.62), box[0] + 30 + nw + 40, box[1] + int(fs * 0.38))
            d.rounded_rectangle(tag, radius=18, fill=color, outline=(30, 30, 30, 255), width=4)
            d.text((tag[0] + 20, tag[1] + 5), name, font=nf, fill=(25, 25, 25))
    if telop:
        if tstyle == "num":
            tf = _ft(font, 120 if not short else 100)
            lines = telop.split("\n")
            y = 60 if not mid else int(H * 0.52)
            if not mid and left_bottom:
                y = max(y, left_bottom + 10)
            for ln in lines:
                tw = d.textlength(ln, font=tf)
                d.text(((W - tw) / 2, y), ln, font=tf, fill=(255, 214, 64), stroke_width=12, stroke_fill=(40, 30, 40))
                y += int(tf.size * 1.15)
        else:
            tf = _ft(font, 72 if not short else 64)
            tw = d.textlength(telop, font=tf)
            bx0 = W - tw - 140
            ty = 50 if not mid else int(H * 0.56)
            if not mid and left_bottom and bx0 < left_right + 20:
                ty = left_bottom + 16
            fill = (226, 60, 90, 240) if tstyle == "tsukkomi" else (40, 34, 50, 230)
            d.rounded_rectangle((bx0, ty, W - 60, ty + tf.size + 40), radius=20, fill=fill)
            d.text((bx0 + 40, ty + 16), telop, font=tf, fill=(255, 255, 255))
    if note:
        nf = _ft(font, 28)
        nw = d.textlength(note, font=nf)
        d.rounded_rectangle((30, note_y, 30 + nw + 40, note_y + 46), radius=10, fill=(255, 255, 255, 210))
        d.text((50, note_y + 6), note, font=nf, fill=(90, 90, 90))
    if credit:
        d.text((30, H - 40), credit, font=_ft(font, 22), fill=(80, 80, 80, 255))
    ov.save(out_png)


FOCUS = {"center": (0.5, 0.5), "left": (0.28, 0.45), "right": (0.72, 0.45), "top": (0.5, 0.3),
         "bottom": (0.5, 0.7), "leftbottom": (0.28, 0.62), "rightbottom": (0.72, 0.62)}


def make_shot(src_png, shot, out_png, size):
    """カメラ位置（ズーム・注目点）を決めた静止画を作る。"""
    W, H = size
    base = fit(src_png, size)
    z = float(shot.get("zoom", 1.0))
    if z > 1.0:
        fx, fy = FOCUS.get(shot.get("focus", "center"), (0.5, 0.5))
        cw, ch = W / z, H / z
        x = min(max(fx * W - cw / 2, 0), W - cw)
        y = min(max(fy * H - ch / 2, 0), H - ch)
        base = base.crop((int(x), int(y), int(x + cw), int(y + ch))).resize((W, H), Image.LANCZOS)
    base.save(out_png)


def render(ep_dir, mock):
    ep_dir = os.path.abspath(ep_dir)
    pdir = os.path.dirname(os.path.dirname(ep_dir))
    with open(os.path.join(pdir, "world.json"), encoding="utf-8") as f:
        world = json.load(f)
    with open(os.path.join(ep_dir, "episode.json"), encoding="utf-8") as f:
        ep = json.load(f)
    fmt = ep.get("format", "short")
    W, H, aspect_str, aspect_enum = SIZES[fmt]
    size = (W, H)
    font = find_font()
    work = os.path.join(ep_dir, "build")
    os.makedirs(work, exist_ok=True)
    chars = world["characters"]
    narrator = world.get("narrator", {"name": "", "voice": {"speaker": "剣崎雌雄"}})
    speed = ep.get("speed", world.get("speed", 1.1))
    voices = Voices(mock)
    fx_on = ep.get("v", 2) >= 3

    used = set()
    for sc in ep["scenes"]:
        for ln in sc["lines"]:
            if ln.get("text"):
                used.add(ln["who"])
    names = []
    for who in sorted(used):
        v = (narrator if who == "narrator" else chars[who])["voice"]
        names.append(v["speaker"])
    credit = "VOICEVOX:" + "／".join(dict.fromkeys(names))

    def gen(prompt_scene, chs, out, plain_bg=False):
        refs = [r for r in (fetch_ref(pdir, c, chars[c]) for c in chs) if r]
        if os.path.exists(out):
            return
        who = "、".join(f"{chars[c]['name']}（{chars[c]['desc']}）" for c in chs)
        prompt = (f"{world['style']}。"
                  + (f"登場キャラクター：{who}。添付画像は各キャラクターの見た目の基準です。顔・色・体型・服装を変えずに、同じ画風で描いてください。" if chs else "")
                  + f"場面：{prompt_scene}。"
                  + ("背景は真っ白で、キャラクター1体だけを中央に全身で描く。" if plain_bg else f"{aspect_str}の画面いっぱいに描く。")
                  + "画像の中に文字・吹き出し・ロゴ・字幕は入れない。")
        if mock:
            mock_image(prompt_scene, out, size if not plain_bg else (600, 600), font, refs)
        else:
            gemini_image(prompt, refs, out, aspect_enum if not plain_bg else "ASPECT_RATIO_ONE_BY_ONE",
                         aspect_str if not plain_bg else "1:1")

    # 図解用の素材（キャラクター単体の絵）
    assets = {}
    for aname, a in ep.get("assets", {}).items():
        out = os.path.join(work, f"asset_{aname}.png")
        log(f"素材 {aname}")
        gen(a["image"], a.get("chars", []), out, plain_bg=True)
        assets[aname] = out

    se_cache = {}
    segments = []
    last_img = None
    ids = {}
    hud = None
    prev_root = os.path.join(os.path.dirname(os.path.dirname(pdir)), "prev", str(ep.get("prev_run", "")))
    for i, sc in enumerate(ep["scenes"], 1):
        log(f"場面 {i}/{len(ep['scenes'])}")
        raw = os.path.join(work, f"s{i:02d}_raw.png")
        card = sc.get("card")
        if sc.get("endcard"):
            ec = ep["endcard"]
            card = {"kind": "end", "title": ec["title"], "sub": ec.get("sub", "続きは本編で")}
        if "hud" in sc:
            hud = sc["hud"] or None
        if sc.get("topic"):
            src = os.path.join(work, f"s{i:02d}_topic.png")
            compose_topic(last_img, sc["topic"], src, size, font)
            card = {"kind": "topic"}
        elif sc.get("manual"):
            src = os.path.join(work, f"s{i:02d}_manual.png")
            make_manual(sc["manual"], src, size, font)
        elif card:
            src = os.path.join(work, f"s{i:02d}_card.png")
            compose_card(last_img, card.get("kind", "title"), card["title"], card.get("sub", ""),
                         world["title"], src, size, font, credit)
        elif sc.get("infographic"):
            src = os.path.join(work, f"s{i:02d}_info.png")
            make_infographic(sc["infographic"], assets, src, size, font)
        elif sc.get("reuse"):
            src = ids[sc["reuse"]]
        else:
            if sc.get("prev") and not os.path.exists(raw):
                pp = os.path.join(prev_root, sc["prev"])
                if os.path.exists(pp):
                    log(f"前回の画像を使い回し: {sc['prev']}")
                    Image.open(pp).save(raw)
            gen(sc["image"], sc.get("chars", []), raw)
            src = raw
            last_img = raw
        if sc.get("id"):
            ids[sc["id"]] = src
        for j, ln in enumerate(sc["lines"], 1):
            tag = f"s{i:02d}_{j:02d}"
            wav = os.path.join(work, f"{tag}.wav")
            seg = os.path.join(work, f"{tag}.mp4")
            who = ln["who"]
            info = narrator if who == "narrator" else chars[who]
            text = ln.get("text", "")
            if text:
                voices.synth(text, info["voice"], wav, speed)
                dur = seconds(wav) + ln.get("pause", 0.15)
            else:
                dur = ln.get("pause", 1.0)
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                "anullsrc=r=24000:cl=mono", "-t", f"{dur:.2f}", wav], check=True)
            subtitle = ln.get("sub", text)
            if not fx_on:
                frame = os.path.join(work, f"{tag}.png")
                base = fit(src, size).convert("RGBA")
                ovp = os.path.join(work, f"{tag}_ov.png")
                compose_overlay(info.get("name", ""), info.get("color", "#FFE38A"), subtitle if not card else "",
                                None, None, None, ovp, size, font, None if card else credit)
                Image.alpha_composite(base, Image.open(ovp)).convert("RGB").save(frame)
                vf_in = ["-loop", "1", "-i", frame]
                filt = "[0:v]format=yuv420p[v]"
            else:
                shot = ln.get("shot") or sc.get("shot") or {}
                shotp = os.path.join(work, f"{tag}_shot.png")
                make_shot(src, shot, shotp, size)
                ovp = os.path.join(work, f"{tag}_ov.png")
                show_sub = bool(subtitle) and not (card and ln.get("sub", None) == "")
                compose_overlay(info.get("name", "") if text else "", info.get("color", "#FFE38A"),
                                subtitle if show_sub else "", ln.get("telop"), ln.get("telop_style", "tsukkomi"),
                                ln.get("note") or sc.get("note"), ovp, size, font, credit,
                                mid=bool(sc.get("infographic") or card or sc.get("manual")),
                                hud=None if (card or sc.get("infographic") or sc.get("manual") or sc.get("nohud")) else hud)
                frames = max(1, int(round(dur * 30)))
                move = shot.get("move", "none" if card or sc.get("infographic") or sc.get("manual") else "in")
                if move == "in":
                    zexpr = f"1+0.035*on/{frames}"
                elif move == "out":
                    zexpr = f"1.035-0.035*on/{frames}"
                else:
                    zexpr = "1"
                vf_in = ["-i", shotp, "-loop", "1", "-i", ovp]
                filt = (f"[0:v]scale=3840:2160,zoompan=z='{zexpr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                        f":d={frames}:s={W}x{H}:fps=30[bg];[bg][1:v]overlay=0:0:shortest=1,format=yuv420p[v]")
            audio_in = ["-i", wav]
            se = ln.get("se") if fx_on else None
            if se:
                sp = se_cache.get(se) or make_se(se, work)
                se_cache[se] = sp
            if se and sp:
                audio_in += ["-i", sp]
                ai = len([x for x in vf_in if x == "-i"])
                filt += f";[{ai}:a][{ai+1}:a]amix=inputs=2:duration=first:normalize=0,apad[a]"
            else:
                ai = len([x for x in vf_in if x == "-i"])
                filt += f";[{ai}:a]apad[a]"
            cmd = (["ffmpeg", "-y", "-loglevel", "error"] + vf_in + audio_in +
                   ["-filter_complex", filt, "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}", "-r", "30",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", seg])
            subprocess.run(cmd, check=True)
            segments.append(seg)

    lst = os.path.join(work, "concat.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{s}'\n" for s in segments)
    out = os.path.join(ep_dir, "video.mp4")
    bgm = ep.get("bgm") if fx_on else None
    if bgm:
        tmp = os.path.join(work, "voice.mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                        "-c", "copy", tmp], check=True)
        bp = make_bgm(bgm, work)
        vol = ep.get("bgm_volume", 0.18)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp, "-stream_loop", "-1", "-i", bp,
                        "-filter_complex", f"[1:a]volume={vol}[b];[0:a][b]amix=inputs=2:duration=first:normalize=0[a]",
                        "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-ar", "44100", "-ac", "2", out],
                       check=True)
    else:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                        "-c", "copy", out], check=True)
    log(f"完成: {out}（{seconds(out):.1f}秒）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("episode_dir")
    ap.add_argument("--mock", action="store_true", help="API を使わずにダミーの音声・画像で動作確認する")
    a = ap.parse_args()
    render(a.episode_dir, a.mock)
"""会話劇（複数キャラクター）の動画を自動生成するスクリプト（v3：カメラワーク・テロップ・効果音・BGM・図解に対応）。

使い方:
  python pipeline/render_v3.py projects/shinigami/episodes/s01-trailer
  python pipeline/render_v3.py projects/shinigami/episodes/s01-trailer --mock

構成:
  projects/<企画>/world.json                 世界観・キャラクター・声の設定
  projects/<企画>/episodes/<話>/episode.json  台本（場面ごとの絵の指示とセリフ）

環境変数:
  GEMINI_API_KEY      Gemini API キー（--mock のときは不要）
  GEMINI_IMAGE_MODEL  画像生成モデル（既定: gemini-3.1-flash-image）
  VOICEVOX_URL        VOICEVOX エンジンの URL（既定: http://localhost:50021）
"""
import argparse
import base64
import glob
import json
import os
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOICEVOX_URL = os.environ.get("VOICEVOX_URL", "http://localhost:50021")
GEMINI_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image")
SIZES = {"short": (1080, 1920, "9:16", "ASPECT_RATIO_NINE_BY_SIXTEEN"),
         "long": (1920, 1080, "16:9", "ASPECT_RATIO_SIXTEEN_BY_NINE")}


def log(msg):
    print(msg, flush=True)


def find_font():
    for p in ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
              "/usr/share/fonts/**/NotoSansCJK*Bold*.tt*", "/usr/share/fonts/**/*CJK*.tt*"]:
        hits = sorted(glob.glob(p, recursive=True))
        if hits:
            return hits[0]
    sys.exit("日本語フォントが見つかりません（fonts-noto-cjk をインストールしてください）")


def http(url, data=None, headers=None, method="POST", timeout=180):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------- 音声（VOICEVOX） ----------
class Voices:
    def __init__(self, mock):
        self.mock = mock
        self.table = {}
        if not mock:
            for sp in json.loads(http(f"{VOICEVOX_URL}/speakers", method="GET")):
                for st in sp["styles"]:
                    self.table.setdefault(sp["name"], {})[st["name"]] = st["id"]

    def resolve(self, voice):
        if self.mock:
            return 0
        if "id" in voice:
            return voice["id"]
        styles = self.table.get(voice["speaker"])
        if not styles:
            log(f"  注意: 話者「{voice['speaker']}」が見つからないため、ずんだもんで代用します")
            styles = self.table.get("ずんだもん") or next(iter(self.table.values()))
        return styles.get(voice.get("style", "ノーマル"), next(iter(styles.values())))

    def synth(self, text, voice, out_wav, speed):
        if self.mock:
            secs = max(1.2, len(text) / 7.0)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "anullsrc=r=24000:cl=mono", "-t", f"{secs:.2f}", out_wav], check=True)
            return
        sid = self.resolve(voice)
        q = urllib.parse.urlencode({"text": text, "speaker": sid})
        query = json.loads(http(f"{VOICEVOX_URL}/audio_query?{q}", data=b""))
        query["speedScale"] = voice.get("speed", speed)
        query["pitchScale"] = voice.get("pitch", 0.0)
        query["intonationScale"] = voice.get("intonation", 1.0)
        query["prePhonemeLength"] = 0.05
        query["postPhonemeLength"] = 0.15
        wav = http(f"{VOICEVOX_URL}/synthesis?speaker={sid}", data=json.dumps(query).encode(),
                   headers={"Content-Type": "application/json"})
        with open(out_wav, "wb") as f:
            f.write(wav)


def seconds(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


# ---------- キャラクターの基準画像 ----------
def fetch_ref(pdir, cid, ch):
    """基準画像を projects/<企画>/refs/<id>.png に用意する（なければ URL から取得）。"""
    path = os.path.join(pdir, "refs", f"{cid}.png")
    if os.path.exists(path):
        return path
    url = ch.get("ref_url")
    if not url:
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    log(f"  基準画像を取得: {ch['name']}")
    data = http(url, method="GET", headers={"User-Agent": "Mozilla/5.0"})
    if not data.startswith(b"\x89PNG"):
        sys.exit(f"{ch['name']} の基準画像を取得できませんでした（PNG ではありません）: {url}")
    with open(path, "wb") as f:
        f.write(data)
    return path


# ---------- 画像（Gemini API） ----------
def gemini_image(prompt, refs, out_png, aspect_enum, aspect_str):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        sys.exit("GEMINI_API_KEY が設定されていません")
    parts = [{"text": prompt}]
    for r in refs:
        with open(r, "rb") as f:
            parts.append({"inline_data": {"mime_type": "image/png",
                                          "data": base64.b64encode(f.read()).decode()}})
    configs = [{"responseFormat": {"image": {"aspectRatio": aspect_enum}}},
               {"imageConfig": {"aspectRatio": aspect_str}}, None]
    url = f"https://generativelanguage.googleapis.com/v1/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    res, attempt = None, 0
    while res is None:
        body = {"contents": [{"parts": parts}]}
        if configs[0]:
            body["generationConfig"] = configs[0]
        try:
            res = json.loads(http(url, json.dumps(body).encode(), headers))
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:800]
            if e.code == 400 and len(configs) > 1:
                log(f"  画像サイズの指定方法を変えて再試行します: {detail[:200]}")
                configs.pop(0)
                continue
            if e.code in (402, 429) and ("limit: 0" in detail or e.code == 402):
                sys.exit("Gemini API のクレジットまたは支払い設定を確認してください。\n" + detail)
            if e.code in (429, 500, 503) and attempt < 3:
                attempt += 1
                time.sleep(15 * attempt)
                continue
            sys.exit(f"Gemini API エラー {e.code}: {detail}")
    for cand in res.get("candidates", []):
        for p in cand.get("content", {}).get("parts", []):
            d = p.get("inlineData") or p.get("inline_data")
            if d and not p.get("thought"):
                with open(out_png, "wb") as f:
                    f.write(base64.b64decode(d["data"]))
                return
    sys.exit(f"画像が返りませんでした: {json.dumps(res)[:500]}")


def mock_image(text, out_png, size, font, refs):
    W, H = size
    img = Image.new("RGB", (W, H), (250, 246, 238))
    x = 40
    for r in refs:
        t = Image.open(r).convert("RGB")
        t.thumbnail((W // 2 - 60, H // 3))
        img.paste(t, (x, H // 6))
        x += t.width + 20
    d = ImageDraw.Draw(img)
    d.multiline_text((60, H // 2), textwrap.fill(text, 16), font=ImageFont.truetype(font, 44),
                     fill=(80, 80, 80), spacing=14)
    img.save(out_png)


# ---------- 画面の合成 ----------
NO_HEAD = "ー、。，．！？!?」』）)…ぁぃぅぇぉっゃゅょァィゥェォッャュョ"


def wrap_ja(text, n):
    """日本語向けの折り返し。句読点や小さい文字が行頭に来ないようにする。"""
    lines, cur = [], ""
    for ch in text:
        if len(cur) >= n and ch not in NO_HEAD:
            lines.append(cur)
            cur = ""
        cur += ch
    if cur:
        lines.append(cur)
    return lines


def fit(src, size):
    W, H = size
    im = Image.open(src).convert("RGB")
    s = max(W / im.width, H / im.height)
    im = im.resize((int(im.width * s), int(im.height * s)))
    base = Image.new("RGB", (W, H), "white")
    base.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
    return base


def compose_card(bg_png, kind, title, sub, series, out_png, size, font, credit):
    """カード画面。kind: end（続きは本編で）/ title（タイトル）/ point（健康のポイント）"""
    W, H = size
    short = H > W
    if bg_png:
        base = fit(bg_png, size).filter(ImageFilter.GaussianBlur(14))
    else:
        base = Image.new("RGB", size, (60, 60, 80))
    d = ImageDraw.Draw(base, "RGBA")
    if kind == "point":
        d.rectangle((0, 0, W, H), fill=(255, 250, 240, 170))
        paras = title.split("\n")
        many = len(paras) > 1
        tf = ImageFont.truetype(font, (56 if short else 52) if many else (76 if short else 68))
        lines = [l for p in paras for l in wrap_ja(p, (15 if short else 26) if many else (11 if short else 18))]
        lh = int(tf.size * 1.35)
        ph = lh * len(lines) + 160
        top = int(H * (0.18 if short else 0.12))
        panel = (60, top, W - 60, top + ph)
        d.rounded_rectangle(panel, radius=40, fill=(255, 255, 255, 250), outline=(30, 30, 30, 255), width=8)
        y = top + 50
        for line in lines:
            tw = d.textlength(line, font=tf)
            d.text(((W - tw) / 2, y), line, font=tf, fill=(30, 30, 30))
            y += lh
        if sub:
            sf = ImageFont.truetype(font, 32)
            sw = d.textlength(sub, font=sf)
            d.text(((W - sw) / 2, y + 20), sub, font=sf, fill=(110, 110, 110))
    else:
        d.rectangle((0, 0, W, H), fill=(20, 20, 30, 150))
        tf = ImageFont.truetype(font, 78 if short else 76)
        lines = wrap_ja(title, 12 if short else 20)
        y = int(H * (0.30 if short else 0.30))
        sf = ImageFont.truetype(font, 44)
        sw = d.textlength(series, font=sf)
        d.text(((W - sw) / 2, y - 110), series, font=sf, fill=(255, 220, 120))
        for line in lines:
            tw = d.textlength(line, font=tf)
            d.text(((W - tw) / 2, y), line, font=tf, fill="white", stroke_width=6, stroke_fill=(20, 20, 20))
            y += int(tf.size * 1.3)
        if sub and kind == "end":
            bf = ImageFont.truetype(font, 64)
            bw = d.textlength(sub, font=bf)
            by = y + 80
            d.rounded_rectangle(((W - bw) / 2 - 50, by - 20, (W + bw) / 2 + 50, by + 90), radius=50,
                                fill=(230, 60, 60, 255))
            bb = d.textbbox((0, 0), sub, font=bf)
            d.text(((W - bw) / 2, by + 35 - (bb[1] + bb[3]) / 2), sub, font=bf, fill="white")
        elif sub:
            bf = ImageFont.truetype(font, 48)
            bw = d.textlength(sub, font=bf)
            d.text(((W - bw) / 2, y + 40), sub, font=bf, fill=(255, 255, 255))
    if credit:
        d.text((30, H - 56), credit, font=ImageFont.truetype(font, 26),
               fill=(80, 80, 80) if kind == "point" else (220, 220, 220))
    base.save(out_png)



# ---------- v3: 効果音・BGM（外部素材なしで合成。差し替え可） ----------
import math
import random
import struct
import wave

SR = 24000


def _write_wav(path, samples):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, s)) * 30000)) for s in samples))


def _tone(f0, f1, dur, decay=6.0, vib=0.0, harm=0.25, vol=0.6):
    n = int(SR * dur)
    out, ph = [], 0.0
    for i in range(n):
        t = i / SR
        f = f0 + (f1 - f0) * (i / max(1, n - 1))
        if vib:
            f *= 1 + 0.06 * math.sin(2 * math.pi * vib * t)
        ph += 2 * math.pi * f / SR
        env = math.exp(-decay * t) * min(1.0, t * 200)
        out.append(vol * env * (math.sin(ph) + harm * math.sin(2 * ph)))
    return out


SE_RECIPES = {
    "pon": lambda: _tone(900, 500, 0.18, decay=18),
    "pi": lambda: _tone(1200, 1200, 0.09, decay=10, vol=0.35),
    "chan": lambda: [a + b for a, b in zip(_tone(1318, 1318, 0.7, decay=5), _tone(1760, 1760, 0.7, decay=6))],
    "don": lambda: _tone(110, 60, 0.35, decay=9, harm=0.6, vol=0.9),
    "boyon": lambda: _tone(260, 180, 0.55, decay=4, vib=9),
    "zun": lambda: _tone(330, 160, 0.8, decay=3, harm=0.4),
    "kira": lambda: [a + b for a, b in zip(_tone(2093, 2637, 0.4, decay=7, vol=0.3), _tone(2637, 3136, 0.4, decay=8, vol=0.25))],
    "suka": lambda: _tone(600, 300, 0.25, decay=12, vol=0.3),
}


def make_se(name, work):
    path = os.path.join(work, f"se_{name}.wav")
    if not os.path.exists(path):
        if name not in SE_RECIPES:
            return None
        _write_wav(path, SE_RECIPES[name]())
    return path


def make_bgm(kind, work):
    """ゆるいオルゴール風のループ（約10.7秒）。"""
    path = os.path.join(work, f"bgm_{kind}.wav")
    if os.path.exists(path):
        return path
    notes = {"C": [262, 330, 392, 523], "Am": [220, 262, 330, 440], "F": [175, 220, 262, 349], "G": [196, 247, 294, 392]}
    prog = ["C", "Am", "F", "G"] if kind != "night" else ["Am", "F", "C", "G"]
    beat = 60 / 90 / 2
    total = int(SR * beat * 8 * len(prog))
    buf = [0.0] * total
    pos = 0
    for ch in prog:
        arp = notes[ch] + notes[ch][2:0:-1] + [notes[ch][0] * 2, notes[ch][1]]
        for k in range(8):
            f = arp[k % len(arp)]
            seg = _tone(f, f, beat * 3, decay=3.5, harm=0.15, vol=0.25)
            for i, s in enumerate(seg):
                if pos + i < total:
                    buf[pos + i] += s
            pos += int(SR * beat)
    _write_wav(path, [s * 0.8 for s in buf])
    return path


# ---------- v3: 図解（数字は台本の値をそのまま描く） ----------
BG = (251, 246, 236)
INK = (40, 34, 50)
ACCENT = (226, 85, 122)


def _ft(font, size):
    return ImageFont.truetype(font, size)


def make_infographic(spec, assets, out_png, size, font):
    W, H = size
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title = spec.get("title", "")
    if title:
        tf = _ft(font, 64)
        tw = d.textlength(title, font=tf)
        d.text(((W - tw) / 2, 70), title, font=tf, fill=INK)
    kind = spec["type"]
    if kind == "grid":
        total, hit = spec["total"], spec["hit"]
        cols = spec.get("cols", 5)
        rows = math.ceil(total / cols)
        cell = min(300, int((W - 200) / cols), int((H - 380) / rows))
        x0 = (W - cell * cols) / 2
        y0 = 200
        base = Image.open(assets[spec["base"]]).convert("RGB")
        hiti = Image.open(assets[spec["hit_img"]]).convert("RGB")
        for i in range(total):
            src = hiti if i < hit else base
            t = src.copy()
            t.thumbnail((cell - 24, cell - 24))
            cx = int(x0 + (i % cols) * cell)
            cy = int(y0 + (i // cols) * cell)
            col = (255, 228, 236) if i < hit else (255, 255, 255)
            d.rounded_rectangle((cx + 6, cy + 6, cx + cell - 6, cy + cell - 6), radius=24, fill=col,
                                outline=ACCENT if i < hit else (200, 200, 200), width=6 if i < hit else 3)
            img.paste(t, (cx + (cell - t.width) // 2, cy + (cell - t.height) // 2))
    elif kind == "bars":
        items = spec["items"]
        vmax = spec.get("max") or max(v for _, v in items)
        unit = spec.get("unit", "")
        bf = _ft(font, 52)
        top = 230
        gap = min(150, int((H - 420) / max(1, len(items))))
        for i, (label, v) in enumerate(items):
            y = top + i * gap
            d.text((140, y), label, font=bf, fill=INK)
            bx, bw = 640, W - 640 - 320
            d.rounded_rectangle((bx, y, bx + bw, y + 70), radius=20, fill=(232, 226, 240))
            d.rounded_rectangle((bx, y, bx + max(30, int(bw * v / vmax)), y + 70), radius=20,
                                fill=ACCENT if i == spec.get("hi", -1) else (120, 110, 160))
            d.text((bx + bw + 30, y), f"{v:g}{unit}", font=bf, fill=INK)
    note = spec.get("note")
    if note:
        nf = _ft(font, 30)
        nw = d.textlength(note, font=nf)
        d.text(((W - nw) / 2, 155), note, font=nf, fill=(110, 110, 110))
    img.save(out_png)


# ---------- v3: 字幕・テロップのオーバーレイ（透明PNG） ----------
def compose_overlay(name, color, text, telop, tstyle, note, out_png, size, font, credit, show_sub=True, mid=False):
    W, H = size
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    short = H > W
    if show_sub and text:
        fs = 54 if short else 46
        per_line = 15 if short else 32
        lines = wrap_ja(text, per_line)
        lh = int(fs * 1.35)
        bh = lh * len(lines) + 44
        top = H - bh - (150 if short else 60)
        box = (120, top, W - 120, top + bh)
        d.rounded_rectangle(box, radius=26, fill=(255, 255, 255, 232), outline=(30, 30, 30, 255), width=4)
        f = _ft(font, fs)
        for i, line in enumerate(lines):
            tw = d.textlength(line, font=f)
            d.text(((W - tw) / 2, top + 22 + i * lh), line, font=f, fill=(25, 25, 25))
        if name:
            nf = _ft(font, int(fs * 0.68))
            nw = d.textlength(name, font=nf)
            tag = (box[0] + 30, box[1] - int(fs * 0.62), box[0] + 30 + nw + 40, box[1] + int(fs * 0.38))
            d.rounded_rectangle(tag, radius=18, fill=color, outline=(30, 30, 30, 255), width=4)
            d.text((tag[0] + 20, tag[1] + 5), name, font=nf, fill=(25, 25, 25))
    if telop:
        if tstyle == "num":
            tf = _ft(font, 120 if not short else 100)
            lines = telop.split("\n")
            y = 60 if not mid else int(H * 0.52)
            for ln in lines:
                tw = d.textlength(ln, font=tf)
                d.text(((W - tw) / 2, y), ln, font=tf, fill=(255, 214, 64), stroke_width=12, stroke_fill=(40, 30, 40))
                y += int(tf.size * 1.15)
        else:
            tf = _ft(font, 72 if not short else 64)
            tw = d.textlength(telop, font=tf)
            bx0 = W - tw - 140
            ty = 50 if not mid else int(H * 0.56)
            fill = (226, 60, 90, 240) if tstyle == "tsukkomi" else (40, 34, 50, 230)
            d.rounded_rectangle((bx0, ty, W - 60, ty + tf.size + 40), radius=20, fill=fill)
            d.text((bx0 + 40, ty + 16), telop, font=tf, fill=(255, 255, 255))
    if note:
        nf = _ft(font, 28)
        nw = d.textlength(note, font=nf)
        d.rounded_rectangle((30, 24, 30 + nw + 40, 24 + 46), radius=10, fill=(255, 255, 255, 210))
        d.text((50, 30), note, font=nf, fill=(90, 90, 90))
    if credit:
        d.text((30, H - 40), credit, font=_ft(font, 22), fill=(80, 80, 80, 255))
    ov.save(out_png)


FOCUS = {"center": (0.5, 0.5), "left": (0.28, 0.45), "right": (0.72, 0.45), "top": (0.5, 0.3),
         "bottom": (0.5, 0.7), "leftbottom": (0.28, 0.62), "rightbottom": (0.72, 0.62)}


def make_shot(src_png, shot, out_png, size):
    """カメラ位置（ズーム・注目点）を決めた静止画を作る。"""
    W, H = size
    base = fit(src_png, size)
    z = float(shot.get("zoom", 1.0))
    if z > 1.0:
        fx, fy = FOCUS.get(shot.get("focus", "center"), (0.5, 0.5))
        cw, ch = W / z, H / z
        x = min(max(fx * W - cw / 2, 0), W - cw)
        y = min(max(fy * H - ch / 2, 0), H - ch)
        base = base.crop((int(x), int(y), int(x + cw), int(y + ch))).resize((W, H), Image.LANCZOS)
    base.save(out_png)


def render(ep_dir, mock):
    ep_dir = os.path.abspath(ep_dir)
    pdir = os.path.dirname(os.path.dirname(ep_dir))
    with open(os.path.join(pdir, "world.json"), encoding="utf-8") as f:
        world = json.load(f)
    with open(os.path.join(ep_dir, "episode.json"), encoding="utf-8") as f:
        ep = json.load(f)
    fmt = ep.get("format", "short")
    W, H, aspect_str, aspect_enum = SIZES[fmt]
    size = (W, H)
    font = find_font()
    work = os.path.join(ep_dir, "build")
    os.makedirs(work, exist_ok=True)
    chars = world["characters"]
    narrator = world.get("narrator", {"name": "", "voice": {"speaker": "剣崎雌雄"}})
    speed = ep.get("speed", world.get("speed", 1.1))
    voices = Voices(mock)
    fx_on = ep.get("v", 2) >= 3

    used = set()
    for sc in ep["scenes"]:
        for ln in sc["lines"]:
            if ln.get("text"):
                used.add(ln["who"])
    names = []
    for who in sorted(used):
        v = (narrator if who == "narrator" else chars[who])["voice"]
        names.append(v["speaker"])
    credit = "VOICEVOX:" + "／".join(dict.fromkeys(names))

    def gen(prompt_scene, chs, out, plain_bg=False):
        refs = [r for r in (fetch_ref(pdir, c, chars[c]) for c in chs) if r]
        if os.path.exists(out):
            return
        who = "、".join(f"{chars[c]['name']}（{chars[c]['desc']}）" for c in chs)
        prompt = (f"{world['style']}。"
                  + (f"登場キャラクター：{who}。添付画像は各キャラクターの見た目の基準です。顔・色・体型・服装を変えずに、同じ画風で描いてください。" if chs else "")
                  + f"場面：{prompt_scene}。"
                  + ("背景は真っ白で、キャラクター1体だけを中央に全身で描く。" if plain_bg else f"{aspect_str}の画面いっぱいに描く。")
                  + "画像の中に文字・吹き出し・ロゴ・字幕は入れない。")
        if mock:
            mock_image(prompt_scene, out, size if not plain_bg else (600, 600), font, refs)
        else:
            gemini_image(prompt, refs, out, aspect_enum if not plain_bg else "ASPECT_RATIO_ONE_BY_ONE",
                         aspect_str if not plain_bg else "1:1")

    # 図解用の素材（キャラクター単体の絵）
    assets = {}
    for aname, a in ep.get("assets", {}).items():
        out = os.path.join(work, f"asset_{aname}.png")
        log(f"素材 {aname}")
        gen(a["image"], a.get("chars", []), out, plain_bg=True)
        assets[aname] = out

    se_cache = {}
    segments = []
    last_img = None
    ids = {}
    for i, sc in enumerate(ep["scenes"], 1):
        log(f"場面 {i}/{len(ep['scenes'])}")
        raw = os.path.join(work, f"s{i:02d}_raw.png")
        card = sc.get("card")
        if sc.get("endcard"):
            ec = ep["endcard"]
            card = {"kind": "end", "title": ec["title"], "sub": ec.get("sub", "続きは本編で")}
        if card:
            src = os.path.join(work, f"s{i:02d}_card.png")
            compose_card(last_img, card.get("kind", "title"), card["title"], card.get("sub", ""),
                         world["title"], src, size, font, credit)
        elif sc.get("infographic"):
            src = os.path.join(work, f"s{i:02d}_info.png")
            make_infographic(sc["infographic"], assets, src, size, font)
        elif sc.get("reuse"):
            src = ids[sc["reuse"]]
        else:
            gen(sc["image"], sc.get("chars", []), raw)
            src = raw
            last_img = raw
        if sc.get("id"):
            ids[sc["id"]] = src
        for j, ln in enumerate(sc["lines"], 1):
            tag = f"s{i:02d}_{j:02d}"
            wav = os.path.join(work, f"{tag}.wav")
            seg = os.path.join(work, f"{tag}.mp4")
            who = ln["who"]
            info = narrator if who == "narrator" else chars[who]
            text = ln.get("text", "")
            if text:
                voices.synth(text, info["voice"], wav, speed)
                dur = seconds(wav) + ln.get("pause", 0.15)
            else:
                dur = ln.get("pause", 1.0)
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                "anullsrc=r=24000:cl=mono", "-t", f"{dur:.2f}", wav], check=True)
            subtitle = ln.get("sub", text)
            if not fx_on:
                frame = os.path.join(work, f"{tag}.png")
                base = fit(src, size).convert("RGBA")
                ovp = os.path.join(work, f"{tag}_ov.png")
                compose_overlay(info.get("name", ""), info.get("color", "#FFE38A"), subtitle if not card else "",
                                None, None, None, ovp, size, font, None if card else credit)
                Image.alpha_composite(base, Image.open(ovp)).convert("RGB").save(frame)
                vf_in = ["-loop", "1", "-i", frame]
                filt = "[0:v]format=yuv420p[v]"
            else:
                shot = ln.get("shot") or sc.get("shot") or {}
                shotp = os.path.join(work, f"{tag}_shot.png")
                make_shot(src, shot, shotp, size)
                ovp = os.path.join(work, f"{tag}_ov.png")
                show_sub = bool(subtitle) and not (card and ln.get("sub", None) == "")
                compose_overlay(info.get("name", "") if text else "", info.get("color", "#FFE38A"),
                                subtitle if show_sub else "", ln.get("telop"), ln.get("telop_style", "tsukkomi"),
                                ln.get("note") or sc.get("note"), ovp, size, font, credit,
                                mid=bool(sc.get("infographic") or card))
                frames = max(1, int(round(dur * 30)))
                move = shot.get("move", "none" if card or sc.get("infographic") else "in")
                if move == "in":
                    zexpr = f"1+0.035*on/{frames}"
                elif move == "out":
                    zexpr = f"1.035-0.035*on/{frames}"
                else:
                    zexpr = "1"
                vf_in = ["-i", shotp, "-loop", "1", "-i", ovp]
                filt = (f"[0:v]scale=3840:2160,zoompan=z='{zexpr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                        f":d={frames}:s={W}x{H}:fps=30[bg];[bg][1:v]overlay=0:0:shortest=1,format=yuv420p[v]")
            audio_in = ["-i", wav]
            se = ln.get("se") if fx_on else None
            if se:
                sp = se_cache.get(se) or make_se(se, work)
                se_cache[se] = sp
            if se and sp:
                audio_in += ["-i", sp]
                ai = len([x for x in vf_in if x == "-i"])
                filt += f";[{ai}:a][{ai+1}:a]amix=inputs=2:duration=first:normalize=0,apad[a]"
            else:
                ai = len([x for x in vf_in if x == "-i"])
                filt += f";[{ai}:a]apad[a]"
            cmd = (["ffmpeg", "-y", "-loglevel", "error"] + vf_in + audio_in +
                   ["-filter_complex", filt, "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}", "-r", "30",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", seg])
            subprocess.run(cmd, check=True)
            segments.append(seg)

    lst = os.path.join(work, "concat.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{s}'\n" for s in segments)
    out = os.path.join(ep_dir, "video.mp4")
    bgm = ep.get("bgm") if fx_on else None
    if bgm:
        tmp = os.path.join(work, "voice.mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                        "-c", "copy", tmp], check=True)
        bp = make_bgm(bgm, work)
        vol = ep.get("bgm_volume", 0.18)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp, "-stream_loop", "-1", "-i", bp,
                        "-filter_complex", f"[1:a]volume={vol}[b];[0:a][b]amix=inputs=2:duration=first:normalize=0[a]",
                        "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-ar", "44100", "-ac", "2", out],
                       check=True)
    else:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                        "-c", "copy", out], check=True)
    log(f"完成: {out}（{seconds(out):.1f}秒）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("episode_dir")
    ap.add_argument("--mock", action="store_true", help="API を使わずにダミーの音声・画像で動作確認する")
    a = ap.parse_args()
    render(a.episode_dir, a.mock)
