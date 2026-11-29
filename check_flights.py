#!/usr/bin/env python3
"""Algeria airports flight watch — v2 (menu bot edition).

Runs on GitHub Actions every 30 min. Stdlib only, no keys, no paid
services. Reads per-worker settings from settings.json (written by the
Telegram menu bot) and sends each worker only their airports + alert
types, in their chosen format (short = the agreed wording only,
full = + a second line with confirmed registration, aircraft type,
live speed, altitude and seat CAPACITY).

Accuracy rules (encoded here, not just documented):
  * Board "Scheduled" is a plan, never proof. A departure/arrival
    alert needs LIVE corroboration (ADS-B on_ground transition,
    OpenSky firstSeen/lastSeen + live activity, FR24 Landed).
  * No gate-delay alert from "still Scheduled past its time" alone.
  * Registration/type/speed appear only when a live source confirms
    them (see flight_common.reg_confirmed / type_confirmed).
  * Passenger numbers are NEVER shown: no public source publishes
    them. Seat capacity (~N seats) is shown instead, labelled as
    capacity.

Billing honesty: Actions bills per whole minute (1 min minimum).
30-min cadence = ~1,440 min/month, inside the 2,000 free minutes.
5-min cadence would be ~8,640 min/month — use the Muse watch or a
Cloudflare Worker for that; see README.
"""
import datetime
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flight_common as fc
import settings as st

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "state.json")
ALGIERS = datetime.timezone(datetime.timedelta(hours=1))

SET_FIELDS = ("reg_sources", "type_sources", "dep_sources",
              "arr_sources", "sources")


def fmt_hhmm(epoch):
    if not epoch:
        return None
    try:
        return datetime.datetime.fromtimestamp(epoch, ALGIERS).strftime("%H:%M")
    except Exception:
        return None


def normalize_record(rec):
    """Old state records -> v2 shape (sets restored, defaults filled)."""
    f = fc.new_flight(rec.get("ident", "?"))
    for k, v in rec.items():
        if k in SET_FIELDS:
            f[k] = set(v or [])
        elif k in f:
            f[k] = v
    # v1 records stored speed as m/s under "velocity"
    if f.get("speed_kmh") is None and isinstance(rec.get("velocity"),
                                                 (int, float)):
        f["speed_kmh"] = rec["velocity"] * 3.6
    return f


def serializable(rec):
    out = {}
    for k, v in rec.items():
        if k in SET_FIELDS:
            out[k] = sorted(v or [])
        elif k == "icao24":
            continue
        else:
            out[k] = v
    return out


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return {"airports": {}, "alerted": []}
    airports = {}
    for iata, flights in (raw.get("airports") or {}).items():
        airports[iata] = {ident: normalize_record(rec)
                          for ident, rec in flights.items()}
    # very old v1 layout: top-level "flights" dict
    if not airports and raw.get("flights"):
        for ident, rec in raw["flights"].items():
            dest = rec.get("dest")
            if dest in fc.AIRPORTS:
                airports.setdefault(dest, {})[ident] = normalize_record(rec)
    return {"airports": airports,
            "alerted": list(raw.get("alerted") or []),
            "last_run": raw.get("last_run")}


def save_state(state):
    data = {
        "airports": {iata: {ident: serializable(rec)
                            for ident, rec in flights.items()}
                     for iata, flights in state["airports"].items()},
        "alerted": sorted(set(state["alerted"]))[-2000:],
        "last_run": state["last_run"],
    }
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)


def send_telegram(text, chat_id):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or not chat_id:
        print("[telegram] no sender configured — alert NOT sent:", text)
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": str(chat_id), "text": text}).encode()
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json", **fc.UA})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            print(f"[telegram -> {chat_id}] sent:",
                  r.read().decode("utf-8", "replace")[:120])
        return True
    except Exception as e:
        print(f"[telegram -> {chat_id}] failed: {e}", file=sys.stderr)
        return False


def format_alert(kind, ident, f, iata, cfg):
    """Agreed short wording, plus an optional confirmed-detail line."""
    o_name = fc.city(f.get("origin"))
    d_name = fc.city(f.get("dest"))
    aname = fc.AIRPORTS[iata][3]
    t = fc.now_hhmm()
    dep_t = fmt_hhmm(f.get("dep_time")) or t
    if kind == "departure":
        if f.get("origin") == iata:
            text = (f"إنطلاق رحلة {ident} من {o_name} إلى {d_name} "
                    f"على {dep_t}")
        else:
            text = (f"الآن خروج رحلة {ident} من {o_name} إلى {d_name} "
                    f"على {dep_t}")
    elif kind == "arrival":
        text = f"وصلت رحلة {ident} إلى {aname} الآن"
    else:  # eta10
        mins = max(5, round((f.get("_eta") or 10) / 5) * 5)
        text = (f"بقي {mins} دقائق على وصول رحلة {ident} "
                f"من {o_name} إلى {aname}.")
    if cfg.get("detail") == "full":
        line = fc.detail_line(f, show_speed=cfg.get("show_speed", True),
                              show_aircraft=cfg.get("show_aircraft", True))
        if line:
            text = text + "\n" + line
    return text


