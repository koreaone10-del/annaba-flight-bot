#!/usr/bin/env python3
"""
Algeria airports flight watch — free, keyless, standalone.

Runs on GitHub Actions. No API keys, no paid services.
Sources (best effort, merged per airport):
  1. OpenSky Network (free, no key) — live ADS-B traffic + arrivals/departures.
  2. Flightradar24 airport boards (free web pages, no login) — schedule +
     charter/cargo/ambulance flights that passenger schedules may miss.
Alerts go to WhatsApp via GREEN-API (primary) or CallMeBot (fallback).
State lives in state.json, committed back to the repo by the workflow.

Billing honesty: GitHub bills Actions per whole minute per job (1 min
minimum). A 5-minute cadence = 288 runs/day = ~8,640 min/month, far above
the 2,000 free minutes. The default cadence here is every 30 minutes
(~1,440 min/month), which fits the free tier. For 5-minute alerts use the
Muse watch or a Cloudflare Worker; see README.
"""
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

# IATA -> (ICAO, lat, lon, Arabic name). 16 Algerian airports with service.
AIRPORTS = {
    "ALG": ("DAAG", 36.69, 3.22, "الجزائر"),
    "ORN": ("DAOO", 35.63, -0.61, "وهران"),
    "AAE": ("DABB", 36.82, 7.81, "عنابة"),
    "CZL": ("DAUZ", 36.28, 6.62, "قسنطينة"),
    "BJA": ("DABD", 36.71, 5.07, "بجاية"),
    "TLM": ("DAON", 35.01, -1.45, "تلمسان"),
    "SIF": ("DABS", 36.18, 5.41, "سطيف"),
    "BSK": ("DABC", 34.79, 5.74, "بسكرة"),
    "HRM": ("DAUH", 31.67, 6.14, "حاسي مسعود"),
    "OGX": ("DAOR", 31.93, 5.40, "ورقلة"),
    "TMR": ("DAAT", 22.81, 5.45, "تمنراست"),
    "TGR": ("DAUT", 33.06, 6.09, "تقرت"),
    "ELU": ("DAUE", 33.51, 6.78, "الوادي"),
    "IAM": ("DAAI", 28.05, 9.64, "إليزي"),
    "GHA": ("DAUG", 32.38, 3.79, "غرداية"),
    "TIN": ("DAOF", 27.70, -8.17, "تندوف"),
}

CITIES = {
    # Algeria
    "ALG": "الجزائر", "AAE": "عنابة", "ORN": "وهران", "TMR": "تمنراست",
    "CZL": "قسنطينة", "BJA": "بجاية", "TLM": "تلمسان", "SIF": "سطيف",
    "BSK": "بسكرة", "HRM": "حاسي مسعود", "OGX": "ورقلة", "TGR": "تقرت",
    "ELU": "الوادي", "IAM": "إليزي", "GHA": "غرداية", "TIN": "تندوف",
    # France / Europe
    "MRS": "مرسيليا", "ORY": "باريس", "CDG": "باريس", "LYS": "ليون",
    "NTE": "نانت", "TLS": "تولوز", "LIL": "ليل", "MPL": "مونبلييه",
    "BOD": "بوردو", "AJA": "أجاكسيو", "BIA": "باستيا",
    "LHR": "لندن", "LGW": "لندن", "STN": "لندن", "MAN": "مانشستر",
    "FRA": "فرانكفورت", "MUC": "ميونخ", "DUS": "دوسلدورف",
    "AMS": "أمستردام", "BRU": "بروكسل", "CRL": "شارلروا",
    "GVA": "جنيف", "ZRH": "زيورخ", "FCO": "روما", "MXP": "ميلانو",
    "VIE": "فيينا", "LIS": "لشبونة", "OPO": "بورتو",
    "MAD": "مدريد", "BCN": "برشلونة", "PMI": "مايوركا", "VLC": "فالنسيا",
    "ALC": "أليكانتي", "CPH": "كوبنهاغن", "OSL": "أوسلو",
    "ARN": "ستوكهولم", "WAW": "وارسو", "PRG": "براغ", "BUD": "بودابست",
    "ATH": "أثينا",
    # Turkey / Middle East
    "IST": "إسطنبول", "SAW": "إسطنبول", "AYT": "أنطاليا", "ESB": "أنقرة",
    "DOH": "الدوحة", "DXB": "دبي", "AUH": "أبوظبي", "RUH": "الرياض",
    "JED": "جدة", "MED": "المدينة", "CAI": "القاهرة",
    # Tunisia / Morocco (expansion)
    "TUN": "تونس", "MIR": "المنستير", "DJE": "جربة", "NBE": "انفيذة",
    "SFA": "صفاقس", "TOE": "توزر", "GAF": "قفصة", "TAB": "طبرقة",
    "CMN": "الدار البيضاء", "RAK": "مراكش", "AGA": "أكادير",
    "FEZ": "فاس", "TNG": "طنجة", "RBA": "الرباط", "OUD": "وجدة",
    "NDR": "الناظور", "TTU": "تطوان", "ESU": "الصويرة",
}


