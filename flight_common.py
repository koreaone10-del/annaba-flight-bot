#!/usr/bin/env python3
"""Shared flight data layer for the Annaba / Algeria airports bot (v2).

Used by BOTH:
  * check_flights.py — the GitHub Actions checker (alerts every 30 min)
  * bot.py — the interactive Telegram menu bot (airport choice, settings)

Stdlib only. No keys. No paid services.

Accuracy rules (learned 28 Nov 2026 — boards lag 10+ min on domestic
ATR departures, FlightAware may never record a departure/landing at all):
  * A board status of Scheduled is a PLAN, never proof of anything.
  * A departure/arrival alert needs LIVE corroboration: a live ADS-B
    position (OpenSky / FR24 live / adsb.lol), an actual firstSeen /
    lastSeen from OpenSky, or a Landed state on the FR24 board.
  * Registration + aircraft type are only trusted when a LIVE source
    reports them (FR24 live feed, adsb.lol, OpenSky aircraft metadata),
    or when two independent sources agree. A board ident alone proves
    nothing about the airframe.
  * Speed comes only from live ADS-B ground speed (knots -> km/h).
  * Passenger count: NO public free source publishes live passenger
    numbers. We show the aircraft's typical SEAT CAPACITY instead and
    label it as capacity, never as passengers. Never invent a number.
"""
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

# IATA -> (ICAO, lat, lon, Arabic name). 16 Algerian airports.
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
    "ALG": "الجزائر", "AAE": "عنابة", "ORN": "وهران", "TMR": "تمنراست",
    "CZL": "قسنطينة", "BJA": "بجاية", "TLM": "تلمسان", "SIF": "سطيف",
    "BSK": "بسكرة", "HRM": "حاسي مسعود", "OGX": "ورقلة", "TGR": "تقرت",
    "ELU": "الوادي", "IAM": "إليزي", "GHA": "غرداية", "TIN": "تندوف",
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
    "IST": "إسطنبول", "SAW": "إسطنبول", "AYT": "أنطاليا", "ESB": "أنقرة",
    "DOH": "الدوحة", "DXB": "دبي", "AUH": "أبوظبي", "RUH": "الرياض",
    "JED": "جدة", "MED": "المدينة", "CAI": "القاهرة",
    "TUN": "تونس", "MIR": "المنستير", "DJE": "جربة", "NBE": "انفيذة",
    "SFA": "صفاقس", "TOE": "توزر", "GAF": "قفصة", "TAB": "طبرقة",
    "CMN": "الدار البيضاء", "RAK": "مراكش", "AGA": "أكادير",
    "FEZ": "فاس", "TNG": "طنجة", "RBA": "الرباط", "OUD": "وجدة",
    "NDR": "الناظور", "TTU": "تطوان", "ESU": "الصويرة",
}

# ICAO aircraft type -> (Arabic name, typical seat capacity ≈).
# Capacity is the airframe's seats, NOT the passengers on board.
AIRCRAFT = {
    "AT72": ("إيه تي آر 72-600", 70),
    "AT76": ("إيه تي آر 72-600", 70),
    "AT75": ("إيه تي آر 72-500", 70),
    "AT45": ("إيه تي آر 42", 48),
    "DH8D": ("داش 8 Q400", 78),
    "B738": ("بوينغ 737-800", 189),
    "B38M": ("بوينغ 737 ماكس 8", 189),
    "B739": ("بوينغ 737-900", 215),
    "B734": ("بوينغ 737-400", 140),
    "A320": ("إيرباص A320", 180),
    "A20N": ("إيرباص A320neo", 180),
    "A321": ("إيرباص A321", 220),
    "A21N": ("إيرباص A321neo", 220),
    "A332": ("إيرباص A330-200", 263),
    "A333": ("إيرباص A330-300", 277),
    "A359": ("إيرباص A350-900", 325),
    "B789": ("بوينغ 787-9", 290),
    "B77W": ("بوينغ 777-300", 365),
    "E190": ("إمبراير 190", 100),
    "CRJ9": ("بومباردييه CRJ900", 90),
    "CRJX": ("بومباردييه CRJ1000", 100),
    "F50": ("فوكر 50", 50),
    "A343": ("إيرباص A340-300", 300),
    "B763": ("بوينغ 767-300", 250),
}


