#!/usr/bin/env python3
"""
Annaba Airport (AAE / DABB) flight watch — free, keyless, standalone.

Runs on GitHub Actions every 5 minutes. No API keys, no paid services.
Sources (best effort, merged):
  1. OpenSky Network (free, no key) — live ADS-B traffic + arrivals/departures
     for DAAB, and live positions in a box around Annaba.
  2. Flightradar24 airport boards (free web pages, no login) — schedule +
     charter/cargo/ambulance flights that passenger schedules may miss.
Alerts go to WhatsApp via CallMeBot (free): the user stores
CALLMEBOT_PHONE and CALLMEBOT_APIKEY as GitHub repo secrets.
State lives in state.json, committed back to the repo by the workflow.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ICAO = "DAAB"
IATA = "AAE"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
# Box around Annaba airport (36.82N, 7.81E)
BBOX = {"lamin": 36.4, "lomin": 7.0, "lamax": 37.3, "lomax": 8.6}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

# Arabic city names for the airports we see most (extend freely)
CITIES = {
    "ALG": "الجزائر", "AAE": "عنابة", "ORN": "وهران", "TMR": "تمنراست",
    "MRS": "مرسيليا", "ORY": "باريس أورلي", "CDG": "باريس", "LYS": "ليون",
    "MED": "المدينة", "JED": "جدة", "IST": "إسطنبول", "CAI": "القاهرة",
    "TUN": "تونس", "CMN": "الدار البيضاء", "MAD": "مدريد", "BCN": "برشلونة",
    "LIL": "ليل", "TLS": "تولوز", "NTE": "نانت", "MPL": "مونبلييه",
    "LHR": "لندن", "FRA": "فرانكفورت", "FCO": "روما", "BRU": "بروكسل",
    "GVA": "جنيف", "ZRH": "زيورخ", "YYZ": "تورونتو", "YUL": "مونتريال",
    "DJE": "جربة", "CZL": "قسنطينة", "BSK": "بسكرة", "ELU": "الوادي",
    "HRM": "حاسي مسعود", "IAM": "إليزي", "TGR": "تقرت", "OGX": "ورقلة",
}


def city(code):
    return CITIES.get(code, code or "؟")


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        # OpenSky answers 404 with an empty list when no flights match.
        if e.code == 404:
            return []
        raise


def get_text(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fmt_time(ts):
    """Unix timestamp -> HH:MM Algiers time (UTC+1, no DST in Algeria)."""
    if not ts:
        return "؟"
    return time.strftime("%H:%M", time.gmtime(ts + 3600))


def icao_to_iata(code):
    """Best-effort ICAO->IATA for Algerian/French airports we know."""
    m = {"DAAG": "ALG", "DABB": "AAE", "DAAB": "AAE", "DAOO": "ORN", "DAAT": "TMR",
         "DAUZ": "CZL", "DABC": "BSK", "DAUH": "HRM", "DAOR": "OGX",
         "LFPO": "ORY", "LFPG": "CDG", "LFLL": "LYS", "LFML": "MRS",
         "OEMA": "MED", "OEJN": "JED", "LTFM": "IST", "HECA": "CAI",
         "DTTA": "TUN", "GMMN": "CMN", "LEMD": "MAD", "LEBL": "BCN",
         "LFQQ": "LIL", "LFBO": "TLS", "LFRS": "NTE", "LFMT": "MPL",
         "EGLL": "LHR", "EDDF": "FRA", "LIRF": "FCO", "EBBR": "BRU",
         "LSGG": "GVA", "LSZH": "ZRH", "CYYZ": "YYZ", "CYUL": "YUL",
         "DTTJ": "DJE", "DAUE": "ELU", "DAUT": "TGR", "DAAI": "IAM"}
    return m.get(code, code or "؟")


# ---------------- sources ----------------

def opensky_flights():
    """Arrivals + departures for DAAB in the last 12 hours (OpenSky)."""
    now = int(time.time())
    flights = {}
    for kind, api in (("arrival", "arrival"), ("departure", "departure")):
        url = (f"https://opensky-network.org/api/flights/{api}"
               f"?airport={ICAO}&begin={now - 12 * 3600}&end={now}")
        try:
            for f in get_json(url):
                ident = (f.get("callsign") or "").strip()
                if not ident:
                    continue
                key = f"{ident}-{f.get('firstSeen', 0) // 86400}"
                flights.setdefault(key, {
                    "ident": ident,
                    "origin": icao_to_iata(f.get("estDepartureAirport")),
                    "dest": icao_to_iata(f.get("estArrivalAirport")),
                    "first_seen": f.get("firstSeen"),
                    "last_seen": f.get("lastSeen"),
                    "source": "opensky",
                })
        except Exception as e:
            print(f"[opensky {kind}] failed: {e}", file=sys.stderr)
    return flights


def opensky_live():
    """Aircraft currently in the air near Annaba (OpenSky states)."""
    q = "&".join(f"{k}={v}" for k, v in BBOX.items())
    try:
        data = get_json(f"https://opensky-network.org/api/states/all?{q}")
    except Exception as e:
        print(f"[opensky live] failed: {e}", file=sys.stderr)
        return {}
    out = {}
    for s in data.get("states") or []:
        ident = (s[1] or "").strip()
        if not ident:
            continue
        out[ident] = {
            "ident": ident,
            "origin": (s[2] or "؟").strip(),
            "on_ground": bool(s[8]),
            "altitude_m": s[7],
            "lat": s[6], "lon": s[5], "velocity": s[9],
            "source": "opensky-live",
        }
    return out


def fr24_board(kind):
    """Flightradar24 airport board (arrivals|departures) — best effort.
    The page is server-rendered; flight rows carry data-flight attributes
    and readable times. Returns {ident: {...}}; {} on any failure."""
    url = f"https://www.flightradar24.com/data/airports/aae/{kind}"
    try:
        html = get_text(url)
    except Exception as e:
        print(f"[fr24 {kind}] fetch failed: {e}", file=sys.stderr)
        return {}
    out = {}
    # Rows look like: <tr ... data-flight="AH6007" ...> with time cells.
    for m in re.finditer(r'data-flight="([A-Z0-9]{2,3}\d{1,4})"', html):
        ident = m.group(1)
        out.setdefault(ident, {"ident": ident, "source": "fr24", "board": kind})
    # Also catch plain flight-number mentions with a time nearby.
    for m in re.finditer(r'\b(AH|SV|AF|TK|QR|TU|AT|AH)\s?(\d{3,4})\b', html):
        ident = m.group(1) + m.group(2)
        out.setdefault(ident, {"ident": ident, "source": "fr24", "board": kind})
    print(f"[fr24 {kind}] found {len(out)} idents")
    return out


# ---------------- state / alerts ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"flights": {}, "alerted": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)


def send_whatsapp(text):
    """Send via GREEN-API (primary, reliable) or CallMeBot (fallback).

    GREEN-API (free Developer plan): set repo secrets
      GREEN_API_ID_INSTANCE, GREEN_API_TOKEN, GREEN_API_PHONE
      (phone in international format without +, e.g. 213XXXXXXXXX).
    CallMeBot fallback: CALLMEBOT_PHONE + CALLMEBOT_APIKEY.
    """
    gid = os.environ.get("GREEN_API_ID_INSTANCE", "")
    gtoken = os.environ.get("GREEN_API_TOKEN", "")
    gphone = os.environ.get("GREEN_API_PHONE", "")
    if gid and gtoken and gphone:
        url = (f"https://api.green-api.com/waInstance{gid}"
               f"/sendMessage/{gtoken}")
        payload = json.dumps(
            {"chatId": f"{gphone}@c.us", "message": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json", **UA})
        try:
            print("[whatsapp green-api] sending:", text)
            with urllib.request.urlopen(req, timeout=25) as r:
                print(r.read().decode("utf-8", "replace")[:200])
            return True
        except Exception as e:
            print(f"[whatsapp green-api] failed: {e}", file=sys.stderr)
            return False
    phone = os.environ.get("CALLMEBOT_PHONE", "")
    apikey = os.environ.get("CALLMEBOT_APIKEY", "")
    if not phone or not apikey:
        print("[whatsapp] no sender configured — alert NOT sent:", text)
        return False
    q = urllib.parse.urlencode({"phone": phone, "text": text, "apikey": apikey})
    url = f"https://api.callmebot.com/whatsapp.php?{q}"
    try:
        print("[whatsapp callmebot] sending:", text)
        print(get_text(url, timeout=25)[:200])
        return True
    except Exception as e:
        print(f"[whatsapp callmebot] failed: {e}", file=sys.stderr)
        return False


def main():
    state = load_state()
    known = state.get("flights", {})
    alerted = set(state.get("alerted", []))
    now = int(time.time())

    merged = {}
    for src in (opensky_flights(), opensky_live()):
        for k, v in src.items():
            merged.setdefault(v["ident"], v)
    fr24_arr = fr24_board("arrivals")
    fr24_dep = fr24_board("departures")
    for ident, v in {**fr24_arr, **fr24_dep}.items():
        merged.setdefault(ident, v)

    alerts = []
    for ident, f in merged.items():
        prev = known.get(ident)
        origin = f.get("origin") or (prev or {}).get("origin") or "؟"
        dest = f.get("dest") or (prev or {}).get("dest") or "؟"
        # Flightradar24-only flights have no origin/dest from OpenSky;
        # keep them as "new flight seen on FR24" alerts.
        if prev is None:
            if f.get("source") == "fr24":
                alerts.append(
                    f"🛫 رحلة جديدة على لوحة عنابة: {ident} "
                    f"({f.get('board', '')} — مصدر Flightradar24)")
            else:
                if origin in ("؟", None):
                    alerts.append(f"🛫 رحلة جديدة: {ident} إلى {city(dest)}")
                else:
                    alerts.append(
                        f"🛫 رحلة جديدة: {ident} من {city(origin)} "
                        f"إلى {city(dest)}")
        elif f.get("on_ground") is False and prev.get("on_ground") is True:
            alerts.append(f"🛫 خرجت الرحلة {ident} من {city(origin)} "
                          f"إلى {city(dest)} الآن")
        known[ident] = {**f, "last_seen": now}

    # "10 minutes to arrival": for flights bound for AAE, estimate ETA
    # from live position + speed (haversine to Annaba 36.82N 7.81E).
    import math
    for ident, f in merged.items():
        # Any aircraft near Annaba, airborne, low enough to be landing,
        # with ETA <= 12 min. Overflights are usually above 6000 m.
        if (f.get("on_ground") is False and f.get("lat") is not None
                and (f.get("altitude_m") or 99999) < 6000):
            lat, lon, v = f.get("lat"), f.get("lon"), f.get("velocity")
            if lat is None or lon is None or not v:
                continue
            dlat = math.radians(36.82 - lat)
            dlon = math.radians(7.81 - lon)
            a = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat))
                 * math.cos(math.radians(36.82)) * math.sin(dlon / 2) ** 2)
            dist_km = 6371 * 2 * math.asin(math.sqrt(a))
            eta_min = dist_km * 1000 / v / 60
            if eta_min <= 12:
                key = f"eta10-{ident}"
                if key not in alerted:
                    alerts.append(
                        f"⏰ بقي حوالي {max(1, round(eta_min))} دقائق لوصول "
                        f"الرحلة {ident} من {city(f.get('origin'))} "
                        f"إلى {city(IATA)}")
                    alerted.add(key)

    fresh = []
    first_run = not state.get("last_run")
    for a in alerts:
        if a not in alerted:
            fresh.append(a)
            alerted.add(a)
    if first_run:
        # First run only builds the baseline — no alerts for flights
        # that already existed before the bot started.
        print(f"first run: baseline of {len(merged)} flights, no alerts sent")
        fresh = []
    sent = 0
    for a in fresh:
        if send_whatsapp(a):
            sent += 1

    # Prune flights not seen for 6 hours.
    known = {k: v for k, v in known.items()
             if now - v.get("last_seen", 0) < 6 * 3600}
    state["flights"] = known
    state["alerted"] = sorted(alerted)[-500:]
    state["last_run"] = now
    save_state(state)
    print(f"done: {len(merged)} flights merged, {sent} alerts actually "
          f"sent ({len(fresh)} prepared)")


if __name__ == "__main__":
    main()
