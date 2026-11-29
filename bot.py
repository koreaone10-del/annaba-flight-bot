#!/usr/bin/env python3
"""Interactive Telegram menu bot for the Algeria airports flight watch (v2).

Stdlib only. No extra dependencies, no keys besides the Telegram bot
token and (optionally) a GitHub token for settings sync.

What the worker controls from the menu:
  * ✈️ اختيار المطار — any of the 16 Algerian airports, toggle on/off.
  * 🔔 أنواع التنبيهات — takeoff / landing / 10-min-to-arrival, on/off.
  * ⚙️ إعدادات العرض — live speed on/off, aircraft reg+type on/off,
    short format (the agreed wording only) vs full format (+ 2nd line
    with confirmed registration, type, speed, altitude, seat capacity).
  * 📡 رحلاتي الآن — live snapshot for the worker's airports.

How settings reach the alerts: every change is saved to settings.json
and pushed to GitHub (Contents API) when GITHUB_TOKEN is set, so the
Actions checker (check_flights.py, every 30 min) applies it on its
next run. Without a GitHub token the change stays on this machine and
the bot says so honestly.

Run it:
  * Any always-on machine (PC, Raspberry Pi, server):
        TELEGRAM_BOT_TOKEN=... python3 bot.py
    (long polling — no public URL needed)
  * Render free tier (webhook): see render.yaml — set the webhook URL
    to your public URL, the bot wakes on each Telegram update.
  * python3 bot.py --webhook --port 10000 --public-url https://.../

Honest limits, shown in /help too:
  * Passenger count is NOT available from any public source — the bot
    shows seat CAPACITY of the aircraft type instead, never a made-up
    passenger number.
  * Speed/registration/type come from live ADS-B only; when a live
    feed is silent the bot says "غير مؤكد" instead of guessing.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flight_common as fc
import settings as st

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}" if TOKEN else ""
POLL_TIMEOUT = 30


# ---------------- Telegram API ----------------

def api(method, payload=None, timeout=30):
    if not API:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{API}/{method}", data=data,
        headers={"Content-Type": "application/json", **fc.UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode("utf-8", "replace"))
    if not out.get("ok"):
        raise RuntimeError(f"Telegram {method}: {out}")
    return out.get("result")


def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return api("sendMessage", payload)


def edit_message(chat_id, message_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return api("editMessageText", payload)


def answer_callback(callback_query_id, text=""):
    try:
        api("answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text or ""})
    except Exception:
        pass


def kb(rows):
    return {"inline_keyboard": rows}


def btn(text, data):
    return {"text": text, "callback_data": data}


# ---------------- menus ----------------

def main_menu_kb():
    return kb([
        [btn("✈️ اختيار المطار", "m:air"),
         btn("🔔 أنواع التنبيهات", "m:alerts")],
        [btn("⚙️ إعدادات العرض", "m:disp"),
         btn("📡 رحلاتي الآن", "m:flights")],
        [btn("ℹ️ حالتي", "m:status"),
         btn("❓ مساعدة", "m:help")],
    ])


MAIN_TEXT = ("مرحباً بك في بوت مراقبة المطارات الجزائرية ✈️\n"
             "اختر من القائمة — كل خيار يُحفظ فوراً ويُطبَّق من الفحص "
             "القادم (كل 30 دقيقة).")


def airports_text(cfg):
    chosen = cfg.get("airports", [])
    names = ", ".join(fc.AIRPORTS[a][3] for a in chosen)
    return (f"✈️ مطاراتك ({len(chosen)}/16):\n{names or '—'}\n\n"
            "اضغط على مطار لإضافته أو إزالته.")


def airports_kb(cfg):
    chosen = set(cfg.get("airports", []))
    rows = []
    items = list(fc.AIRPORTS.items())
    for i in range(0, len(items), 2):
        row = []
        for code, (_icao, _lat, _lon, name) in items[i:i + 2]:
            mark = "✅ " if code in chosen else ""
            row.append(btn(f"{mark}{name}", f"t:air:{code}"))
        rows.append(row)
    rows.append([btn("✅ تحديد الكل", "t:air:all"),
                 btn("❌ إلغاء الكل", "t:air:none")])
    rows.append([btn("⬅️ رجوع للقائمة", "m:main")])
    return kb(rows)


def alerts_text(cfg):
    a = cfg.get("alerts", {})
    def mark(k):
        return "✅" if a.get(k, True) else "❌"
    return ("🔔 أنواع التنبيهات:\n"
            f"{mark('departure')} الإقلاع\n"
            f"{mark('arrival')} الوصول\n"
            f"{mark('eta10')} قبل 10 دقائق من الوصول\n\n"
            "اضغط على نوع لتفعيله أو إيقافه.")


def alerts_kb(cfg):
    a = cfg.get("alerts", {})
    def mark(k):
        return "✅ " if a.get(k, True) else ""
    return kb([
        [btn(f"{mark('departure')}الإقلاع", "t:al:departure")],
        [btn(f"{mark('arrival')}الوصول", "t:al:arrival")],
        [btn(f"{mark('eta10')}قبل 10 دقائق", "t:al:eta10")],
        [btn("⬅️ رجوع للقائمة", "m:main")],
    ])


def disp_text(cfg):
    def mark(v):
        return "✅" if v else "❌"
    detail = "مفصلة (+ سطر التفاصيل)" if cfg.get("detail") == "full" \
        else "مختصرة (الصيغة المتفق عليها فقط)"
    return ("⚙️ إعدادات العرض:\n"
            f"{mark(cfg.get('show_speed', True))} السرعة الحية\n"
            f"{mark(cfg.get('show_aircraft', True))} التسجيل ونوع الطائرة\n"
            f"📝 الصيغة: {detail}\n\n"
            "ملاحظة: عدد الركاب غير متوفر من أي مصدر علني — نعرض سعة "
            "المقاعد التقريبية للطراز بدلاً منه، ولا نخترع رقماً أبداً.")


def disp_kb(cfg):
    def mark(v):
        return "✅ " if v else ""
    return kb([
        [btn(f"{mark(cfg.get('show_speed', True))}السرعة الحية",
             "t:d:speed")],
        [btn(f"{mark(cfg.get('show_aircraft', True))}التسجيل ونوع الطائرة",
             "t:d:aircraft")],
        [btn("📝 تبديل الصيغة (مختصرة/مفصلة)", "t:d:detail")],
        [btn("⬅️ رجوع للقائمة", "m:main")],
    ])


def status_text(cfg):
    a = cfg.get("alerts", {})
    on = [n for k, n in (("departure", "الإقلاع"), ("arrival", "الوصول"),
                         ("eta10", "قبل 10 دقائق"))
          if a.get(k, True)]
    airports = ", ".join(fc.AIRPORTS[x][3]
                         for x in cfg.get("airports", []))
    detail = "مفصلة" if cfg.get("detail") == "full" else "مختصرة"
    return ("ℹ️ حالتك الحالية:\n"
            f"✈️ المطارات ({len(cfg.get('airports', []))}): {airports}\n"
            f"🔔 التنبيهات: {', '.join(on) or 'متوقفة كلها'}\n"
            f"⚙️ السرعة: {'نعم' if cfg.get('show_speed') else 'لا'}، "
            f"الطائرة: {'نعم' if cfg.get('show_aircraft') else 'لا'}، "
            f"الصيغة: {detail}\n"
            "الفحص يعمل كل 30 دقيقة عبر GitHub Actions.")


HELP_TEXT = ("❓ مساعدة\n\n"
             "• /menu — فتح القائمة الرئيسية\n"
             "• /flights — رحلاتك الحية الآن (السرعة والتسجيل والنوع)\n"
             "• /status — إعداداتك الحالية\n\n"
             "الدقة أولاً:\n"
             "• التوقيت يُؤخذ من المصدر الحي (ADS-B) ويُقارن بين OpenSky و"
             "Flightradar24 وadsb.lol — ولا يُرسل تنبيه إقلاع/وصول إلا "
             "بعد تأكيد حي.\n"
             "• التسجيل ونوع الطائرة يظهران فقط عند تأكيدهما من مصدر حي "
             "أو مصدرين متفقين.\n"
             "• السرعة هي سرعة الأرض لحظة القياس (كم/س).\n"
             "• عدد الركاب: لا يوجد مصدر علني ينشره — نعرض سعة المقاعد "
             "التقريبية للطراز فقط.")


# ---------------- settings plumbing ----------------

def save_and_sync(chat_id):
    """Save settings.json locally, push to GitHub when possible."""
    data = st.load_settings()
    st.save_settings(data)
    ok, (_code, msg) = st.sync_to_github()
    return ok, msg


def refresh_menu(chat_id, message_id, screen, cfg):
    screens = {
        "main": (MAIN_TEXT, main_menu_kb()),
        "air": (airports_text(cfg), airports_kb(cfg)),
        "alerts": (alerts_text(cfg), alerts_kb(cfg)),
        "disp": (disp_text(cfg), disp_kb(cfg)),
        "status": (status_text(cfg), kb(
            [[btn("⬅️ رجوع للقائمة", "m:main")]])),
        "help": (HELP_TEXT, kb(
            [[btn("⬅️ رجوع للقائمة", "m:main")]])),
    }
    text, markup = screens[screen]
    edit_message(chat_id, message_id, text, markup)


def live_snapshot(cfg):
    """Live flights for the worker's airports (live feeds only)."""
    wanted = [a for a in cfg.get("airports", []) if a in fc.AIRPORTS]
    if not wanted:
        wanted = ["AAE"]
    live = {}
    for src in (fc.fr24_live_feed(), fc.adsb_lol_live()):
        for ident, v in src.items():
            live.setdefault(ident, fc.new_flight(ident))
            fc.merge_into(live[ident], v)
    rows = []
    for ident, f in live.items():
        o, d = f.get("origin"), f.get("dest")
        if o not in wanted and d not in wanted:
            continue
        o_name, d_name = fc.city(o), fc.city(d)
        if not o_name or not d_name:
            continue
        state = "على الأرض" if f.get("on_ground") is True else \
            ("في الجو" if f.get("on_ground") is False else "غير مؤكد")
        line = f"• {ident} — {o_name} ← {d_name} · {state}"
        extra = []
        if cfg.get("show_aircraft", True):
            if f.get("reg") and fc.reg_confirmed(f):
                extra.append(f.get("reg"))
            name, _seats = fc.aircraft_info(f.get("ac_type"))
            if name and fc.type_confirmed(f):
                extra.append(name)
        if cfg.get("show_speed", True) and f.get("speed_kmh"):
            extra.append(f"{int(round(f['speed_kmh']))} كم/س")
        if extra:
            line += " (" + " · ".join(extra) + ")"
        rows.append(line)
    if not rows:
        return "📡 لا توجد رحلات حية الآن في مطاراتك."
    rows.sort()
    return "📡 رحلاتك الحية الآن:\n" + "\n".join(rows[:15])