def city(code):
    return CITIES.get(code)


def aircraft_info(ac_type):
    """(Arabic name, seats) for an ICAO type code, or (code, None)."""
    if not ac_type:
        return None, None
    return AIRCRAFT.get(ac_type.upper(), (ac_type.upper(), None))


def now_hhmm():
    import datetime
    try:
        tz = datetime.timezone(datetime.timedelta(hours=1))
        return datetime.datetime.now(tz).strftime("%H:%M")
    except Exception:
        return time.strftime("%H:%M")


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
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
         "LSGG": "GVA", "LSZH": "ZRH", "DTTJ": "DJE"}
    return m.get(code, code or "؟")


def new_flight(ident):
    """Empty merged flight record with per-field evidence tracking."""
    return {
        "ident": ident,
        "origin": None, "dest": None,
        "reg": None, "reg_sources": set(),
        "ac_type": None, "type_sources": set(),
        "speed_kmh": None, "altitude_m": None,
        "lat": None, "lon": None, "on_ground": None,
        "first_seen": None, "last_seen": None,
        "dep_time": None, "dep_sources": set(),
        "arr_time": None, "arr_sources": set(),
        "sources": set(),
    }


def merge_into(dst, src):
    """Merge one source's record into the merged record, tracking evidence.

    Registration/type: a live source wins; two agreeing sources confirm.
    Times: earliest live evidence wins; a board time never overrides live.
    """
    dst["sources"].add(src.get("source", "?"))
    for k in ("origin", "dest"):
        if src.get(k) and not dst.get(k):
            dst[k] = src[k]
    if src.get("reg"):
        if not dst.get("reg"):
            dst["reg"] = src["reg"]
            dst["reg_sources"].add(src.get("source", "?"))
        elif dst["reg"] == src["reg"]:
            dst["reg_sources"].add(src.get("source", "?"))
        # conflict: keep the live source's value, drop the other
        elif src.get("source") in ("fr24-live", "adsb.lol", "opensky-meta"):
            dst["reg"] = src["reg"]
            dst["reg_sources"] = {src["source"]}
    if src.get("ac_type"):
        if not dst.get("ac_type"):
            dst["ac_type"] = src["ac_type"]
            dst["type_sources"].add(src.get("source", "?"))
        elif dst["ac_type"] == src["ac_type"]:
            dst["type_sources"].add(src.get("source", "?"))
        elif src.get("source") in ("fr24-live", "adsb.lol", "opensky-meta"):
            dst["ac_type"] = src["ac_type"]
            dst["type_sources"] = {src["source"]}
    if src.get("speed_kmh") is not None:
        dst["speed_kmh"] = src["speed_kmh"]
    if src.get("altitude_m") is not None:
        dst["altitude_m"] = src["altitude_m"]
    if src.get("lat") is not None:
        dst["lat"] = src["lat"]
        dst["lon"] = src["lon"]
    if src.get("on_ground") is not None:
        dst["on_ground"] = src["on_ground"]
    for k in ("first_seen", "last_seen"):
        if src.get(k):
            dst[k] = src[k] if not dst.get(k) else dst[k]
    if src.get("dep_time"):
        if not dst.get("dep_time"):
            dst["dep_time"] = src["dep_time"]
            dst["dep_sources"].add(src.get("source", "?"))
        elif dst["dep_time"] == src["dep_time"]:
            dst["dep_sources"].add(src.get("source", "?"))
    if src.get("arr_time"):
        if not dst.get("arr_time"):
            dst["arr_time"] = src["arr_time"]
            dst["arr_sources"].add(src.get("source", "?"))
        elif dst["arr_time"] == src["arr_time"]:
            dst["arr_sources"].add(src.get("source", "?"))
    return dst


