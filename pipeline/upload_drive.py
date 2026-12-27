"""動画の成果物を Google ドライブの「完成版」フォルダに保存する。

使い方: python pipeline/upload_drive.py <成果物を展開したフォルダ>
必要な環境変数: GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN / GDRIVE_FOLDER_ID
同じ名前のファイルがあれば中身を差し替える（リンクはそのまま。古い版はドライブの版の履歴に残る）。
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request

API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


def token():
    data = urllib.parse.urlencode({
        "client_id": os.environ["GDRIVE_CLIENT_ID"],
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"],
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    with urllib.request.urlopen("https://oauth2.googleapis.com/token", data, timeout=60) as r:
        return json.load(r)["access_token"]


def call(method, url, tok, body=None, headers=None, raw=False):
    h = {"Authorization": f"Bearer {tok}"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=600) as r:
        return r if raw else json.load(r)


def find(tok, folder, name):
    q = f"name = '{name}' and '{folder}' in parents and trashed = false"
    url = API + "?" + urllib.parse.urlencode({"q": q, "fields": "files(id,name)", "supportsAllDrives": "true",
                                              "includeItemsFromAllDrives": "true"})
    files = call("GET", url, tok)["files"]
    return files[0]["id"] if files else None


def upload(tok, folder, path, name, mime):
    fid = find(tok, folder, name)
    meta = {"name": name}
    if fid:
        url = f"{UPLOAD}/{fid}?uploadType=resumable&supportsAllDrives=true"
        method = "PATCH"
    else:
        url = f"{UPLOAD}?uploadType=resumable&supportsAllDrives=true"
        method = "POST"
        meta["parents"] = [folder]
    r = call(method, url, tok, json.dumps(meta).encode(),
             {"Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": mime}, raw=True)
    loc = r.headers["Location"]
    with open(path, "rb") as f:
        data = f.read()
    done = call("PUT", loc, tok, data, {"Content-Type": mime})
    print(f"{'差し替え' if fid else '新規保存'}: {name}（{len(data) / 1e6:.1f}MB）")
    return done


def episode_no(pub, ep_name):
    label = (pub.get("thumbnail") or {}).get("label", "")
    m = re.search(r"#(\d+)", label) or re.search(r"e(\d+)", ep_name)
    return int(m.group(1)) if m else None


def main(root):
    need = ["GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET", "GDRIVE_REFRESH_TOKEN", "GDRIVE_FOLDER_ID"]
    if not all(os.environ.get(k) for k in need):
        print("ドライブの鍵が未設定のため、保存をスキップしました（GitHub の Secrets に登録すると自動で保存されます）")
        return
    folder = os.environ["GDRIVE_FOLDER_ID"]
    tok = None
    for dirpath, _, files in os.walk(root):
        if "video.mp4" not in files and "thumbnail.jpg" not in files:
            continue
        rel = os.path.relpath(dirpath, root)              # 例: petshop/episodes/s1e02
        if not rel.startswith("projects" + os.sep):
            rel = os.path.join("projects", rel)
        pub_path = os.path.join(rel, "publish.json")
        if not os.path.exists(pub_path):
            print(f"publish.json がないので保存しません: {rel}")
            continue
        pub = json.load(open(pub_path, encoding="utf-8"))
        series = (world_title(rel) or "動画").rstrip("。")
        if pub.get("drive_name"):  # 例: 体重編_第01話（睡眠編の「第01話」と名前がぶつからないように）
            base = f"{series}_{pub['drive_name']}"
        elif pub.get("short_no"):
            base = f"{series}_ショート{int(pub['short_no']):02d}"
        else:
            n = episode_no(pub, os.path.basename(dirpath))
            if n is None:
                print(f"話数がわからないので保存しません: {rel}")
                continue
            base = f"{series}_第{n:02d}話"
        tok = tok or token()
        if "video.mp4" in files:
            upload(tok, folder, os.path.join(dirpath, "video.mp4"), f"{base}.mp4", "video/mp4")
        th = os.path.join(dirpath, "thumbnail.jpg")
        if os.path.exists(th):
            upload(tok, folder, th, f"{base}_サムネ.jpg", "image/jpeg")
        desc = os.path.join(dirpath, "youtube_description.txt")
        if os.path.exists(desc):
            upload(tok, folder, desc, f"{base}_概要欄.txt", "text/plain")


def world_title(rel):
    p = os.path.join(rel.split(os.sep + "episodes")[0], "world.json")
    try:
        return json.load(open(p, encoding="utf-8")).get("title")
    except OSError:
        return None


if __name__ == "__main__":
    main(sys.argv[1])
