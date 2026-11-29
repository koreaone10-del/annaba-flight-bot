#!/usr/bin/env python3
"""Per-worker settings for the Algeria airports flight bot (v2).

One settings file, shared by the Actions checker and the menu bot:
  * check_flights.py reads it every run (repo checkout) and sends each
    worker only the airports + alert types they chose.
  * bot.py writes it whenever a worker taps a menu button, then tries
    to push it back to GitHub (Contents API) so the next checker run
    picks the change up. Without a GitHub token the change stays local
    to the machine running bot.py and the bot says so honestly.

File layout (settings.json, next to this file):
  {"version": 2,
   "defaults": {...},
   "chats": {"<chat_id>": {...}, ...}}

A chat that never opened the menu gets the defaults: all 16 airports,
all alert types, speed + aircraft details on, short alert format.
"""
import base64
import json
import os
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE, "settings.json")

ALL_AIRPORTS = ["ALG", "ORN", "AAE", "CZL", "BJA", "TLM", "SIF", "BSK",
                "HRM", "OGX", "TMR", "TGR", "ELU", "IAM", "GHA", "TIN"]

DEFAULTS = {
    "airports": list(ALL_AIRPORTS),
    "alerts": {"departure": True, "arrival": True, "eta10": True},
    "show_speed": True,
    "show_aircraft": True,
    "detail": "short",  # "short" = agreed wording only, "full" = + 2nd line
}


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("settings not an object")
        data.setdefault("version", 2)
        data.setdefault("defaults", dict(DEFAULTS))
        data.setdefault("chats", {})
        return data
    except Exception:
        return {"version": 2, "defaults": dict(DEFAULTS), "chats": {}}


def save_settings(data):
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, SETTINGS_FILE)


def get_chat_settings(data, chat_id):
    """Effective settings for one chat: defaults overlaid with its own."""
    eff = json.loads(json.dumps(data.get("defaults", DEFAULTS)))
    own = (data.get("chats", {}) or {}).get(str(chat_id), {})
    if not isinstance(own, dict):
        return eff
    for key in ("airports", "show_speed", "show_aircraft", "detail"):
        if key in own:
            eff[key] = own[key]
    if isinstance(own.get("alerts"), dict):
        eff.setdefault("alerts", {}).update(own["alerts"])
    eff["airports"] = [a for a in eff.get("airports", [])
                       if a in ALL_AIRPORTS] or list(ALL_AIRPORTS)
    return eff


def set_chat_settings(data, chat_id, patch):
    """Apply a small patch (e.g. {"airports": ["AAE", "ALG"]}) for a chat."""
    chats = data.setdefault("chats", {})
    cur = chats.setdefault(str(chat_id), {})
    for key, val in patch.items():
        if key == "alerts" and isinstance(val, dict):
            cur.setdefault("alerts", {}).update(val)
        else:
            cur[key] = val
    return data


def toggle_airport(data, chat_id, iata):
    eff = get_chat_settings(data, chat_id)
    airports = list(eff.get("airports", []))
    if iata in airports:
        airports.remove(iata)
    else:
        airports.append(iata)
    if not airports:  # never leave a worker with zero airports
        airports = [iata]
    set_chat_settings(data, chat_id, {"airports": airports})
    return iata in airports


def sync_to_github():
    """Push settings.json to the repo so the Actions checker sees it.

    Needs env: GITHUB_TOKEN (classic PAT, repo scope) and GITHUB_REPO
    ("owner/repo", default koreaone10-del/annaba-flight-bot).
    Returns (ok, message). Never raises.
    """
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPO",
                          "koreaone10-del/annaba-flight-bot").strip()
    if not token:
        return False, ("no-github-token", "محفوظ محلياً فقط — أضف "
                        "GITHUB_TOKEN ليطبَّق في فحص Actions")
    try:
        with open(SETTINGS_FILE, "rb") as f:
            content = base64.b64encode(f.read()).decode()
    except Exception as e:
        return False, ("read-failed", f"تعذر قراءة الإعدادات: {e}")
    api = f"https://api.github.com/repos/{repo}/contents/settings.json"
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json",
               "User-Agent": "annaba-flight-bot"}
    sha = None
    try:
        req = urllib.request.Request(api, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            sha = json.loads(r.read().decode()).get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, ("github-read-failed", f"GitHub: HTTP {e.code}")
    except Exception as e:
        return False, ("github-read-failed", f"GitHub: {e}")
    payload = json.dumps({
        "message": "update worker settings via Telegram menu",
        "content": content,
        **({"sha": sha} if sha else {}),
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            api, data=payload, headers={**headers,
                                        "Content-Type": "application/json"},
            method="PUT")
        with urllib.request.urlopen(req, timeout=25) as r:
            json.loads(r.read().decode())
        return True, ("ok", "تم الحفظ وسيطبَّق من الفحص القادم")
    except urllib.error.HTTPError as e:
        return False, ("github-write-failed", f"GitHub: HTTP {e.code}")
    except Exception as e:
        return False, ("github-write-failed", f"GitHub: {e}")