def reg_confirmed(f):
    """Registration trusted: live source, or 2+ agreeing sources."""
    return bool(f.get("reg")) and (
        len(f.get("reg_sources") or []) >= 2
        or bool((f.get("reg_sources") or set())
                & {"fr24-live", "adsb.lol", "opensky-meta"}))


def type_confirmed(f):
    return bool(f.get("ac_type")) and (
        len(f.get("type_sources") or []) >= 2
        or bool((f.get("type_sources") or set())
                & {"fr24-live", "adsb.lol", "opensky-meta"}))


def evidence_summary(f):
    """Short Arabic note of which sources agree (for the detail line)."""
    parts = []
    if f.get("reg") and reg_confirmed(f):
        parts.append("التسجيل مؤكد")
    if f.get("ac_type") and type_confirmed(f):
        parts.append("النوع مؤكد")
    n = len(f.get("sources") or [])
    parts.append(f"{n} مصادر" if n > 1 else "مصدر واحد")
    return " · ".join(parts)


# ---------------- sources ----------------

def opensky_flights(icao):
    """OpenSky arrivals/departures for one airport (12h window)."""
    now = int(time.time())
    out = {}
    for api in ("arrival", "departure"):
        url = (f"https://opensky-network.org/api/flights/{api}"
               f"?airport={icao}&begin={now - 12 * 3600}&end={now}")
        try:
            for rec in get_json(url):
                ident = (rec.get("callsign") or "").strip()
                if not ident:
                    continue
                item = new_flight(ident)
                item.update({
                    "origin": icao_to_iata(rec.get("estDepartureAirport")),
                    "dest": icao_to_iata(rec.get("estArrivalAirport")),
                    "first_seen": rec.get("firstSeen"),
                    "last_seen": rec.get("lastSeen"),
                    "source": "opensky",
                })
                if api == "departure" and rec.get("firstSeen"):
                    item["dep_time"] = rec["firstSeen"]
                    item["dep_sources"] = {"opensky"}
                if api == "arrival" and rec.get("lastSeen"):
                    item["arr_time"] = rec["lastSeen"]
                    item["arr_sources"] = {"opensky"}
                out.setdefault(ident, item)
        except Exception as e:
            print(f"[opensky {icao} {api}] failed: {e}", file=sys.stderr)
    return out


def opensky_live(lat, lon):
    """OpenSky live states in a box around an airport."""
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
        item = new_flight(ident)
        item.update({
            "on_ground": bool(s[8]),
            "altitude_m": s[7],
            "lat": s[6], "lon": s[5],
            "speed_kmh": (s[9] * 3.6 if isinstance(s[9], (int, float))
                          else None),
            "icao24": (s[0] or "").strip().lower() or None,
            "source": "opensky-live",
        })
        out[ident] = item
    return out


def opensky_meta(icao24_list):
    """Registration + type from OpenSky aircraft metadata (best effort).

    Capped: at most 8 lookups per call, 8s timeout each. Failures are
    silent — reg/type simply stay unconfirmed from this source.
    """
    out = {}
    for icao24 in list(icao24_list)[:8]:
        if not icao24:
            continue
        try:
            data = get_json(
                f"https://opensky-network.org/api/metadata/aircraft/"
                f"icao24/{icao24}", timeout=8)
            if data:
                out[icao24] = {
                    "reg": (data.get("registration") or "").strip() or None,
                    "ac_type": (data.get("typecode") or "").strip() or None,
                    "source": "opensky-meta",
                }
        except Exception:
            continue
    return out


def fr24_board(iata, kind):
    """FR24 airport board (arrivals/departures): idents only, no times."""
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