def city(code):
    """Arabic city name for a known IATA airport code, else None."""
    return CITIES.get(code)


def now_hhmm():
    import datetime
    try:
        tz = datetime.timezone(datetime.timedelta(hours=1))  # Africa/Algiers
        return datetime.datetime.now(tz).strftime("%H:%M")
    except Exception:
        return time.strftime("%H:%M")


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:  # OpenSky: 404 + empty list = no flights
            return []
        raise


def get_text(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def icao_to_iata(code):
    m = {"DAAG": "ALG", "DABB": "AAE", "DAAB": "AAE", "DAOO": "ORN",
         "DAAT": "TMR", "DAUZ": "CZL", "DABC": "BSK", "DAUH": "HRM",
         "DAOR": "OGX", "DAUT": "TGR", "DAUE": "ELU", "DAAI": "IAM",
         "DABD": "BJA", "DAON": "TLM", "DABS": "SIF", "DAUG": "GHA",
         "DAOF": "TIN",
         "LFPO": "ORY", "LFPG": "CDG", "LFLL": "LYS", "LFML": "MRS",
         "OEMA": "MED", "OEJN": "JED", "LTFM": "IST", "HECA": "CAI",
         "DTTA": "TUN", "GMMN": "CMN", "LEMD": "MAD", "LEBL": "BCN",
         "LFQQ": "LIL", "LFBO": "TLS", "LFRS": "NTE", "LFMT": "MPL",
         "EGLL": "LHR", "EDDF": "FRA", "LIRF": "FCO", "EBBR": "BRU",
         "LSGG": "GVA", "LSZH": "ZRH", "CYYZ": "YYZ", "CYUL": "YUL",
         "DTTJ": "DJE"}
    return m.get(code, code or "؟")


# ---------------- sources (per airport) ----------------

def opensky_flights(icao):
    now = int(time.time())
    flights = {}
    for api in ("arrival", "departure"):
        url = (f"https://opensky-network.org/api/flights/{api}"
               f"?airport={icao}&begin={now - 12 * 3600}&end={now}")
        try:
            for f in get_json(url):
                ident = (f.get("callsign") or "").strip()
                if not ident:
                    continue
                flights.setdefault(ident, {
                    "ident": ident,
                    "origin": icao_to_iata(f.get("estDepartureAirport")),
                    "dest": icao_to_iata(f.get("estArrivalAirport")),
                    "first_seen": f.get("firstSeen"),
                    "last_seen": f.get("lastSeen"),
                    "source": "opensky",
                })
        except Exception as e:
            print(f"[opensky {icao} {api}] failed: {e}", file=sys.stderr)
    return flights


def opensky_live(lat, lon):
    q = (f"lamin={lat - 0.45}&lomin={lon - 0.8}"
         f"&lamax={lat + 0.45}&lomax={lon + 0.8}")
    try:
        data = get_json(f"https://opensky-network.org/api/states/all?{q}")
    except Exception as e:
        print(f"[opensky live {lat},{lon}] failed: {e}", file=sys.stderr)
        return {}
    out = {}
    for s in data.get("states") or []:
        ident = (s[1] or "").strip()
        if not ident:
            continue
        out[ident] = {
            "ident": ident,
            "country": (s[2] or "").strip(),  # country name, NEVER an airport
            "on_ground": bool(s[8]),
            "altitude_m": s[7],
            "lat": s[6], "lon": s[5], "velocity": s[9],
            "source": "opensky-live",
        }
    return out


def fr24_board(iata, kind):
    url = f"https://www.flightradar24.com/data/airports/{iata.lower()}/{kind}"
    try:
        html = get_text(url)
    except Exception as e:
        print(f"[fr24 {iata} {kind}] fetch failed: {e}", file=sys.stderr)
        return {}
    out = {}
    for m in re.finditer(r'data-flight="([A-Z0-9]{2,3}\d{1,4})"', html):
        out.setdefault(m.group(1), {"ident": m.group(1), "source": "fr24",
                                    "board": kind})
    for m in re.finditer(r'\b(AH|SV|AF|TK|QR|TU|AT)\s?(\d{3,4})\b', html):
        ident = m.group(1) + m.group(2)
        out.setdefault(ident, {"ident": ident, "source": "fr24",
                               "board": kind})
    print(f"[fr24 {iata} {kind}] found {len(out)} idents")
    return out


def fetch_airport(iata):
    icao, lat, lon, _name = AIRPORTS[iata]
    merged = {}
    for src in (opensky_flights(icao), opensky_live(lat, lon)):
        for ident, v in src.items():
            merged.setdefault(ident, v)
    for kind in ("arrivals", "departures"):
        for ident, v in fr24_board(iata, kind).items():
            merged.setdefault(ident, v)
    return iata, merged


# ---------------- state / alerts ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"airports": {}, "alerted": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)


def send_whatsapp(text):
    """GREEN-API (primary) or CallMeBot (fallback).

    Sends to the owner's DM (GREEN_API_PHONE) AND to the group
    (GREEN_API_GROUP_ID, a chatId ending in @g.us) when set.
    """
    gid = os.environ.get("GREEN_API_ID_INSTANCE", "")
    gtoken = os.environ.get("GREEN_API_TOKEN", "")
    gphone = os.environ.get("GREEN_API_PHONE", "")
    group = os.environ.get("GREEN_API_GROUP_ID", "")
    if gid and gtoken and (gphone or group):
        targets = []
        if gphone:
            targets.append(f"{gphone}@c.us")
        if group:
            targets.append(group)
        ok = True
        for chat_id in targets:
            url = (f"https://api.green-api.com/waInstance{gid}"
                   f"/sendMessage/{gtoken}")
            payload = json.dumps(
                {"chatId": chat_id, "message": text}).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json", **UA})
            try:
                print(f"[whatsapp green-api -> {chat_id}] sending:", text)
                with urllib.request.urlopen(req, timeout=25) as r:
                    print(r.read().decode("utf-8", "replace")[:200])
            except Exception as e:
                print(f"[whatsapp green-api -> {chat_id}] failed: {e}",
                      file=sys.stderr)
                ok = False
        return ok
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


def eta_minutes(lat, lon, velocity, t_lat, t_lon):
    if lat is None or lon is None or not velocity:
        return None
    dlat = math.radians(t_lat - lat)
    dlon = math.radians(t_lon - lon)
    a = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat))
         * math.cos(math.radians(t_lat)) * math.sin(dlon / 2) ** 2)
    dist_km = 6371 * 2 * math.asin(math.sqrt(a))
    return dist_km * 1000 / velocity / 60


