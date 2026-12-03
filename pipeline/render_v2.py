"""会話劇（複数キャラクター）の動画を自動生成するスクリプト。

使い方:
  python pipeline/render_v2.py projects/shinigami/episodes/s01-trailer
  python pipeline/render_v2.py projects/shinigami/episodes/s01-trailer --mock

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


def compose_line(scene_png, name, color, text, out_png, size, font, credit):
    W, H = size
    base = fit(scene_png, size)
    d = ImageDraw.Draw(base, "RGBA")
    short = H > W
    fs = 60 if short else 52
    per_line = 15 if short else 30
    lines = wrap_ja(text, per_line)
    lh = int(fs * 1.35)
    top = int(H * (0.62 if short else 0.74))
    box = (50, top - 40, W - 50, top + lh * len(lines) + 30)
    d.rounded_rectangle(box, radius=28, fill=(255, 255, 255, 235), outline=(30, 30, 30, 255), width=5)
    f = ImageFont.truetype(font, fs)
    for i, line in enumerate(lines):
        tw = d.textlength(line, font=f)
        d.text(((W - tw) / 2, top + i * lh), line, font=f, fill=(25, 25, 25))
    if name:
        nf = ImageFont.truetype(font, int(fs * 0.7))
        nw = d.textlength(name, font=nf)
        tag = (box[0] + 30, box[1] - int(fs * 0.55), box[0] + 30 + nw + 44, box[1] + int(fs * 0.45))
        d.rounded_rectangle(tag, radius=20, fill=color, outline=(30, 30, 30, 255), width=4)
        d.text((tag[0] + 22, tag[1] + 6), name, font=nf, fill=(25, 25, 25))
    if credit:
        d.text((30, H - 56), credit, font=ImageFont.truetype(font, 26), fill=(80, 80, 80))
    base.save(out_png)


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

    used = set()
    for sc in ep["scenes"]:
        for ln in sc["lines"]:
            used.add(ln["who"])
    names = []
    for who in sorted(used):
        v = (narrator if who == "narrator" else chars[who])["voice"]
        names.append(v["speaker"])
    credit = "VOICEVOX:" + "／".join(dict.fromkeys(names))

    segments = []
    last_img = None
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
        else:
            refs = [r for r in (fetch_ref(pdir, c, chars[c]) for c in sc.get("chars", [])) if r]
            if not os.path.exists(raw):
                who = "、".join(f"{chars[c]['name']}（{chars[c]['desc']}）" for c in sc.get("chars", []))
                prompt = (f"{world['style']}。"
                          f"登場キャラクター：{who}。"
                          "添付画像は各キャラクターの見た目の基準です。顔・色・体型・服装を変えずに、同じ画風で描いてください。"
                          f"場面：{sc['image']}。"
                          f"{aspect_str}の画面いっぱいに描く。画像の中に文字・吹き出し・ロゴ・字幕は入れない。")
                if mock:
                    mock_image(sc["image"], raw, size, font, refs)
                else:
                    gemini_image(prompt, refs, raw, aspect_enum, aspect_str)
            src = raw
            last_img = raw
        for j, ln in enumerate(sc["lines"], 1):
            tag = f"s{i:02d}_{j:02d}"
            wav = os.path.join(work, f"{tag}.wav")
            frame = os.path.join(work, f"{tag}.png")
            seg = os.path.join(work, f"{tag}.mp4")
            who = ln["who"]
            info = narrator if who == "narrator" else chars[who]
            voices.synth(ln["text"], info["voice"], wav, speed)
            subtitle = ln.get("sub", ln["text"])
            if card and not subtitle:
                Image.open(src).save(frame)
            else:
                compose_line(src, info.get("name", ""), info.get("color", "#FFE38A"),
                             subtitle, frame, size, font, None if card else credit)
            dur = seconds(wav) + ln.get("pause", 0.15)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", frame, "-i", wav,
                            "-af", "apad", "-t", f"{dur:.2f}", "-r", "30", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", seg],
                           check=True)
            segments.append(seg)

    lst = os.path.join(work, "concat.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{s}'\n" for s in segments)
    out = os.path.join(ep_dir, "video.mp4")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-c", "copy", out], check=True)
    log(f"完成: {out}（{seconds(out):.1f}秒）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("episode_dir")
    ap.add_argument("--mock", action="store_true", help="API を使わずにダミーの音声・画像で動作確認する")
    a = ap.parse_args()
    render(a.episode_dir, a.mock)