# ---------------- update handling ----------------

def handle_update(update):
    msg = update.get("message") or {}
    cb = update.get("callback_query") or {}
    if cb:
        chat_id = cb["message"]["chat"]["id"]
        message_id = cb["message"]["message_id"]
        data = cb.get("data", "")
        cfg_all = st.load_settings()
        cfg = st.get_chat_settings(cfg_all, chat_id)
        note = ""
        screen = None
        if data.startswith("m:"):
            screen = data[2:]
            if screen == "flights":
                text = live_snapshot(cfg)
                edit_message(chat_id, message_id, text, kb(
                    [[btn("🔄 تحديث", "m:flights"),
                      btn("⬅️ رجوع للقائمة", "m:main")]]))
                answer_callback(cb["id"])
                return
        elif data.startswith("t:air:"):
            code = data[6:]
            if code == "all":
                st.set_chat_settings(cfg_all, chat_id,
                                     {"airports": list(st.ALL_AIRPORTS)})
            elif code == "none":
                st.set_chat_settings(cfg_all, chat_id,
                                     {"airports": [cfg["airports"][0]]})
            else:
                st.toggle_airport(cfg_all, chat_id, code)
            ok, msg_sync = save_and_sync(chat_id)
            note = f"\n\n{msg_sync}" if not ok else ""
            cfg = st.get_chat_settings(st.load_settings(), chat_id)
            screen = "air"
        elif data.startswith("t:al:"):
            kind = data[5:]
            cur = cfg.get("alerts", {}).get(kind, True)
            st.set_chat_settings(cfg_all, chat_id,
                                 {"alerts": {kind: not cur}})
            ok, msg_sync = save_and_sync(chat_id)
            note = f"\n\n{msg_sync}" if not ok else ""
            cfg = st.get_chat_settings(st.load_settings(), chat_id)
            screen = "alerts"
        elif data.startswith("t:d:"):
            kind = data[4:]
            if kind == "detail":
                new = "full" if cfg.get("detail") != "full" else "short"
                st.set_chat_settings(cfg_all, chat_id, {"detail": new})
            elif kind == "speed":
                st.set_chat_settings(
                    cfg_all, chat_id,
                    {"show_speed": not cfg.get("show_speed", True)})
            elif kind == "aircraft":
                st.set_chat_settings(
                    cfg_all, chat_id,
                    {"show_aircraft": not cfg.get("show_aircraft", True)})
            ok, msg_sync = save_and_sync(chat_id)
            note = f"\n\n{msg_sync}" if not ok else ""
            cfg = st.get_chat_settings(st.load_settings(), chat_id)
            screen = "disp"
        if screen:
            screens = {
                "main": (MAIN_TEXT, main_menu_kb()),
                "air": (airports_text(cfg) + note, airports_kb(cfg)),
                "alerts": (alerts_text(cfg) + note, alerts_kb(cfg)),
                "disp": (disp_text(cfg) + note, disp_kb(cfg)),
                "status": (status_text(cfg), kb(
                    [[btn("⬅️ رجوع للقائمة", "m:main")]])),
                "help": (HELP_TEXT, kb(
                    [[btn("⬅️ رجوع للقائمة", "m:main")]])),
            }
            text, markup = screens.get(screen, (MAIN_TEXT, main_menu_kb()))
            edit_message(chat_id, message_id, text, markup)
        answer_callback(cb["id"])
        return
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    cfg_all = st.load_settings()
    cfg = st.get_chat_settings(cfg_all, chat_id)
    if text in ("/start",):
        send_message(chat_id,
                     "مرحباً بك في بوت مراقبة المطارات الجزائرية ✈️\n"
                     "سأرسل لك تنبيهات الإقلاع والوصول وقبل 10 دقائق "
                     "لمطاراتك. استخدم القائمة للتحكم في كل شيء.",
                     main_menu_kb())
    elif text in ("/menu", "/settings"):
        send_message(chat_id, MAIN_TEXT, main_menu_kb())
    elif text == "/flights":
        send_message(chat_id, live_snapshot(cfg), kb(
            [[btn("🔄 تحديث", "m:flights"),
              btn("⬅️ رجوع للقائمة", "m:main")]]))
    elif text == "/status":
        send_message(chat_id, status_text(cfg), kb(
            [[btn("⬅️ رجوع للقائمة", "m:main")]]))
    elif text == "/help":
        send_message(chat_id, HELP_TEXT, kb(
            [[btn("⬅️ رجوع للقائمة", "m:main")]]))
    else:
        send_message(chat_id, MAIN_TEXT, main_menu_kb())