def main():
    cfg_all = st.load_settings()
    chat_ids = [c.strip() for c in
                os.environ.get("TELEGRAM_CHAT_ID", "").split(",")
                if c.strip()]
    # No chats configured: fall back to defaults (alerts printed only).
    per_chat = {c: st.get_chat_settings(cfg_all, c) for c in chat_ids} \
        or {"": dict(st.DEFAULTS)}
    wanted = sorted({a for cfg in per_chat.values()
                     for a in cfg.get("airports", [])})
    wanted = [w for w in wanted if w in fc.AIRPORTS] or ["AAE"]

    state = load_state()
    known_all = state["airports"]
    alerted = set(state["alerted"])
    now = int(time.time())
    first_run = not state.get("last_run")
    today = datetime.datetime.now(ALGIERS).strftime("%Y-%m-%d")

    results = fc.fetch_live_all(wanted)

    # events: (kind, iata, ident, flight) — kind in departure/arrival/eta10
    events = []
    for iata, merged in results.items():
        _icao, lat, lon, aname = fc.AIRPORTS[iata]
        known = known_all.setdefault(iata, {})
        for ident, f in merged.items():
            prev = known.get(ident)
            origin = f.get("origin") or (prev or {}).get("origin")
            dest = f.get("dest") or (prev or {}).get("dest")
            f["origin"], f["dest"] = origin, dest
            o_name, d_name = fc.city(origin), fc.city(dest)
            if not o_name or not d_name:
                known[ident] = {**f, "last_seen": now}
                continue
            if prev is None:
                fs = f.get("first_seen")
                ls = f.get("last_seen")
                active_now = (f.get("on_ground") is False
                              or (ls and now - ls <= 15 * 60))
                # New + already flying, departed recently (live evidence).
                if (fs and now - fs <= 45 * 60 and active_now):
                    if not f.get("dep_time"):
                        f["dep_time"] = fs
                        f["dep_sources"] = {"opensky"}
                    events.append(("departure", iata, ident, f))
                # New + on the ground at this airport, recently active.
                elif (f.get("on_ground") is True and dest == iata
                        and f.get("lat") is not None
                        and abs(f["lat"] - lat) < 0.15
                        and abs(f["lon"] - lon) < 0.2
                        and ls and now - ls <= 30 * 60):
                    events.append(("arrival", iata, ident, f))
            elif (f.get("on_ground") is False
                    and prev.get("on_ground") is True):
                events.append(("departure", iata, ident, f))
            elif (f.get("on_ground") is True
                    and prev.get("on_ground") is False
                    and dest == iata):
                events.append(("arrival", iata, ident, f))
            known[ident] = {**f, "last_seen": now}
        # ETA alerts: airborne, low, heading for this airport.
        for ident, f in merged.items():
            if (f.get("on_ground") is False and f.get("lat") is not None
                    and (f.get("altitude_m") or 99999) < 6000
                    and f.get("dest") == iata):
                eta = fc.eta_minutes(f["lat"], f["lon"],
                                     f.get("speed_kmh"), lat, lon)
                if eta is not None and eta <= 12:
                    f["_eta"] = eta
                    events.append(("eta10", iata, ident, f))
        known_all[iata] = {k: v for k, v in known.items()
                           if now - v.get("last_seen", 0) < 6 * 3600}

    sent = 0
    prepared = 0
    for kind, iata, ident, f in events:
        for chat_id, cfg in per_chat.items():
            if iata not in cfg.get("airports", []):
                continue
            if not cfg.get("alerts", {}).get(kind, True):
                continue
            key = f"{kind}-{iata}-{ident}-{today}"
            if kind == "eta10":
                key = f"eta10-{chat_id}-{iata}-{ident}"
            if key in alerted:
                continue
            prepared += 1
            text = format_alert(kind, ident, f, iata, cfg)
            if first_run:
                alerted.add(key)
                continue
            if chat_id and send_telegram(text, chat_id):
                sent += 1
            elif not chat_id:
                print("[dry-run]", text)
            alerted.add(key)

    state["airports"] = known_all
    state["alerted"] = sorted(alerted)[-2000:]
    state["last_run"] = now
    save_state(state)
    total = sum(len(v) for v in results.values())
    print(f"done: {total} flights merged across {len(results)} airports, "
          f"{sent} alerts sent ({prepared} prepared, "
          f"first_run={first_run})")


if __name__ == "__main__":
    main()
