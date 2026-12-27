"""各話の動画をつなげて、まとめ動画を作る（新しい絵は作らない）。

使い方:
  python pipeline/compile_video.py <まとめのフォルダ> <成果物を取ってきたフォルダ>          # つなげる
  python pipeline/compile_video.py <まとめのフォルダ> <成果物を取ってきたフォルダ> --drive  # ドライブに保存

compile.json:
  {"parts": [{"run": 実行番号, "episode": "petshop/episodes/s1e01-v3", "chapter": "第1話 寝不足のサイン"}, ...],
   "thumb_from": {"run": 実行番号, "path": "petshop/episodes/s1e10/build/s01_raw.png"},
   "drive_name": "睡眠編まとめ"}
"""
import json
import os
import shutil
import subprocess
import sys


def log(m):
    print(m, flush=True)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name,width,height,r_frame_rate,sample_rate,channels,pix_fmt:format=duration",
                          "-of", "json", path], capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    sig = tuple(sorted(json.dumps(s, sort_keys=True) for s in j["streams"]))
    return float(j["format"]["duration"]), sig


def part_path(dl, part):
    p = os.path.join(dl, str(part["run"]), part["episode"], "video.mp4")
    if not os.path.exists(p):
        raise SystemExit(f"動画が見つかりません: {p}")
    return p


def build(ep_dir, dl):
    cfg = json.load(open(os.path.join(ep_dir, "compile.json"), encoding="utf-8"))
    parts = cfg["parts"]
    paths = [part_path(dl, p) for p in parts]
    infos = [probe(p) for p in paths]
    same = len({sig for _, sig in infos}) == 1
    lst = os.path.join(ep_dir, "concat.txt")
    with open(lst, "w") as f:
        for p in paths:
            f.write(f"file '{os.path.abspath(p)}'\n")
    out = os.path.join(ep_dir, "video.mp4")
    if same:
        log("形式がそろっているので、そのままつなげます")
        cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", out]
    else:
        log("形式が違う動画があるので、つなげ直します（時間がかかります）")
        cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True)
    os.remove(lst)
    # もくじ：1話目は publish.json の first_chapter（0:00）。2話目からは chapters.json
    t, chs = 0.0, []
    for i, (p, (dur, _)) in enumerate(zip(parts, infos)):
        if i:
            chs.append({"t": round(t, 2), "title": p["chapter"]})
        log(f"{p['chapter']}: {int(t)//60}:{int(t)%60:02d}〜（{dur/60:.1f}分）")
        t += dur
    json.dump(chs, open(os.path.join(ep_dir, "chapters.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    total, _ = probe(out)
    log(f"完成: {out}（{total/60:.1f}分）")
    # 説明文のクレジット用（publish_youtube.py が読む）。push すると動画生成が動くので、リポジトリには置かない
    ep_json = os.path.join(ep_dir, "episode.json")
    if not os.path.exists(ep_json):
        who = cfg.get("voices", ["narrator"])
        json.dump({"v": 3, "format": "long", "scenes": [{"lines": [{"who": w, "text": "-"} for w in who]}]},
                  open(ep_json, "w", encoding="utf-8"), ensure_ascii=False)
    th = cfg.get("thumb_from")
    if th:
        os.makedirs(os.path.join(ep_dir, "build"), exist_ok=True)
        shutil.copy(os.path.join(dl, str(th["run"]), th["path"]), os.path.join(ep_dir, "build", "thumb_raw.png"))


def drive(ep_dir):
    need = ["GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET", "GDRIVE_REFRESH_TOKEN", "GDRIVE_FOLDER_ID"]
    if not all(os.environ.get(k) for k in need):
        log("ドライブの鍵が未設定のため、保存をスキップしました")
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import upload_drive as ud
    cfg = json.load(open(os.path.join(ep_dir, "compile.json"), encoding="utf-8"))
    pdir = os.path.dirname(os.path.dirname(ep_dir))
    series = json.load(open(os.path.join(pdir, "world.json"), encoding="utf-8")).get("title", "動画").rstrip("。")
    base = f"{series}_{cfg.get('drive_name', os.path.basename(ep_dir))}"
    folder = os.environ["GDRIVE_FOLDER_ID"]
    tok = ud.token()
    for name, mime, suffix in [("video.mp4", "video/mp4", ".mp4"), ("thumbnail.jpg", "image/jpeg", "_サムネ.jpg"),
                               ("youtube_description.txt", "text/plain", "_概要欄.txt")]:
        p = os.path.join(ep_dir, name)
        if os.path.exists(p):
            ud.upload(tok, folder, p, base + suffix, mime)


if __name__ == "__main__":
    ep, dl = sys.argv[1], sys.argv[2]
    if "--drive" in sys.argv:
        drive(ep)
    else:
        build(ep, dl)
