#!/usr/bin/env python3
"""
live_engine.py - the hourly brain.

  data/master_channels.json  (YOU maintain; never edited by this script)
        |
        v   stage 1: Rust scanner sweeps ALL channels fast  (Python fallback if Rust is missing)
        v   stage 2: Python deep-checks only the LIVE ones   (embedding, trust score, policy, 24/7 history)
        v   stage 3: decide who is visible (grace period, quality gate, safe-write)
        |
  data/live_now.json   <- the ONLY file your app reads
  data/status.json     <- health report of the last run
  state/*.json         <- memory between runs (history, visibility)

Safety rules: if YouTube blocks the runner (too many errors) the previous live_now.json is KEPT,
so the app never goes blank because of a bad hour.
"""
import json, os, sys, time, subprocess, datetime
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
import embed_core as E  # noqa: E402

RANK = ["REJECT", "RISKY", "REVIEW", "GOOD", "TRUSTED"]
EXTRA_KEYS = ("show_in", "hide_in", "show_hours", "category", "language", "logo", "tags")
URL_KEYS = ("url", "input", "link", "channel_url", "youtube", "youtube_url", "href")
ALL_CC = set((
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ "
    "CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO "
    "FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE "
    "JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO "
    "MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW "
    "PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM "
    "TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS XK YE YT ZA ZM ZW").split())