def fr24_live_feed():
    """FR24 live map feed (feed.js): positions + reg + type + speed.

    Each aircraft: [lat, lon, track, alt_ft, speed_kts, squawk, radar,
    type, reg, timestamp, origin, dest, flight, on_ground(0/1), vspeed,
    callsign, ...]. Cloudflare may block some IPs — best effort only.
    """
    bounds = "18.9,37.5,-8.7,12.0"  # south,north,west,east — all Algeria
    url = ("https://data-live.flightradar24.com/zones/fcgi/feed.js"
           f"?bounds={bounds}&faa=1&satellite=1&mlat=1&flarm=1&adsb=1"
           "&gnd=1&air=1&vehicles=1&estimated=1&maxage=14400"
           "&gliders=1&stats=1")
    try:
        req = urllib.request.Request(
            url, headers={**UA, "Referer": "https://www.flightradar24.com/"})
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        print(f"[fr24 live] failed: {e}", file=sys.stderr)
        return {}
    out = {}
    for _key, v in data.items():
        if not isinstance(v, list) or len(v) < 16:
            continue
        try:
            flight = (str(v[12] or "").strip() or
                      str(v[15] or "").strip())
            if not flight:
                continue
            alt_ft = v[3] if isinstance(v[3], (int, float)) else None
            spd = v[4] if isinstance(v[4], (int, float)) else None
            item = new_flight(flight)
            item.update({
                "origin": (str(v[10] or "").strip() or None),
                "dest": (str(v[11] or "").strip() or None),
                "ac_type": (str(v[7] or "").strip() or None),
                "reg": (str(v[8] or "").strip() or None),
                "on_ground": (v[13] == 1),
                "altitude_m": (alt_ft * 0.3048
                               if alt_ft is not None else None),
                "lat": v[0], "lon": v[1],
                "speed_kmh": (spd * 1.852 if spd is not None else None),
                "source": "fr24-live",
            })
            if item["reg"]:
                item["reg_sources"] = {"fr24-live"}
            if item["ac_type"]:
                item["type_sources"] = {"fr24-live"}
            out[flight] = item
        except Exception:
            continue
    print(f"[fr24 live] found {len(out)} aircraft")
    return out


def adsb_lol_live():
    """adsb.lol point feeds: live ADS-B near 4 regional hubs.

    Returns callsign + position + altitude + ground speed + (when
    present) registration (r) and type (t). No origin/dest — those come
    from OpenSky/FR24 when the callsign matches.
    """
    points = [(36.69, 3.22), (35.63, -0.61), (36.82, 7.81), (22.81, 5.45)]
    out = {}
    for lat, lon in points:
        url = f"https://api.adsb.lol/v2/point/{lat}/{lon}/200"
        try:
            data = get_json(url)
        except Exception as e:
            print(f"[adsb.lol {lat},{lon}] failed: {e}", file=sys.stderr)
            continue
        for a in data.get("ac") or []:
            try:
                ident = (a.get("flight") or "").strip()
                if not ident:
                    continue
                alt_ft = a.get("alt_baro")
                gs = a.get("gs")
                item = new_flight(ident)
                item.update({
                    "lat": a.get("lat"), "lon": a.get("lon"),
                    "reg": (a.get("r") or "").strip() or None,
                    "ac_type": (a.get("t") or "").strip() or None,
                    "speed_kmh": (gs * 1.852
                                  if isinstance(gs, (int, float)) else None),
                    "source": "adsb.lol",
                })
                if item["reg"]:
                    item["reg_sources"] = {"adsb.lol"}
                if item["ac_type"]:
                    item["type_sources"] = {"adsb.lol"}
                if isinstance(alt_ft, (int, float)):
                    item["altitude_m"] = alt_ft * 0.3048
                    if alt_ft > 1000:
                        item["on_ground"] = False
                    elif alt_ft < 300 and isinstance(gs, (int, float)) \
                            and gs < 60:
                        item["on_ground"] = True
                out.setdefault(ident, item)
            except Exception:
                continue
    print(f"[adsb.lol] found {len(out)} aircraft")
    return out


def fetch_airport(iata):
    """All sources for one airport, merged with evidence tracking."""
    icao, lat, lon, _name = AIRPORTS[iata]
    merged = {}
    for src in (opensky_flights(icao), opensky_live(lat, lon)):
        for ident, v in src.items():
            merged.setdefault(ident, new_flight(ident))
            merge_into(merged[ident], v)
    for kind in ("arrivals", "departures"):
        for ident, v in fr24_board(iata, kind).items():
            merged.setdefault(ident, new_flight(ident))
            merge_into(merged[ident], v)
    return iata, merged


