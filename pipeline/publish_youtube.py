"""YouTube への予約投稿（動画・タイトル・説明文・タグ・サムネイル）。

使い方:
  python pipeline/publish_youtube.py <エピソードのフォルダ> [--publish-at 2026-12-20T18:00:00+09:00] [--dry-run]

- エピソードのフォルダに publish.json（タイトル・説明文など）と video.mp4 が必要。
- 鍵は環境変数から読む: YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN（GitHub Secrets に登録）。
  鍵がない、または --dry-run のときは、説明文とサムネイルを作るだけでアップロードしない。
- 公開日時を指定すると「予約投稿」（その時刻までは非公開）。指定しないと「非公開」で上げる。
  どちらの場合も、公開前に YouTube Studio で確認・修正・取り消しができる。
"""
import argparse
import glob
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from render_v3 import find_font, fit, wrap_ja  # noqa: E402


def log(msg):
    print(msg, flush=True)


def summary(md):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(md + "\n")


def fmt_t(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def chapters_text(ep_dir, pub):
    """チャプター（YouTube の目次）。最初が 0:00・3個以上・各10秒以上でないと YouTube が無視する。"""
    p = os.path.join(ep_dir, "chapters.json")
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        chs = json.load(f)
    items = [{"t": 0, "title": pub.get("first_chapter", "オープニング")}] + [c for c in chs if c["t"] >= 10]
    items += pub.get("extra_chapters", [])
    items.sort(key=lambda c: c["t"])
    keep = []
    for c in items:
        if keep and c["t"] - keep[-1]["t"] < 10:
            continue
        keep.append(c)
    if len(keep) < 3:
        return ""
    return "\n".join(f"{fmt_t(c['t'])} {c['title']}" for c in keep)


def build_description(ep_dir, pub, world, ep):
    used = set()
    for sc in ep["scenes"]:
        for ln in sc["lines"]:
            if ln.get("text"):
                used.add(ln["who"])
    names = []
    for who in sorted(used):
        v = (world.get("narrator", {}) if who == "narrator" else world["characters"][who])["voice"]
        names.append(v["speaker"])
    credit = "VOICEVOX:" + "／".join(dict.fromkeys(names))
    ch = chapters_text(ep_dir, pub)
    src = "\n".join(f"・{s['title']}\n　{s['url']}" for s in pub.get("sources", []))
    desc = pub["description"].format(chapters=ch, sources=src, credit=credit).strip()
    # チャプターがない時に残る空の見出しを消す
    desc = desc.replace("■ もくじ\n\n", "")
    if len(desc.encode("utf-8")) > 5000:
        raise SystemExit("説明文が長すぎます（YouTube の上限は 5000 バイト）")
    for bad in "<>":
        if bad in desc or bad in pub["title"]:
            raise SystemExit(f"タイトル・説明文に「{bad}」は使えません")
    return desc


def build_thumbnail(ep_dir, th, out_jpg):
    """1280x720 のサムネイル。場面の絵の上に大きな文字を載せる。"""
    W, H = 1280, 720
    font = find_font()
    imgs = sorted(glob.glob(os.path.join(ep_dir, "build", th["image"])))
    if not imgs:
        log(f"サムネイル用の絵が見つかりません: {th['image']}")
        return None
    pic = fit(imgs[0], (W, H)).convert("RGB")
    base = Image.new("RGB", (W, H), (24, 20, 34))
    shift = int(W * th.get("shift", 0.25))  # 絵の主役（中央）を右に寄せて、左に文字の場所を作る
    base.paste(pic, (shift, 0))
    d = ImageDraw.Draw(base, "RGBA")
    for x in range(0, shift + 160, 4):  # 左から右へ、だんだん透明になる影
        a = 230 if x < shift - 60 else max(0, int(230 * (shift + 160 - x) / 220))
        d.rectangle((x, 0, x + 4, H), fill=(24, 20, 34, a))
    big = ImageFont.truetype(font, th.get("size", 120))
    y = th.get("y", 150)
    for i, line in enumerate(th["text"].split("\n")):
        color = (255, 214, 64) if i == th.get("hi", 0) else (255, 255, 255)
        d.text((60, y), line, font=big, fill=color, stroke_width=12, stroke_fill=(30, 20, 40))
        y += int(big.size * 1.18)
    if th.get("sub"):
        sf = ImageFont.truetype(font, 52)
        sw = d.textlength(th["sub"], font=sf)
        d.rounded_rectangle((50, y + 20, 50 + sw + 40, y + 20 + 80), radius=18, fill=(226, 60, 90, 240))
        d.text((70, y + 32), th["sub"], font=sf, fill=(255, 255, 255))
    if th.get("label"):
        lf = ImageFont.truetype(font, 40)
        d.rounded_rectangle((40, 36, 40 + d.textlength(th["label"], font=lf) + 40, 36 + 64), radius=16, fill=(255, 255, 255, 235))
        d.text((60, 44), th["label"], font=lf, fill=(40, 34, 50))
    base.save(out_jpg, quality=90)
    return out_jpg


def http(url, data=None, headers=None, method="POST"):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def access_token():
    body = urllib.parse.urlencode({
        "client_id": os.environ["YT_CLIENT_ID"],
        "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    st, _, b = http("https://oauth2.googleapis.com/token", body, {"Content-Type": "application/x-www-form-urlencoded"})
    if st != 200:
        raise SystemExit(f"YouTube の鍵でログインできませんでした（{st}）。鍵の期限切れなら、手順書の「鍵を作り直す」をしてください: {b[:300]!r}")
    return json.loads(b)["access_token"]


def upload(token, video, meta):
    size = os.path.getsize(video)
    st, h, b = http("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                    json.dumps(meta).encode(),
                    {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    if st != 200:
        raise SystemExit(f"アップロードを始められませんでした（{st}）: {b[:500]!r}")
    loc = h.get("Location") or h.get("location")
    chunk = 8 * 1024 * 1024
    pos = 0
    with open(video, "rb") as f:
        while pos < size:
            f.seek(pos)
            data = f.read(chunk)
            end = pos + len(data) - 1
            for attempt in range(5):
                st, h, b = http(loc, data, {"Authorization": f"Bearer {token}", "Content-Length": str(len(data)),
                                            "Content-Range": f"bytes {pos}-{end}/{size}"}, method="PUT")
                if st in (200, 201, 308):
                    break
                log(f"  再試行 {attempt + 1}（{st}）")
                time.sleep(5 * (attempt + 1))
            else:
                raise SystemExit(f"アップロードに失敗しました（{st}）: {b[:500]!r}")
            if st in (200, 201):
                return json.loads(b)
            rng = h.get("Range") or h.get("range")
            pos = int(rng.split("-")[1]) + 1 if rng else 0
            log(f"  {pos * 100 // size}%")
    raise SystemExit("アップロードが完了しませんでした")


def set_thumbnail(token, vid, jpg):
    with open(jpg, "rb") as f:
        data = f.read()
    st, _, b = http(f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={vid}", data,
                    {"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"})
    if st != 200:
        log(f"サムネイルを設定できませんでした（{st}）。チャンネルの電話番号確認が済んでいるか確認してください: {b[:300]!r}")
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("episode_dir")
    ap.add_argument("--publish-at", default=None, help="予約公開の日時（例: 2026-12-20T18:00:00+09:00）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    ep_dir = os.path.abspath(a.episode_dir)
    pdir = os.path.dirname(os.path.dirname(ep_dir))
    with open(os.path.join(ep_dir, "publish.json"), encoding="utf-8") as f:
        pub = json.load(f)
    ep_path = os.path.join(ep_dir, "episode.json")
    if os.path.exists(ep_path):
        with open(ep_path, encoding="utf-8") as f:
            ep = json.load(f)
    else:
        # まとめ動画（compile.json）には episode.json がない。クレジット用に声の一覧だけ作る
        with open(os.path.join(ep_dir, "compile.json"), encoding="utf-8") as f:
            who = json.load(f).get("voices", ["narrator"])
        ep = {"scenes": [{"lines": [{"who": w, "text": "-"} for w in who]}]}
    with open(os.path.join(pdir, "world.json"), encoding="utf-8") as f:
        world = json.load(f)

    title = pub["title"]
    if len(title) > 100:
        raise SystemExit("タイトルが長すぎます（YouTube の上限は100文字）")
    desc = build_description(ep_dir, pub, world, ep)
    with open(os.path.join(ep_dir, "youtube_description.txt"), "w", encoding="utf-8") as f:
        f.write(title + "\n\n" + desc + "\n")
    thumb = build_thumbnail(ep_dir, pub["thumbnail"], os.path.join(ep_dir, "thumbnail.jpg")) if pub.get("thumbnail") else None
    log("説明文:\n" + desc)

    publish_at = a.publish_at or pub.get("publish_at") or None
    status = {
        "privacyStatus": "private",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": bool(pub.get("contains_synthetic_media", False)),
        "embeddable": True,
        "license": "youtube",
    }
    if publish_at:
        status["publishAt"] = publish_at
    meta = {
        "snippet": {"title": title, "description": desc, "tags": pub.get("tags", []),
                    "categoryId": str(pub.get("category_id", 27)),
                    "defaultLanguage": "ja", "defaultAudioLanguage": "ja"},
        "status": status,
    }
    if a.dry_run or not os.environ.get("YT_REFRESH_TOKEN"):
        log("鍵が未設定（または確認モード）なので、アップロードはしません。説明文とサムネイルだけ作りました。")
        summary(f"### YouTube 投稿（確認モード）\n- タイトル: {title}\n- 説明文とサムネイルを成果物に入れました")
        return
    video = os.path.join(ep_dir, "video.mp4")
    log(f"アップロード開始: {title}")
    token = access_token()
    res = upload(token, video, meta)
    vid = res["id"]
    ok_thumb = set_thumbnail(token, vid, thumb) if thumb else False
    url = f"https://studio.youtube.com/video/{vid}/edit"
    out = {"video_id": vid, "studio_url": url, "publish_at": publish_at, "privacy": res.get("status", {}).get("privacyStatus"),
           "thumbnail": ok_thumb}
    with open(os.path.join(ep_dir, "youtube.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    when = f"{publish_at} に公開予約" if publish_at else "非公開（公開日時は Studio で設定）"
    log(f"完了: {url}（{when}）")
    summary(f"### YouTube 投稿\n- タイトル: {title}\n- 状態: {when}\n- サムネイル: {'設定済み' if ok_thumb else '未設定'}\n- 確認・修正: {url}")


if __name__ == "__main__":
    main()