DEFAULT_CFG = {"min_verdict": "GOOD", "require_confirmed_247": False, "grace_runs_247": 2,
               "grace_runs_other": 1, "max_error_ratio": 0.5, "empty_runs_before_publish": 2,
               "deep_workers": 8, "scan_workers_python": 24, "rust_concurrency": 48,
               "rust_timeout_s": 1500, "history_keep": 200}


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(d=None):
    return (d or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ------------------------------------------------------------------ master list
def load_master(path):
    """Accepts many shapes: {"channels":[...]}, a plain list, or {"countries":[{"country","channels":[...]}]}."""
    raw = read_json(path, None)
    if raw is None:
        raise SystemExit("Cannot read master file: " + path)
    items, seen = [], set()

    def walk(o, country):
        if isinstance(o, list):
            for x in o:
                walk(x, country)
        elif isinstance(o, dict):
            c = o["country"] if isinstance(o.get("country"), str) and o["country"] else country
            u = next((o[k] for k in URL_KEYS if isinstance(o.get(k), str) and o[k].strip()), None)
            if u:
                key = u.strip().rstrip("/")
                if key not in seen:
                    seen.add(key)
                    items.append({"id": key, "url": key, "name": str(o.get("name") or o.get("title") or ""),
                                  "country": c or "Other",
                                  "extra": {k: o[k] for k in EXTRA_KEYS if o.get(k)}})
            for v in o.values():
                if isinstance(v, (list, dict)):
                    walk(v, c)
        elif isinstance(o, str) and E.parse_url(o)["kind"] not in ("other", "unknown"):
            key = o.strip().rstrip("/")
            if key not in seen:
                seen.add(key)
                items.append({"id": key, "url": key, "name": "", "country": country or "Other", "extra": {}})

    walk(raw, "")
    return items


# ------------------------------------------------------------------ stage 1: scanning
def find_scanner():
    p = os.environ.get("LIVE_SCANNER")
    if p and os.path.exists(p):
        return p
    for name in ("live-scanner", "live-scanner.exe"):
        p = os.path.join(ROOT, "scanner", "target", "release", name)
        if os.path.exists(p):
            return p
    return None


def rust_scan(items, cfg, work):
    exe = find_scanner()
    if not exe:
        print("[scan] Rust scanner not found -> using Python scanner")
        return None
    os.makedirs(work, exist_ok=True)
    tfile, ofile = os.path.join(work, "targets.json"), os.path.join(work, "scan.json")
    with open(tfile, "w", encoding="utf-8") as f:
        json.dump([{"id": i["id"], "url": i["url"]} for i in items], f)
    try:
        if os.path.exists(ofile):
            os.remove(ofile)
        subprocess.run([exe, tfile, ofile, str(cfg["rust_concurrency"])], check=True, timeout=cfg["rust_timeout_s"])
        data = read_json(ofile, None)
        if not isinstance(data, list):
            raise ValueError("scanner wrote no output")
        print("[scan] Rust scanner OK")
        return {r["id"]: r for r in data}
    except Exception as e:
        print("[scan] Rust scanner failed (%s) -> using Python scanner" % e)
        return None


def py_scan_one(it):
    out = {"id": it["id"], "state": "error", "video_id": "", "channel_id": ""}
    info = E.parse_url(it["url"])
    k = info["kind"]
    if k in ("other", "unknown"):
        out["state"] = "not_youtube"
        return out
    if k == "playlist":
        out["state"] = "offline"        # a playlist is never "live"
        return out
    page = ("https://www.youtube.com/watch?v=" + info["video_id"]) if k == "video" \
        else ("https://www.youtube.com" + info["path"] + "/live")
    code, html, _ = E.fetch(page)
    if code == 404:
        out["state"] = "not_found"
        return out
    if code != 200 or not html:
        return out
    s = E.watch_signals(html)
    out["video_id"], out["channel_id"] = info.get("video_id", ""), s["channel_id"]
    if not s["parsed"] and k == "video":
        return out
    out["state"] = ("live_noembed" if s["playable_in_embed"] is False else "live") if s["is_live"] else "offline"
    return out


def py_scan(items, cfg):
    with ThreadPoolExecutor(cfg["scan_workers_python"]) as ex:
        return {r["id"]: r for r in ex.map(py_scan_one, items)}


def scan_all(items, cfg, work):
    res = rust_scan(items, cfg, work)
    engine = "rust"
    if res is None:
        res, engine = py_scan(items, cfg), "python"
    else:
        # second opinion for anything Rust could not read (cheap: usually very few)
        retry = [i for i in items if res.get(i["id"], {}).get("state", "error") == "error"]
        if retry:
            print("[scan] retrying %d unreadable channel(s) with Python" % len(retry))
            for r in py_scan(retry, cfg).values():
                res[r["id"]] = r
    return res, engine


# ------------------------------------------------------------------ stage 3 helpers
def within_hours(sh, now):
    try:
        from zoneinfo import ZoneInfo
        hm = now.astimezone(ZoneInfo(sh["tz"])).strftime("%H:%M")
        a, b = sh["from"], sh["to"]
        return (a <= hm < b) if a <= b else (hm >= a or hm < b)
    except Exception:
        return True


def make_item(it, r, now_s):
    st, lv = r.get("stats") or {}, r.get("live") or {}
    d = {"name": it["name"] or r.get("title") or it["url"], "url": it["url"],
         "channel_id": r.get("channel_id"), "video_id": r.get("video_id"),
         "embed_url": r.get("embed_url"),
         "embed_url_direct": ("https://www.youtube.com/embed/" + r["video_id"]) if r.get("video_id") else None,
         "type": r.get("type"), "verdict": r.get("verdict"), "score": r.get("score"),
         "live_hours": lv.get("hours"), "h247": lv.get("h247"), "uptime_pct": lv.get("uptime_pct"),
         "subscribers": st.get("subs"), "verified": bool(st.get("verified")), "last_live_check": now_s}
    avail = r.get("available_list")
    if isinstance(avail, list) and avail:
        blocked = sorted(ALL_CC - set(avail))
        if blocked:
            if len(blocked) > 120:
                d["available_in"] = sorted(set(avail) & ALL_CC)     # show ONLY in these countries
            else:
                d["blocked_in"] = blocked                           # hide in these countries
    d.update(it["extra"])
    return {k: v for k, v in d.items() if v not in (None, "")}


# ------------------------------------------------------------------ main
def run(root=ROOT, only_print=False):
    cfg = dict(DEFAULT_CFG)
    cfg.update(read_json(os.path.join(root, "config.json"), {}))
    master_path = os.path.join(root, "data", "master_channels.json")
    out_path = os.path.join(root, "data", "live_now.json")
    status_path = os.path.join(root, "data", "status.json")
    state_path = os.path.join(root, "state", "visibility.json")
    work = os.path.join(root, "work")

    # history lives in state/ so uptime (the proof of 24/7) survives between hourly runs
    E.SAVE_FILE = os.devnull
    E.HIST_FILE = os.path.join(root, "state", "history.json")
    E.load_saved()

    t0, now = time.time(), utcnow()
    now_s = iso(now)
    items = load_master(master_path)
    ids = {i["id"] for i in items}
    for k in list(E.HIST):
        if k not in ids:
            del E.HIST[k]                       # forget channels removed from master
        else:
            E.HIST[k] = E.HIST[k][-cfg["history_keep"]:]
    print("[master] %d channels" % len(items))

    scan, engine = scan_all(items, cfg, work)
    errors = [i for i in items if scan.get(i["id"], {}).get("state", "error") == "error"]
    live_ids = [i for i in items if scan.get(i["id"], {}).get("state") == "live"]
    print("[scan] live: %d | errors: %d | engine: %s" % (len(live_ids), len(errors), engine))

    prev_out = read_json(out_path, {})
    prev_total = prev_out.get("total_channels", 0) if isinstance(prev_out, dict) else 0
    err_ratio = len(errors) / float(len(items)) if items else 0
    state = read_json(state_path, {"channels": {}, "meta": {}})
    chans, meta = state.setdefault("channels", {}), state.setdefault("meta", {})

    status = {"generated_at": now_s, "scanner": engine, "master_total": len(items), "live_found": len(live_ids),
              "scan_errors": len(errors), "published": prev_total, "stale": False, "notes": [], "rejected": []}

    # --- safe mode: YouTube is probably blocking this runner; keep the last good file
    if items and err_ratio > cfg["max_error_ratio"]:
        status.update(stale=True)
        status["notes"].append("Too many scan errors (%.0f%%). Kept the previous live_now.json." % (100 * err_ratio))
        print("[safe] " + status["notes"][0])
        if not only_print:
            write_json_atomic(status_path, status)
        return status

    # --- stage 2: deep trust check, live channels only
    deep = {}
    if live_ids:
        with ThreadPoolExecutor(cfg["deep_workers"]) as ex:
            for it, r in zip(live_ids, ex.map(lambda i: E.check_one(i["url"]), live_ids)):
                deep[it["id"]] = r
    # offline channels are remembered too, otherwise uptime history would only ever see "live"
    for it in items:
        if scan.get(it["id"], {}).get("state") in ("offline", "live_noembed"):
            E.hist_record(it["url"], False, False)

    # --- stage 3: who is visible?
    min_rank = RANK.index(cfg["min_verdict"]) if cfg["min_verdict"] in RANK else 3
    visible = []
    for it in items:
        sid = it["id"]
        st = scan.get(sid, {}).get("state", "error")
        c = chans.get(sid, {"vis": False, "miss": 0})
        if st == "live":
            r = deep.get(sid) or {}
            ok = (r.get("status") == "EMBED_OK" and r.get("verdict") in RANK
                  and RANK.index(r["verdict"]) >= min_rank)
            if ok and cfg["require_confirmed_247"] and (r.get("live") or {}).get("h247") != "confirmed":
                ok = False
            if ok:
                item = make_item(it, r, now_s)
                c = {"vis": True, "miss": 0, "last_live": now_s, "item": item}
            else:
                c = {"vis": False, "miss": 0}
                status["rejected"].append({"name": it["name"] or it["url"], "verdict": r.get("verdict"),
                                           "score": r.get("score"), "why": (r.get("warnings") or [r.get("message")])[:2]})
        elif st == "error":
            pass                                  # unknown: keep whatever we knew, don't count as offline
        else:                                     # offline / not_found / not_youtube / live_noembed
            c["miss"] = c.get("miss", 0) + 1
            h = (c.get("item") or {}).get("h247")
            grace = cfg["grace_runs_247"] if h in ("likely", "confirmed") else cfg["grace_runs_other"]
            if c.get("vis") and c["miss"] >= grace:
                c = {"vis": False, "miss": c["miss"]}
        chans[sid] = c
        if c.get("vis") and c.get("item"):
            item = dict(c["item"])
            if it["extra"].get("show_hours") and not within_hours(it["extra"]["show_hours"], now):
                continue                          # outside its allowed hours for that country/timezone
            item.pop("show_hours", None)
            visible.append((it["country"], item))
    for k in list(chans):
        if k not in ids:
            del chans[k]

    # --- never publish a suspicious "everybody vanished" file right away
    if not visible and prev_total > 0:
        meta["empty_streak"] = meta.get("empty_streak", 0) + 1
        if meta["empty_streak"] < cfg["empty_runs_before_publish"]:
            status["stale"] = True
            status["notes"].append("Nothing live this run - kept previous file (run %d of %d)." % (
                meta["empty_streak"], cfg["empty_runs_before_publish"]))
            print("[safe] " + status["notes"][0])
            if not only_print:
                write_json_atomic(state_path, state)
                write_json_atomic(status_path, status)
                E.DIRTY["v"] = True
                E.save_now()
            return status
    else:
        meta["empty_streak"] = 0

    grouped = {}
    for country, item in visible:
        grouped.setdefault(country, []).append(item)
    out = {"generated_at": now_s, "valid_for_minutes": 90,
           "note": "Auto-generated every hour. Show only these. Hide a channel if the user's country is in "
                   "'blocked_in', or if 'available_in' exists and the country is not in it.",
           "total_channels": len(visible),
           "countries": [{"country": c, "channels": sorted(v, key=lambda x: -(x.get("score") or 0))}
                         for c, v in sorted(grouped.items())]}
    status.update(published=len(visible))
    status["rejected"] = status["rejected"][:50]
    status["seconds"] = round(time.time() - t0, 1)
    meta["last_publish"] = now_s
    if not only_print:
        write_json_atomic(out_path, out)
        write_json_atomic(status_path, status)
        write_json_atomic(state_path, state)
        E.DIRTY["v"] = True
        E.save_now()
    print("[done] published %d live channel(s) in %.1fs" % (len(visible), status["seconds"]))
    return status


if __name__ == "__main__":
    run()