def fetch_live_all(wanted):
    """Global live feeds merged into the airports they touch.

    Returns {iata: {ident: merged flight}}. Also enriches reg/type
    from OpenSky metadata for aircraft still missing them.
    """
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = dict(ex.map(fetch_airport, wanted))
    live = {}
    for src in (fr24_live_feed(), adsb_lol_live()):
        for ident, v in src.items():
            live.setdefault(ident, new_flight(ident))
            merge_into(live[ident], v)
    # OpenSky metadata for aircraft whose reg/type is still unknown.
    need_meta = {}
    for ident, v in live.items():
        if not v.get("reg") or not v.get("ac_type"):
            need_meta[ident] = v
    # icao24 only exists on opensky-live records; collect from results.
    icao24_by_ident = {}
    for _iata, merged in results.items():
        for ident, f in merged.items():
            if f.get("icao24"):
                icao24_by_ident[ident] = f["icao24"]
    meta = opensky_meta([icao24_by_ident[i] for i in need_meta
                         if i in icao24_by_ident])
    rev = {v: k for k, v in icao24_by_ident.items()}
    for icao24, m in meta.items():
        ident = rev.get(icao24)
        if ident and ident in live:
            merge_into(live[ident], m)
    for iata, merged in results.items():
        _icao, lat, lon, _an = AIRPORTS[iata]
        for ident, v in live.items():
            if v.get("origin") == iata or v.get("dest") == iata:
                merged.setdefault(ident, new_flight(ident))
                merge_into(merged[ident], v)
            elif ident in merged:
                cur = merged[ident]
                for k in ("on_ground", "altitude_m", "lat", "lon",
                          "speed_kmh", "reg", "ac_type"):
                    if v.get(k) is not None and cur.get(k) is None:
                        cur[k] = v[k]
                        if k == "reg" and v.get("reg_sources"):
                            cur["reg_sources"] |= v["reg_sources"]
                        if k == "ac_type" and v.get("type_sources"):
                            cur["type_sources"] |= v["type_sources"]
                cur["sources"] |= v.get("sources", set())
            elif (v.get("lat") is not None
                    and abs(v["lat"] - lat) < 0.5
                    and abs(v["lon"] - lon) < 0.8):
                merged.setdefault(ident, new_flight(ident))
                merge_into(merged[ident], v)
    return results


def eta_minutes(lat, lon, velocity_kmh, t_lat, t_lon):
    if lat is None or lon is None or not velocity_kmh:
        return None
    dlat = math.radians(t_lat - lat)
    dlon = math.radians(t_lon - lon)
    a = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat))
         * math.cos(math.radians(t_lat)) * math.sin(dlon / 2) ** 2)
    dist_km = 6371 * 2 * math.asin(math.sqrt(a))
    return dist_km / velocity_kmh * 60


def detail_line(f, show_speed=True, show_aircraft=True):
    """Second line for the detailed alert mode (Arabic).

    Only confirmed facts: registration/type only when confirmed,
    speed only when a live feed reports it, seats as CAPACITY.
    """
    bits = []
    name, seats = aircraft_info(f.get("ac_type"))
    if show_aircraft:
        if f.get("reg") and reg_confirmed(f):
            bits.append(f"التسجيل {f['reg']}")
        if name and type_confirmed(f):
            bits.append(name)
        elif f.get("ac_type"):
            bits.append(f.get("ac_type"))
        if seats:
            bits.append(f"السعة ~{seats} مقعد")
    if show_speed:
        if f.get("speed_kmh"):
            bits.append(f"السرعة {int(round(f['speed_kmh']))} كم/س")
        if f.get("altitude_m"):
            bits.append(f"الارتفاع {int(round(f['altitude_m']))} م")
    if bits:
        bits.append(evidence_summary(f))
        return " — ".join(bits)
    return evidence_summary(f)