def main():
    wanted = os.environ.get("AIRPORTS", ",".join(AIRPORTS)).split(",")
    wanted = [w.strip().upper() for w in wanted if w.strip().upper() in AIRPORTS]
    state = load_state()
    known_all = state.get("airports", {})
    alerted = set(state.get("alerted", []))
    now = int(time.time())
    first_run = not state.get("last_run")

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = dict(ex.map(fetch_airport, wanted))

    alerts = []
    for iata, merged in results.items():
        _icao, lat, lon, aname = AIRPORTS[iata]
        known = known_all.setdefault(iata, {})
        for ident, f in merged.items():
            prev = known.get(ident)
            # Only real airport codes count as origin/dest (never a country
            # name from live traffic, never "؟"). Unknown = no alert.
            origin = f.get("origin") or (prev or {}).get("origin")
            dest = f.get("dest") or (prev or {}).get("dest")
            o_name, d_name = city(origin), city(dest)
            t = now_hhmm()
            if prev is None:
                # NEW — but already flying: first sighting of an active
                # flight. The takeoff happened far from this airport's
                # live box (e.g. TMR->AAE), so the ground->air transition
                # was never seen. Use OpenSky firstSeen as the departure
                # signal: seen within the last 45 min = just departed.
                fs = f.get("first_seen")
                ls = f.get("last_seen")
                active_now = (f.get("on_ground") is False
                              or (ls and now - ls <= 15 * 60))
                if (fs and now - fs <= 45 * 60 and o_name and d_name
                        and active_now):
                    dep_t = time.strftime(
                        "%H:%M", time.localtime(fs))
                    if origin == iata:
                        alerts.append(f"إنطلاق رحلة {ident} من {o_name} "
                                      f"إلى {d_name} على {dep_t}")
                    elif dest == iata:
                        alerts.append(f"الآن خروج رحلة {ident} من {o_name} "
                                      f"إلى {d_name} على {dep_t}")
                # NEW — but already on the ground at this airport and
                # recently active: it just landed (ADS-B still on after
                # touchdown). Position must be near the airport.
                elif (f.get("on_ground") is True and dest == iata
                        and f.get("lat") is not None
                        and abs(f["lat"] - lat) < 0.15
                        and abs(f["lon"] - lon) < 0.2):
                    ls = f.get("last_seen")
                    if ls and now - ls <= 30 * 60:
                        alerts.append(f"وصلت رحلة {ident} إلى {aname} الآن")
                # otherwise: new flight enters state silently, NO alert.
            elif (f.get("on_ground") is False
                    and prev.get("on_ground") is True
                    and o_name and d_name):
                # Takeoff. Two wordings, as the user wrote them:
                # leaving a watched airport = "إنطلاق رحلة ..."
                # leaving elsewhere toward a watched airport = "الآن خروج ..."
                if origin == iata:
                    alerts.append(f"إنطلاق رحلة {ident} من {o_name} "
                                  f"إلى {d_name} على {t}")
                elif dest == iata:
                    alerts.append(f"الآن خروج رحلة {ident} من {o_name} "
                                  f"إلى {d_name} على {t}")
            elif (f.get("on_ground") is True
                    and prev.get("on_ground") is False
                    and dest == iata):
                alerts.append(f"وصلت رحلة {ident} إلى {aname} الآن")
            known[ident] = {**f, "last_seen": now}
        # ETA alerts: airborne, low, heading for this airport.
        for ident, f in merged.items():
            if (f.get("on_ground") is False and f.get("lat") is not None
                    and (f.get("altitude_m") or 99999) < 6000):
                eta = eta_minutes(f["lat"], f["lon"], f.get("velocity"),
                                  lat, lon)
                if eta is not None and eta <= 12:
                    key = f"eta10-{iata}-{ident}"
                    if key not in alerted:
                        o_name = city(f.get("origin"))
                        if o_name:
                            mins = max(5, round(eta / 5) * 5)
                            alerts.append(
                                f"بقي {mins} دقائق على وصول رحلة {ident} "
                                f"من {o_name} إلى {aname}.")
                            alerted.add(key)
        known_all[iata] = {k: v for k, v in known.items()
                           if now - v.get("last_seen", 0) < 6 * 3600}

    fresh = []
    for a in alerts:
        if a not in alerted:
            fresh.append(a)
            alerted.add(a)
    if first_run:
        print(f"first run: baseline of "
              f"{sum(len(v) for v in results.values())} flights, no alerts")
        fresh = []
    sent = 0
    for a in fresh:
        if send_whatsapp(a):
            sent += 1

    state["airports"] = known_all
    state["alerted"] = sorted(alerted)[-1000:]
    state["last_run"] = now
    save_state(state)
    print(f"done: {sum(len(v) for v in results.values())} flights merged "
          f"across {len(results)} airports, {sent} alerts actually sent "
          f"({len(fresh)} prepared)")


if __name__ == "__main__":
    main()
