"""公開済みの動画のタイトル・説明文・タグ・サムネイルを、publish.json の内容に差し替える（動画本体はそのまま）。

使い方: python pipeline/yt_update.py <エピソードのフォルダ> [...]
  - publish.json に "youtube_id" がある回だけ更新する（ない回は何もしない）
  - 先に publish_youtube.py --dry-run で youtube_description.txt と thumbnail.jpg を作っておくこと
  - 変更前のタイトル・説明文は <フォルダ>/youtube_before_<日時>.json に残し、成果物に入れる
必要な Secrets: YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN
"""
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from yt_manage import call, summary, token  # noqa: E402
from publish_youtube import set_thumbnail  # noqa: E402


def main():
    dirs = [d for d in sys.argv[1:] if d.strip()]
    todo = []
    for d in dirs:
        pub = json.load(open(os.path.join(d, "publish.json"), encoding="utf-8"))
        if pub.get("youtube_id"):
            todo.append((d, pub))
    if not todo:
        print("youtube_id のある回がないので、YouTube は更新しません")
        return
    if not os.environ.get("YT_REFRESH_TOKEN"):
        raise SystemExit("YouTube の鍵（Secrets）がありません")
    tok = token()
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    lines = ["### 公開済みの動画を更新"]
    for d, pub in todo:
        vid = pub["youtube_id"]
        txt = open(os.path.join(d, "youtube_description.txt"), encoding="utf-8").read()
        title, desc = txt.split("\n\n", 1)
        desc = desc.strip()
        cur = call("GET", "videos", tok, {"part": "snippet", "id": vid})["items"]
        if not cur:
            raise SystemExit(f"動画が見つかりません: {vid}")
        old = cur[0]["snippet"]
        with open(os.path.join(d, f"youtube_before_{now:%Y%m%d_%H%M}.json"), "w", encoding="utf-8") as f:
            json.dump({"video_id": vid, "saved_at": now.isoformat(), "title": old.get("title"),
                       "description": old.get("description"), "tags": old.get("tags", [])}, f, ensure_ascii=False, indent=2)
        sn = {"title": title, "description": desc, "tags": pub.get("tags", []),
              "categoryId": str(pub.get("category_id", old.get("categoryId", "27")))}
        for k in ("defaultLanguage", "defaultAudioLanguage"):
            if old.get(k):
                sn[k] = old[k]
        call("PUT", "videos", tok, {"part": "snippet"}, {"id": vid, "snippet": sn})
        thumb = os.path.join(d, "thumbnail.jpg")
        ok = set_thumbnail(tok, vid, thumb) if os.path.exists(thumb) else False
        lines.append(f"- {vid}（{now:%Y-%m-%d %H:%M} JST）\n  - 前: {old.get('title')}\n  - 後: {title}\n  - サムネイル: {'差し替え済み' if ok else '未設定'}")
    summary("\n".join(lines))


if __name__ == "__main__":
    main()
