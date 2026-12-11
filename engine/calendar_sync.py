"""把 e學苑的作業期限寫進 Google 日曆 (選用)。

    python calendar_sync.py            # 讀 Firestore 的 dash/data，同步到 GCAL_ID 那個日曆
    python calendar_sync.py --dry-run  # 只印會做什麼，不寫日曆

資料來源是 Firestore users/{uid}/dash/data 的 assignments：不管這份資料是雲端同步寫的，
還是電腦經 VPN 同步後推上去的 (學校只開放校內連線時)，這支都只讀 Firestore，所以在 GitHub 上跑也不用連 e學苑。

需要:
    FIREBASE_SA / FIREBASE_UID   跟 cloud_push.py 一樣
    GCAL_ID                      要寫入的日曆 ID (建議開一個專用日曆，例如「e學苑作業」)
權限: 在 Google 日曆把那個日曆「與特定使用者共用」給服務帳戶的 client_email，權限選「變更活動」；
      並在 Firebase 對應的 Google Cloud 專案啟用 Google Calendar API。

規則:
    - 只動這支建立的活動 (extendedProperties.private.betterel = "1")，日曆上其他活動不碰。
    - 活動 ID 由作業網址算出來，重跑不會重複建立。
    - 期限在 BACK_DAYS 天前到 AHEAD_DAYS 天後的作業才同步；e學苑上消失的未來作業會刪掉對應活動。
    - 已交的作業標題前面加「已交」、拿掉提醒；未交的提醒在截止前 1 天和 3 小時。
    - 只印數字，不印作業名稱。
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_push  # noqa: E402
from cloud_push import TZ, get, when  # noqa: E402

API = "https://www.googleapis.com/calendar/v3/calendars/{cal}/events"
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
BACK_DAYS = 7
AHEAD_DAYS = 150
TAG = "betterel"


def event_id(url):
    # Google 日曆活動 ID 只能用 a-v 和 0-9 (base32hex)；hex 是它的子集
    return "bel" + hashlib.sha1(url.encode("utf-8")).hexdigest()


def build_event(a):
    due = when(a.get("due"))
    course = (a.get("course") or a.get("code") or "").strip()
    name = (a.get("name") or "作業").strip()
    done = bool(a.get("submitted"))
    title = f"{'已交 · ' if done else ''}[{course}] {name}" if course else f"{'已交 · ' if done else ''}{name}"
    desc = "\n".join(x for x in [
        f"截止：{due.astimezone(TZ).strftime('%Y-%m-%d %H:%M')}",
        f"繳交狀態：{a.get('submission')}" if a.get("submission") else "",
        a.get("url") or "",
        "（BetterElearning 自動同步，改這個活動會在下次同步被蓋掉）",
    ] if x)
    t = due.astimezone(TZ).isoformat()
    return {
        "id": event_id(a["url"]),
        "summary": title[:250],
        "description": desc,
        "start": {"dateTime": t, "timeZone": "Asia/Taipei"},
        "end": {"dateTime": t, "timeZone": "Asia/Taipei"},
        "source": {"title": "東華 e學苑", "url": a["url"]} if str(a.get("url", "")).startswith("http") else None,
        "transparency": "transparent",          # 不佔用「忙碌」時間
        "reminders": {"useDefault": False, "overrides": [] if done else [
            {"method": "popup", "minutes": 24 * 60}, {"method": "popup", "minutes": 180}]},
        "extendedProperties": {"private": {TAG: "1"}},
        "status": "confirmed",
    }


def same(old, new):
    keys = ("summary", "description", "reminders", "status", "transparency")
    if any(old.get(k) != new.get(k) for k in keys):
        return False
    s, n = when(old.get("start", {}).get("dateTime")), when(new["start"]["dateTime"])
    return bool(s and n and s == n)


def wanted(data, now):
    out = {}
    for a in (data or {}).get("assignments", []):
        due = when(a.get("due"))
        if not a.get("url") or not due:
            continue
        if now - timedelta(days=BACK_DAYS) <= due <= now + timedelta(days=AHEAD_DAYS):
            ev = build_event(a)
            if ev["source"] is None:
                ev.pop("source")
            out[ev["id"]] = ev
    return out


def session():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    raw = os.environ.get("FIREBASE_SA")
    path = os.environ.get("FIREBASE_SA_FILE")
    if raw and raw.strip():
        cred = service_account.Credentials.from_service_account_info(json.loads(raw), scopes=SCOPES)
    elif path:
        cred = service_account.Credentials.from_service_account_file(path, scopes=SCOPES)
    else:
        sys.exit("沒有服務帳戶金鑰：設 FIREBASE_SA 或 FIREBASE_SA_FILE")
    return AuthorizedSession(cred)


def existing(s, base, now):
    """這支建立過、還在同步範圍內的活動 {id: event}。"""
    out, token = {}, None
    while True:
        params = {"privateExtendedProperty": f"{TAG}=1", "maxResults": 250, "showDeleted": "false",
                  "timeMin": (now - timedelta(days=BACK_DAYS)).isoformat(),
                  "timeMax": (now + timedelta(days=AHEAD_DAYS + 1)).isoformat()}
        if token:
            params["pageToken"] = token
        r = s.get(base, params=params, timeout=30)
        check(r, "列出活動")
        j = r.json()
        for e in j.get("items", []):
            out[e["id"]] = e
        token = j.get("nextPageToken")
        if not token:
            return out


def check(r, what):
    if r.status_code < 300:
        return
    hint = ""
    if r.status_code == 403 and "accessNotConfigured" in r.text:
        hint = "：Google Cloud 專案還沒啟用 Google Calendar API"
    elif r.status_code in (403, 404):
        hint = "：日曆 ID 不對，或日曆沒有共用給服務帳戶 (權限要「變更活動」)"
    sys.exit(f"{what}失敗 HTTP {r.status_code}{hint}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cal = (os.environ.get("GCAL_ID") or "").strip()
    if not cal:
        print("沒設 GCAL_ID，略過日曆同步")
        return
    from urllib.parse import quote
    base = API.format(cal=quote(cal, safe=""))

    user = cloud_push.connect()
    data = get(user.collection("dash").document("data"))
    now = datetime.now(TZ)
    want = wanted(data, now)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "assignments_in_range": len(want)}))
        return

    s = session()
    have = existing(s, base, now)
    stats = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0}

    for eid, ev in want.items():
        old = have.get(eid)
        if old and same(old, ev):
            stats["unchanged"] += 1
            continue
        if old:
            r = s.put(f"{base}/{eid}", json=ev, timeout=30)
            check(r, "更新活動")
            stats["updated"] += 1
            continue
        r = s.post(base, json=ev, timeout=30)
        if r.status_code == 409:            # 同 ID 的活動以前建過又被刪了 (或在範圍外)：改用更新把它救回來
            r = s.put(f"{base}/{eid}", json=ev, timeout=30)
            check(r, "更新活動")
            stats["updated"] += 1
        else:
            check(r, "建立活動")
            stats["created"] += 1

    # e學苑上不見了的未來作業 (老師刪掉、退選) → 刪掉活動；已經過期的留著當紀錄
    for eid, old in have.items():
        if eid in want:
            continue
        st = when(old.get("start", {}).get("dateTime"))
        if st and st > now:
            r = s.delete(f"{base}/{eid}", timeout=30)
            if r.status_code not in (204, 404, 410):
                check(r, "刪除活動")
            stats["deleted"] += 1

    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
