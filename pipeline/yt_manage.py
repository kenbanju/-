"""YouTube の動画を管理する（公開予約・再生リスト・削除）。

使い方（環境変数で指定）:
  SCHEDULE   "動画ID=2026-12-14T20:00:00+09:00 動画ID=..."  … 非公開のまま公開日時を予約
  PLAYLIST   再生リストの名前（完全一致）
  PL_IDS     "動画ID 動画ID ..."  … この順で再生リストに入れる（入っていなければ追加）
  DELETE     "動画ID ..."  … 動画を削除（元に戻せない）
必要な Secrets: YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN
"""
import json
import os
import urllib.parse
import urllib.request

API = "https://www.googleapis.com/youtube/v3"


def token():
    data = urllib.parse.urlencode({
        "client_id": os.environ["YT_CLIENT_ID"], "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}).encode()
    with urllib.request.urlopen("https://oauth2.googleapis.com/token", data, timeout=60) as r:
        return json.load(r)["access_token"]


def call(method, path, tok, params=None, body=None):
    url = f"{API}/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise SystemExit(f"YouTube API エラー {e.code}: {e.read().decode()[:500]}")


def summary(md):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(md + "\n")
    print(md)


def main():
    tok = token()
    lines = ["### YouTube 管理"]
    for item in os.environ.get("SCHEDULE", "").split():
        vid, when = item.split("=", 1)
        cur = call("GET", "videos", tok, {"part": "status,snippet", "id": vid})["items"]
        if not cur:
            raise SystemExit(f"動画が見つかりません: {vid}")
        st = cur[0]["status"]
        st = {k: st[k] for k in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids",
                                 "containsSyntheticMedia") if k in st}
        st.update({"privacyStatus": "private", "publishAt": when})
        res = call("PUT", "videos", tok, {"part": "status"}, {"id": vid, "status": st})
        lines.append(f"- 予約: {cur[0]['snippet']['title']} → {res['status'].get('publishAt')}（{vid}）")
    title = os.environ.get("PLAYLIST", "").strip()
    ids = os.environ.get("PL_IDS", "").split()
    if title and ids:
        pls = call("GET", "playlists", tok, {"part": "snippet", "mine": "true", "maxResults": 50})["items"]
        pl = next((p for p in pls if p["snippet"]["title"] == title), None)
        if not pl:
            raise SystemExit(f"再生リストが見つかりません: {title}（ある再生リスト: {[p['snippet']['title'] for p in pls]}）")
        items = call("GET", "playlistItems", tok, {"part": "snippet", "playlistId": pl["id"], "maxResults": 50})["items"]
        have = {i["snippet"]["resourceId"]["videoId"]: i for i in items}
        for pos, vid in enumerate(ids):
            body = {"snippet": {"playlistId": pl["id"], "position": pos,
                                "resourceId": {"kind": "youtube#video", "videoId": vid}}}
            if vid in have:
                body["id"] = have[vid]["id"]
                call("PUT", "playlistItems", tok, {"part": "snippet"}, body)
            else:
                call("POST", "playlistItems", tok, {"part": "snippet"}, body)
            lines.append(f"- 再生リスト「{title}」の {pos + 1} 番目: {vid}")
    for vid in os.environ.get("DELETE", "").split():
        call("DELETE", "videos", tok, {"id": vid})
        lines.append(f"- 削除: {vid}")
    summary("\n".join(lines))


if __name__ == "__main__":
    main()