# ---------------- runners ----------------

def run_polling():
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set — cannot start the menu bot.",
              file=sys.stderr)
        print("Run: TELEGRAM_BOT_TOKEN=<token> python3 bot.py",
              file=sys.stderr)
        return 1
    try:
        api("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        print(f"[webhook delete] {e}", file=sys.stderr)
    offset = 0
    print("[bot] polling started — menu is live")
    while True:
        try:
            updates = api("getUpdates", {"offset": offset,
                                         "timeout": POLL_TIMEOUT},
                          timeout=POLL_TIMEOUT + 10)
        except Exception as e:
            print(f"[poll] {e}", file=sys.stderr)
            time.sleep(5)
            continue
        for u in updates or []:
            offset = max(offset, u.get("update_id", 0) + 1)
            try:
                handle_update(u)
            except Exception as e:
                print(f"[update {u.get('update_id')}] failed: {e}",
                      file=sys.stderr)
    return 0


class WebhookHandler(BaseHTTPRequestHandler):
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"annaba-flight-bot menu is running")

    def do_POST(self):
        if self.secret:
            got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if got != self.secret:
                self.send_response(403)
                self.end_headers()
                return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            update = json.loads(self.rfile.read(length).decode("utf-8"))
            handle_update(update)
        except Exception as e:
            print(f"[webhook] failed: {e}", file=sys.stderr)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


def run_webhook(port, public_url):
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set — cannot start the menu bot.",
              file=sys.stderr)
        return 1
    if not public_url:
        print("Webhook mode needs --public-url https://<your-domain>/",
              file=sys.stderr)
        return 1
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    payload = {"url": public_url.rstrip("/") + "/"}
    if secret:
        payload["secret_token"] = secret
    try:
        api("setWebhook", payload)
        print(f"[bot] webhook set to {payload['url']}")
    except Exception as e:
        print(f"[webhook set] failed: {e}", file=sys.stderr)
        return 1
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    print(f"[bot] webhook server listening on :{port}")
    server.serve_forever()
    return 0


def main():
    import argparse
    p = argparse.ArgumentParser(description="Annaba flight bot — menu")
    p.add_argument("--webhook", action="store_true",
                   help="webhook mode (needs --public-url)")
    p.add_argument("--port", type=int,
                   default=int(os.environ.get("PORT", "10000")))
    p.add_argument("--public-url", default=os.environ.get("PUBLIC_URL", ""))
    args = p.parse_args()
    if args.webhook:
        return run_webhook(args.port, args.public_url)
    return run_polling()


if __name__ == "__main__":
    raise SystemExit(main())
