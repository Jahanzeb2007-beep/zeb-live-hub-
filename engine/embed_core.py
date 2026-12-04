#!/usr/bin/env python3
"""
YouTube Embed Checker  v3  -  TRUST EDITION
===========================================
Run:   python embed_checker.py        (Pydroid 3: open file, press Play)
Open:  http://localhost:8080          (Chrome, same phone)

Add links by: pasting, or uploading .txt / .json / .csv files (many at once, drag & drop too).
For every link it checks (in parallel, fast):
  1. EMBEDDING    - oEmbed + watch-page "playableInEmbed" + recent streams
  2. LIVE / 24x7  - live now?, how long it has been live, 24/7 wording, and an UPTIME HISTORY
                    that grows every time you re-check (this is what really proves 24/7)
  3. POLICY/SPAM  - age-restriction, guideline/termination messages, loop/reupload signals,
                    country blocks
  4. COPYRIGHT    - copyright-block messages, "no copyright intended" style disclaimers, verified
  5. CREDIBILITY  - subscribers, verified badge, channel age, number of videos
Result per link: TRUST SCORE 0-100 + verdict  TRUSTED / GOOD / REVIEW / RISKY / REJECT,
with a plain-language checklist (tap a row to open it).

Everything is saved automatically (embed_results.json, embed_history.json).
Standard library only. Needs internet.

HONEST NOTE: from outside YouTube nobody can SEE licence ownership or a hidden copyright strike.
This tool finds every public signal; "TRUSTED" means "no red flags found", not a legal guarantee.
"""
import json, re, sys, os, time, threading, datetime, gzip, atexit
import urllib.request, urllib.error, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8080
try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except Exception:
    HERE = os.getcwd()
SAVE_FILE = os.path.join(HERE, "embed_results.json")
HIST_FILE = os.path.join(HERE, "embed_history.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
           "Accept-Encoding": "gzip", "Cookie": "CONSENT=YES+1; SOCS=CAI"}
LOCK = threading.RLock()
NET = threading.Semaphore(16)       # max simultaneous outgoing requests
CACHE, CACHE_TTL = {}, 120          # small responses only (oEmbed), 2 min
SAVED = {}                          # input url -> result
HIST = {}                           # input url -> [[ts, live, embed_ok], ...]
DIRTY = {"v": False}


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- network
def http_get(url, timeout=12):
    """One request. Returns (status_code, body, final_url). code 0 = network error."""
    with NET:
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return r.status, raw.decode("utf-8", "replace"), r.geturl()
        except urllib.error.HTTPError as e:
            return e.code, "", url
        except Exception as e:
            return 0, str(e), url


def fetch(url, tries=2):
    """GET with cache + retries. Bot-check / consent pages count as temporary failures."""
    with LOCK:
        c = CACHE.get(url)
        if c and time.time() - c[0] < CACHE_TTL:
            return c[1]
    out = (0, "", url)
    for i in range(tries):
        out = http_get(url)
        code, body, final = out
        blocked = (code in (0, 429, 500, 502, 503) or "consent.youtube.com" in final
                   or "unusual traffic" in body[:5000].lower())
        if not blocked:
            if len(body) < 50000:
                with LOCK:
                    if len(CACHE) > 500:
                        CACHE.clear()
                    CACHE[url] = (time.time(), out)
            return out
        if i < tries - 1:
            time.sleep(0.8 * (i + 1))
    return out


# ---------------------------------------------------------------- helpers
def extract_json(html, name):
    """Find  name = {...}  inside page source and decode the JSON object."""
    for m in re.finditer(re.escape(name) + r"\s*=\s*", html):
        try:
            obj, _ = json.JSONDecoder().raw_decode(html, m.end())
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def walk(o):
    stack = [o]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            yield x
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)


def find_key(o, key):
    for d in walk(o):
        if key in d:
            yield d[key]


def txt(o):
    if not o:
        return ""
    if isinstance(o, str):
        return o
    if isinstance(o, dict):
        if "simpleText" in o:
            return str(o["simpleText"])
        if "content" in o:
            return str(o["content"])
        if "runs" in o:
            return "".join(str(r.get("text", "")) for r in o["runs"] if isinstance(r, dict))
    return ""


def parse_count(s):
    m = re.search(r"(\d[\d.,]*)\s*([KMBkmb])?", str(s or ""))
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", ""))
    except Exception:
        return None
    return int(v * {"k": 1e3, "m": 1e6, "b": 1e9}.get((m.group(2) or "").lower(), 1))


def parse_iso(s):
    try:
        d = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return d
    except Exception:
        return None


def hms(s):
    try:
        p = [int(x) for x in str(s).strip().split(":")]
        t = 0
        for x in p:
            t = t * 60 + x
        return t
    except Exception:
        return 0


def fmt_h(h):
    if h is None:
        return "?"
    return ("%.0f h" % h) if h < 48 else ("%.1f days" % (h / 24.0))


LOOP_RE = re.compile(r"\bloop(ed|ing)?\b|\bon repeat\b", re.I)
RISK_TITLE_RE = re.compile(r"no copyright|re-?upload|full movie|free download|mod apk|cracked|leaked", re.I)
DISCLAIM_RE = re.compile(r"no copyright infringement|i do not own|i don'?t own|fair use|"
                         r"copyright disclaimer|all credits? (go|belong)|not (my|our) (own )?(content|music|video)", re.I)
H247_RE = re.compile(r"24\s*/\s*7|24x7|24\s*hours?|\b24h\b|non[- ]?stop|round the clock|always live", re.I)
COPY_RE = re.compile(r"copyright|blocked it|has blocked|content from .{0,60}who has", re.I)
BAN_RE = re.compile(r"terminat|violat|community guidelines|account.*(closed|suspended)|removed by", re.I)


# ---------------------------------------------------------------- parsing urls
def parse_url(raw):
    u = raw.strip()
    if not re.match(r"^https?://", u):
        u = "https://" + u.lstrip("/")
    p = urllib.parse.urlparse(u)
    host, path, q = p.netloc.lower(), p.path, urllib.parse.parse_qs(p.query)
    if "youtu.be" in host:
        return {"kind": "video", "video_id": path.strip("/").split("/")[0]}
    if "youtube.com" not in host and "youtube-nocookie.com" not in host:
        return {"kind": "other"}
    if "v" in q:
        return {"kind": "video", "video_id": q["v"][0]}
    m = re.match(r"^/(live|embed|shorts|v)/([\w-]{11})", path)
    if m:
        return {"kind": "video", "video_id": m.group(2)}
    if path.startswith("/playlist") and "list" in q:
        return {"kind": "playlist", "list_id": q["list"][0]}
    m = re.match(r"^/(channel/UC[\w-]{22}|@[^/]+|c/[^/]+|user/[^/]+)", path)
    if m:
        return {"kind": "channel", "path": "/" + m.group(1)}
    return {"kind": "unknown"}


# ---------------------------------------------------------------- youtube reading
def oembed(video_id=None, list_id=None):
    target = ("https://www.youtube.com/watch?v=" + video_id) if video_id \
        else ("https://www.youtube.com/playlist?list=" + list_id)
    api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(target, safe="")
    code, body, _ = fetch(api, tries=2)
    title = ""
    if code == 200:
        try:
            title = json.loads(body).get("title", "")
        except Exception:
            pass
    return code, title


def empty_sig():
    return {"parsed": False, "playable_in_embed": None, "status": "", "reason": "", "title": "",
            "author": "", "channel_id": "", "views": None, "is_live": False, "is_upcoming": False,
            "hours_live": None, "countries": None, "country_list": None, "family_safe": None, "desc": "",
            "subs": None, "verified": False}


def watch_signals(html):
    """Everything useful from one watch page (embed flag, live info, policy hints, owner stats)."""
    s = empty_sig()
    pr = extract_json(html, "ytInitialPlayerResponse")
    if not pr:
        m = re.search(r'"playableInEmbed":(true|false)', html)
        if m:
            s["playable_in_embed"] = (m.group(1) == "true")
        s["is_live"] = bool(re.search(r'"isLiveNow":true', html))
        return s
    s["parsed"] = True
    ps = pr.get("playabilityStatus") or {}
    s["status"] = ps.get("status", "")
    es = (ps.get("errorScreen") or {}).get("playerErrorMessageRenderer") or {}
    s["reason"] = ((ps.get("reason") or txt(es.get("reason"))) + " " + txt(es.get("subreason"))).strip()
    if "playableInEmbed" in ps:
        s["playable_in_embed"] = bool(ps["playableInEmbed"])
    vd = pr.get("videoDetails") or {}
    s["title"], s["author"] = vd.get("title", ""), vd.get("author", "")
    s["channel_id"] = vd.get("channelId", "")
    s["desc"] = vd.get("shortDescription", "") or ""
    try:
        s["views"] = int(vd.get("viewCount"))
    except Exception:
        pass
    mf = (pr.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    lbd = mf.get("liveBroadcastDetails") or {}
    s["is_live"] = bool(vd.get("isLive")) or bool(lbd.get("isLiveNow"))
    s["is_upcoming"] = bool(vd.get("isUpcoming"))
    if s["is_live"]:
        st = parse_iso(lbd.get("startTimestamp"))
        if st:
            s["hours_live"] = max(0.0, (datetime.datetime.now(datetime.timezone.utc) - st).total_seconds() / 3600.0)
    if isinstance(mf.get("availableCountries"), list):
        s["countries"] = len(mf["availableCountries"])
        s["country_list"] = list(mf["availableCountries"])
    if "isFamilySafe" in mf:
        s["family_safe"] = bool(mf["isFamilySafe"])
    idata = extract_json(html, "ytInitialData")
    if idata:
        for vor in find_key(idata, "videoOwnerRenderer"):
            s["subs"] = parse_count(txt(vor.get("subscriberCountText"))) if vor.get("subscriberCountText") else None
            b = json.dumps(vor.get("badges") or [])
            s["verified"] = ("VERIFIED" in b) or ("OFFICIAL_ARTIST" in b)
            break
    return s


def check_video(vid, html=None):
    """Embeddability of one video, plus all signals. Two sources are read in parallel."""
    def read_page():
        if html is not None:
            return html
        c, h, _ = fetch("https://www.youtube.com/watch?v=" + vid)
        return h if c == 200 else ""
    with ThreadPoolExecutor(2) as ex:
        fo, fw = ex.submit(oembed, vid), ex.submit(read_page)
        oc, title = fo.result()
        page = fw.result()
    s = watch_signals(page) if page else empty_sig()
    title = title or s["title"]
    pie, stt, why = s["playable_in_embed"], s["status"], s["reason"]
    if oc == 401 or pie is False:
        if COPY_RE.search(why):
            msg = "Blocked by a copyright claim: " + why
        elif stt == "LOGIN_REQUIRED":
            msg = "Age-restricted / login required (cannot embed)"
        else:
            msg = "Owner has disabled embedding" if oc == 401 else "YouTube says: not playable in embed"
        st, conf = "NOT_EMBEDDABLE", ("high" if (oc == 401 and pie is False) else "medium")
    elif oc in (403, 404) or (stt in ("ERROR", "UNPLAYABLE") and oc != 200):
        st, conf = "NOT_FOUND", "high"
        msg = "Video not found / private / removed" + ((": " + why) if why else "")
    elif oc == 200 and pie is True:
        st, msg, conf = "EMBED_OK", "Can be embedded (2 of 2 checks agree)", "high"
    elif oc == 200:
        st, msg, conf = "EMBED_OK", "Can be embedded (oEmbed ok; watch page not readable)", "medium"
    elif pie is True:
        st, msg, conf = "EMBED_OK", "Can be embedded (watch page ok; oEmbed unavailable)", "medium"
    else:
        st, msg, conf = "ERROR", "Could not check (oEmbed HTTP %s). Try again later." % oc, "none"
    return {"status": st, "msg": msg, "conf": conf, "title": title, "sig": s}


def channel_stats(html):
    st = {"subs": None, "videos": None, "verified": False, "joined_years": None}
    m = re.search(r"(\d[\d.,]*\s?[KMB]?)\s+subscribers", html)
    if m:
        st["subs"] = parse_count(m.group(1))
    m = re.search(r"(\d[\d.,]*\s?[KMB]?)\s+videos", html)
    if m:
        st["videos"] = parse_count(m.group(1))
    idata = extract_json(html, "ytInitialData")
    if idata and idata.get("header"):
        b = json.dumps(idata["header"])
        st["verified"] = ("VERIFIED" in b) or ("OFFICIAL_ARTIST" in b)
    m = re.search(r"Joined ([A-Za-z]{3,9} \d{1,2}, \d{4})", html)
    if m:
        for f in ("%b %d, %Y", "%B %d, %Y"):
            try:
                d = datetime.datetime.strptime(m.group(1), f)
                st["joined_years"] = (datetime.datetime.now() - d).days / 365.25
                break
            except Exception:
                pass
    return st


def parse_streams(html):
    items = []
    data = extract_json(html, "ytInitialData")
    if data:
        for vr in find_key(data, "videoRenderer"):
            if not isinstance(vr, dict) or not vr.get("videoId"):
                continue
            blob = json.dumps(vr)
            items.append({"id": vr["videoId"], "title": txt(vr.get("title")),
                          "length": hms(txt(vr.get("lengthText"))),
                          "live": "BADGE_STYLE_TYPE_LIVE_NOW" in blob})
    if not items:
        seen = []
        for v in re.findall(r'"videoId":"([\w-]{11})"', html):
            if v not in seen:
                seen.append(v)
        items = [{"id": v, "title": "", "length": 0, "live": False} for v in seen]
    return items


# ---------------------------------------------------------------- history (proves 24/7 over time)
def hist_record(key, live, ok):
    with LOCK:
        h = HIST.setdefault(key, [])
        t = int(time.time())
        row = [t, 1 if live else 0, 1 if ok else 0]
        if h and t - h[-1][0] < 300:
            h[-1] = row
        else:
            h.append(row)
        del h[:-300]
        DIRTY["v"] = True
        n = len(h)
        ln = sum(r[1] for r in h)
        return {"n": n, "live_n": ln, "live_pct": 100.0 * ln / n, "span_h": (h[-1][0] - h[0][0]) / 3600.0}


# ---------------------------------------------------------------- scoring / report
RANK = {"ok": 0, "info": 0, "warn": 1, "bad": 2}


def sec(i, title, mx):
    return {"id": i, "title": title, "max": mx, "pts": 0, "state": "ok", "notes": [], "na": False}


def note(s, lvl, text):
    s["notes"].append([lvl, text])
    if RANK[lvl] > RANK[s["state"]]:
        s["state"] = lvl


def build_report(res, c):
    """c = context dict gathered by check_one. Fills score, verdict, checks, warnings."""
    s = c.get("sig") or empty_sig()
    st, kind = c["embed_status"], c["kind"]
    key = res["input"]
    hist = hist_record(key, c.get("is_live", False), st == "EMBED_OK") if st != "ERROR" else {"n": 0}
    recent = c.get("recent") or {"ok": 0, "bad": 0, "count": 0, "maxlen": 0, "k247": False}

    # --- 1. embedding (30)
    e = sec("embed", "Embedding allowed", 30)
    if st == "EMBED_OK":
        e["pts"] = 30 if c["embed_conf"] == "high" else 22
        note(e, "ok", c["embed_msg"])
    elif st == "NOT_LIVE":
        if recent["ok"] and not recent["bad"]:
            e["pts"] = 22
            note(e, "ok", "Recent streams of this channel can be embedded (good sign).")
        elif recent["bad"] and not recent["ok"]:
            note(e, "bad", "Recent streams have embedding DISABLED - likely not embeddable.")
        else:
            e["pts"] = 12
            note(e, "warn", "Not live now, so embedding can't be proven yet. Re-check when live.")
    else:
        note(e, "bad", c["embed_msg"])

    # --- 2. live / 24x7 (25)
    lv = sec("live", "Live & 24/7 stability", 25)
    h247 = "n/a"
    is_live, hours = c.get("is_live", False), s["hours_live"]
    if kind == "channel" or is_live:
        h247 = "no"
        if is_live:
            lv["pts"] = 12
            note(lv, "ok", "LIVE right now.")
            if hours is not None:
                if hours >= 24:
                    lv["pts"] += 8
                    h247 = "likely"
                    note(lv, "ok", "Streaming non-stop for %s (strong 24/7 sign)." % fmt_h(hours))
                    if hours >= 168:
                        lv["pts"] += 5
                else:
                    h247 = "unproven"
                    note(lv, "warn", "Started only %s ago - 24/7 not proven yet." % fmt_h(hours))
            else:
                h247 = "unproven"
                note(lv, "info", "Stream start time not readable.")
            if H247_RE.search(res.get("title", "")):
                lv["pts"] += 3
                note(lv, "info", "Title advertises 24/7.")
        else:
            note(lv, "warn", "Not live right now.")
            if recent["count"]:
                lv["pts"] += 4
                note(lv, "info", "Channel has %d recent stream(s) listed." % recent["count"])
                if recent["maxlen"] >= 8 * 3600:
                    note(lv, "info", "Has very long past streams (up to %s)." % fmt_h(recent["maxlen"] / 3600.0))
            if recent["k247"]:
                note(lv, "info", "Stream titles mention 24/7.")
        if hist["n"] >= 3:
            note(lv, "info", "History: live in %d of %d checks over %s (%.0f%%)." % (
                hist["live_n"], hist["n"], fmt_h(hist["span_h"]), hist["live_pct"]))
            lv["pts"] = min(25, lv["pts"] + int(round(hist["live_pct"] / 100.0 * 5)))
            if hist["n"] >= 6 and hist["span_h"] >= 12:
                if hist["live_pct"] >= 95:
                    h247 = "confirmed"
                    lv["pts"] = 25
                    note(lv, "ok", "24/7 CONFIRMED by your own check history.")
                elif hist["live_pct"] < 80:
                    h247 = "no"
                    note(lv, "bad", "Often offline - NOT a reliable 24/7 channel.")
        else:
            note(lv, "info", "Re-check over a few hours/days (Auto re-check) to PROVE 24/7.")
        lv["pts"] = min(25, lv["pts"])
    else:
        lv["na"] = True
        note(lv, "info", "Normal video - 24/7 check not needed.")

    # --- 3. policy / spam (20)
    p = sec("policy", "Guidelines & spam", 20)
    if st == "ERROR":
        p["na"] = True
    elif not s["parsed"]:
        p["pts"] = 12
        note(p, "info", "Watch page not readable - policy signals unavailable.")
    else:
        p["pts"] = 20
        if s["status"] == "LOGIN_REQUIRED":
            p["pts"] = 0
            note(p, "bad", "Age-restricted / needs login.")
        if BAN_RE.search(s["reason"]):
            p["pts"] = 0
            note(p, "bad", "YouTube message: " + s["reason"][:140])
        blob = (res.get("title", "") + " " + s["desc"][:500])
        if LOOP_RE.search(blob):
            p["pts"] -= 6
            note(p, "warn", "Title/description mentions looping - may be flagged as repetitive content.")
        if RISK_TITLE_RE.search(res.get("title", "")):
            p["pts"] -= 5
            note(p, "warn", "Title has re-upload / pirated-style wording.")
        if s["family_safe"] is False:
            p["pts"] -= 2
            note(p, "warn", "Not marked family-safe.")
        if s["countries"] is not None:
            if s["countries"] < 120:
                p["pts"] -= 8
                note(p, "warn", "Blocked in many countries (available in only %d)." % s["countries"])
            elif s["countries"] < 220:
                p["pts"] -= 3
                note(p, "info", "Blocked in some countries (available in %d)." % s["countries"])
        if p["state"] == "ok":
            note(p, "ok", "No policy or spam red flags found.")
        p["pts"] = max(0, p["pts"])

    # --- 4. copyright (10)
    cp = sec("copy", "Copyright signals", 10)
    if st == "ERROR":
        cp["na"] = True
    else:
        cp["pts"] = 7 if s["parsed"] else 5
        if COPY_RE.search(s["reason"]):
            cp["pts"] = 0
            note(cp, "bad", "Copyright block: " + s["reason"][:140])
        if DISCLAIM_RE.search(s["desc"]):
            cp["pts"] -= 5
            note(cp, "warn", "Description has 'no copyright intended / fair use' wording - typical of re-used content.")
        if s["verified"] or c.get("verified"):
            cp["pts"] += 3
            note(cp, "ok", "Verified / official channel.")
        cp["pts"] = max(0, min(10, cp["pts"]))
        if cp["state"] == "ok":
            note(cp, "ok", "No copyright blocks or claims visible.")
        note(cp, "info", "Licence ownership can't be seen from outside YouTube - confirm manually for important channels.")

    # --- 5. credibility (15)
    cr = sec("cred", "Channel credibility", 15)
    if st == "ERROR":
        cr["na"] = True
    else:
        subs = s["subs"] if s["subs"] is not None else c.get("subs")
        verified = s["verified"] or c.get("verified")
        yrs, vids = c.get("joined_years"), c.get("videos")
        if subs is None and not verified:
            cr["pts"] = 5
            note(cr, "info", "Subscriber data not readable.")
        else:
            if subs is not None:
                for lim, pt in ((1e6, 7), (1e5, 6), (1e4, 4), (1e3, 2)):
                    if subs >= lim:
                        cr["pts"] += pt
                        break
                if subs < 1000:
                    note(cr, "warn", "Very small channel (%d subscribers)." % subs)
                else:
                    note(cr, "ok", "%s subscribers." % format(int(subs), ","))
            if verified:
                cr["pts"] += 3
                note(cr, "ok", "Verified badge.")
            if yrs is not None:
                cr["pts"] += 3 if yrs >= 3 else (2 if yrs >= 1 else 0)
                note(cr, "ok" if yrs >= 1 else "warn", "Channel age about %.1f years." % yrs)
            if vids is not None and vids >= 50:
                cr["pts"] += 2
                note(cr, "info", "%d videos." % vids)
        cr["pts"] = min(15, cr["pts"])

    secs = [e, lv, p, cp, cr]
    possible = sum(x["max"] for x in secs if not x["na"])
    earned = sum(x["pts"] for x in secs if not x["na"])
    score = int(round(100.0 * earned / possible)) if possible else 0

    if st == "ERROR":
        verdict = "ERROR"
    elif st in ("NOT_EMBEDDABLE", "NOT_FOUND", "NOT_YOUTUBE") or cp["state"] == "bad" or \
            (p["state"] == "bad" and p["pts"] == 0):
        verdict = "REJECT"
    elif score >= 80:
        verdict = "TRUSTED"
    elif score >= 65:
        verdict = "GOOD"
    elif score >= 45:
        verdict = "REVIEW"
    else:
        verdict = "RISKY"
    if verdict == "TRUSTED" and h247 in ("no", "unproven"):
        verdict = "GOOD"      # a channel is only TRUSTED once 24/7 is likely/confirmed

    warns = [n[1] for x in secs for n in x["notes"] if n[0] in ("warn", "bad")]
    bits = []
    if is_live:
        bits.append("LIVE" + ((" " + fmt_h(hours)) if hours is not None else ""))
    subs_v = s["subs"] if s["subs"] is not None else c.get("subs")
    if subs_v:
        bits.append(("%.1fM" % (subs_v / 1e6) if subs_v >= 1e6 else ("%.0fK" % (subs_v / 1e3) if subs_v >= 1e3 else str(subs_v))) + " subs")
    bits.append("%d warning(s)" % len(warns) if warns else "no warnings")
    res.update(verdict=verdict, score=score, checks=secs, warnings=warns,
               live={"is_live": is_live, "hours": None if hours is None else round(hours, 1), "h247": h247,
                     "uptime_pct": round(hist["live_pct"], 1) if hist.get("n") else None,
                     "checks_done": hist.get("n", 0)},
               available_list=s["country_list"],
               stats={"subs": subs_v, "videos": c.get("videos"), "verified": bool(s["verified"] or c.get("verified")),
                      "countries": s["countries"]},
               message=c["embed_msg"] if verdict in ("REJECT", "ERROR") else " | ".join(bits))
    return res


# ---------------------------------------------------------------- main check
def check_one(raw):
    res = {"input": raw, "type": "", "status": "ERROR", "verdict": "ERROR", "score": 0, "message": "",
           "title": "", "channel_id": "", "video_id": "", "embed_url": "", "confidence": "none",
           "checks": [], "warnings": [], "live": {}, "stats": {}, "checked_at": now()}
    info = parse_url(raw)
    kind = info["kind"]

    if kind in ("other", "unknown"):
        res.update(status="NOT_YOUTUBE", verdict="REJECT", type="website",
                   message="Not a YouTube link (normal website pages usually cannot be embedded)")
        return res

    if kind == "playlist":
        res["type"] = "playlist"
        code, title = oembed(list_id=info["list_id"])
        res["title"] = title
        if code == 200:
            st, msg, conf = "EMBED_OK", "Playlist can be embedded", "high"
            res["embed_url"] = "https://www.youtube.com/embed/videoseries?list=" + info["list_id"]
        elif code == 401:
            st, msg, conf = "NOT_EMBEDDABLE", "Owner has disabled embedding", "high"
        elif code in (403, 404):
            st, msg, conf = "NOT_FOUND", "Playlist not found / private", "high"
        else:
            st, msg, conf = "ERROR", "Could not check (HTTP %s). Try again later." % code, "none"
        res.update(status=st, confidence=conf)
        return build_report(res, {"kind": "playlist", "embed_status": st, "embed_msg": msg, "embed_conf": conf})

    if kind == "video":
        vid = info["video_id"]
        res.update(type="video", video_id=vid)
        cv = check_video(vid)
        res.update(status=cv["status"], confidence=cv["conf"], title=cv["title"],
                   channel_id=cv["sig"]["channel_id"])
        if cv["status"] == "EMBED_OK":
            res["embed_url"] = "https://www.youtube.com/embed/" + vid
        return build_report(res, {"kind": "video", "embed_status": cv["status"], "embed_msg": cv["msg"],
                                  "embed_conf": cv["conf"], "sig": cv["sig"], "is_live": cv["sig"]["is_live"]})

    # ---- channel
    res["type"] = "channel"
    code, html, _ = fetch("https://www.youtube.com" + info["path"] + "/live")
    if code == 404:
        res.update(status="NOT_FOUND", verdict="REJECT", message="Channel not found", confidence="high")
        return res
    if code != 200 or not html:
        res["message"] = "Could not open channel page (HTTP %s). Try again later." % code
        return res
    cid = info["path"].split("/")[2] if info["path"].startswith("/channel/") else ""
    if not cid:
        m = (re.search(r'"channelId":"(UC[\w-]{22})"', html) or re.search(r'"externalId":"(UC[\w-]{22})"', html)
             or re.search(r"/channel/(UC[\w-]{22})", html))
        cid = m.group(1) if m else ""
    res["channel_id"] = cid
    t = re.search(r"<title>(.*?)</title>", html, re.S)
    if t:
        res["title"] = re.sub(r"\s*-\s*YouTube\s*$", "", t.group(1)).strip()
    live_embed = ("https://www.youtube.com/embed/live_stream?channel=" + cid) if cid else ""

    sig0 = watch_signals(html)
    if not cid and sig0["channel_id"]:
        cid = sig0["channel_id"]
        res["channel_id"] = cid
        live_embed = "https://www.youtube.com/embed/live_stream?channel=" + cid
    canon = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"', html)
    vid = canon.group(1) if canon else ""
    live_now = sig0["is_live"] and bool(canon)

    if live_now:
        res["video_id"] = vid
        cv = check_video(vid, html=html)
        s = cv["sig"]
        if cv["title"]:
            res["title"] = cv["title"]
        if s["author"]:
            res["title"] = s["author"] + " - " + cv["title"]
        res.update(status=cv["status"], confidence=cv["conf"])
        if cv["status"] == "EMBED_OK":
            res["embed_url"] = live_embed or ("https://www.youtube.com/embed/" + vid)
        ch = channel_stats(html) if not s["parsed"] else {}
        return build_report(res, {"kind": "channel", "embed_status": cv["status"], "is_live": True,
                                  "embed_msg": ("LIVE now. " + cv["msg"]) if cv["status"] == "EMBED_OK"
                                  else ("Live now, but: " + cv["msg"]),
                                  "embed_conf": cv["conf"], "sig": s, **{k: ch.get(k) for k in ch}})

    if not cid:
        res["message"] = "Channel page opened but ID not found (YouTube may have blocked the request). Try again later."
        return res

    ch = channel_stats(html)
    recent = {"ok": 0, "bad": 0, "count": 0, "maxlen": 0, "k247": False}
    code, shtml, _ = fetch("https://www.youtube.com/channel/" + cid + "/streams", tries=2)
    if code == 200 and shtml:
        items = parse_streams(shtml)
        recent["count"] = len(items)
        recent["maxlen"] = max([i["length"] for i in items] or [0])
        recent["k247"] = any(H247_RE.search(i["title"]) for i in items)
        with ThreadPoolExecutor(3) as ex:
            for oc, _t in ex.map(lambda i: oembed(video_id=i["id"]), items[:3]):
                recent["ok"] += (oc == 200)
                recent["bad"] += (oc == 401)
    res.update(status="NOT_LIVE", embed_url=live_embed,
               confidence="medium" if (recent["ok"] and not recent["bad"]) else "low")
    return build_report(res, {"kind": "channel", "embed_status": "NOT_LIVE", "is_live": False,
                              "embed_msg": "Channel found, but not live right now.", "embed_conf": "low",
                              "recent": recent, "subs": ch["subs"], "videos": ch["videos"],
                              "verified": ch["verified"], "joined_years": ch["joined_years"]})


# ---------------------------------------------------------------- storage (background, non-blocking)
def save_now():
    with LOCK:
        if not DIRTY["v"]:
            return
        DIRTY["v"] = False
        try:
            with open(SAVE_FILE, "w", encoding="utf-8") as f:
                json.dump(list(SAVED.values()), f, ensure_ascii=False)
            with open(HIST_FILE, "w", encoding="utf-8") as f:
                json.dump(HIST, f)
        except Exception:
            pass


def saver():
    while True:
        time.sleep(3)
        save_now()


def load_saved():
    for path, fn in ((SAVE_FILE, lambda d: [SAVED.__setitem__(r["input"], r) for r in d]),
                     (HIST_FILE, lambda d: HIST.update(d))):
        try:
            with open(path, encoding="utf-8") as f:
                fn(json.load(f))
        except Exception:
            pass


# ---------------------------------------------------------------- web page
PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>YouTube Embed Checker v3</title>
<style>
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;padding:12px;background:#0f1115;color:#e8e8e8}
h1{font-size:19px;margin:0 0 6px}
textarea{width:100%;height:80px;background:#181b22;color:#e8e8e8;border:1px solid #333;border-radius:8px;padding:9px;font-size:14px}
button,select{background:#2f6df6;color:#fff;border:0;border-radius:8px;padding:9px 11px;font-size:13px;margin:4px 4px 4px 0}
button.s,select{background:#2b2f3a}button.r{background:#7f1d1d}button.g{background:#166534}
#drop{border:2px dashed #3a4050;border-radius:10px;padding:10px;margin:6px 0;text-align:center;color:#9aa0ab;font-size:13px}
#drop.on{border-color:#2f6df6;background:#162040}
.row{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px;min-width:560px}
th,td{border-bottom:1px solid #2a2d36;padding:7px;text-align:left;vertical-align:top}
tr.m{cursor:pointer}
.b{padding:2px 8px;border-radius:10px;font-weight:700;white-space:nowrap;font-size:12px}
.TRUSTED{background:#14532d;color:#86efac}.GOOD{background:#1e3a5f;color:#93c5fd}.REVIEW{background:#713f12;color:#fde68a}
.RISKY{background:#7c2d12;color:#fdba74}.REJECT{background:#7f1d1d;color:#fca5a5}.ERROR,.WAIT{background:#374151;color:#d1d5db}
small{color:#9aa0ab;word-break:break-all}
#bar{height:6px;background:#222733;border-radius:4px;margin:6px 0;overflow:hidden}#bar i{display:block;height:100%;width:0;background:#2f6df6}
#p,#c{margin:4px 0;font-weight:600;font-size:13px}
.sec{margin:6px 0;padding:6px 8px;background:#161922;border-radius:8px}.pt{float:right;color:#9aa0ab}
.n{font-size:12px;margin:2px 0 0 4px;color:#b6bcc8}.n.warn{color:#fde68a}.n.bad{color:#fca5a5}.n.ok{color:#86efac}
.opt{font-size:12px;color:#9aa0ab;margin:2px 6px 2px 0}
</style></head><body>
<h1>YouTube Embed Checker v3</h1>
<div id="c"></div>
<div id="drop">Drop .txt / .json / .csv files here, or use the buttons below</div>
<div>
<button onclick="$('f').click()">+ Add files (TXT / JSON / CSV)</button>
<button class="s" onclick="addPasted()">+ Add pasted</button>
</div>
<textarea id="t" placeholder="Paste links here (any text containing YouTube links works). Optional: Country | Name | URL"></textarea>
<input type="file" id="f" accept=".txt,.json,.csv,.tsv,text/plain,application/json,text/csv" multiple style="display:none" onchange="loadFiles(this.files);this.value=''">
<div>
<button class="g" onclick="runNew()">Check unchecked</button>
<button class="s" onclick="runErr()">Re-check errors</button>
<button class="s" onclick="runAll()">Re-check all</button>
<button class="r" id="stopb" style="display:none" onclick="run.stop=true">Stop</button>
<button class="r" onclick="clearAll()">Clear</button>
</div>
<div>
<span class="opt">Speed</span><select id="spd"><option value="4">Gentle</option><option value="8" selected>Fast</option><option value="12">Turbo</option></select>
<span class="opt">Auto re-check</span><select id="auto" onchange="autoSet()"><option value="0">Off</option><option value="15">15 min</option><option value="30">30 min</option><option value="60">1 hour</option></select>
<select id="flt" onchange="applyFilter()"><option value="all">Show all</option><option value="TRUSTED">Trusted</option><option value="GOOD">Good</option><option value="REVIEW">Review</option><option value="RISKY">Risky</option><option value="REJECT">Rejected</option><option value="ERROR">Errors</option><option value="live">Live now</option><option value="unchecked">Unchecked</option></select>
</div>
<div>
<span class="opt">Export:</span><select id="inc"><option value="strict">Trusted only</option><option value="normal" selected>Trusted + Good</option><option value="loose">+ Review</option></select>
<label class="opt"><input type="checkbox" id="liveonly"> live-now only</label>
<button class="s" onclick="dlApp()">APP JSON</button>
<button class="s" onclick="dlTxt()">URL list</button>
<button class="s" onclick="dlFull()">Full JSON</button>
<button class="s" onclick="dlCsv()">CSV</button>
</div>
<small>Keep this tab open while checking. Tap a row to see the full checklist. Auto re-check builds the uptime history that proves 24/7.</small>
<div id="bar"><i></i></div><div id="p"></div>
<div class="row"><table id="r"><thead><tr><th>#</th><th>Verdict</th><th>Channel / Title</th><th>Summary</th></tr></thead><tbody></tbody></table></div>
<script>
const $=id=>document.getElementById(id);
let reg=[],idx={},run={on:false,stop:false},timer=null,open={},cq=false;
const tb=document.querySelector("#r tbody");
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function key(u){return String(u||"").trim().replace(/\/+$/,"")}
function looksUrl(s){return typeof s=="string"&&/youtu|^https?:\/\//i.test(s.trim())&&!/\s/.test(s.trim())}
const URL_RE=/(?:https?:\/\/)?(?:www\.|m\.)?(?:youtube\.com|youtube-nocookie\.com|youtu\.be)\/[^\s,"'<>)\]]+/gi;
function addItem(url,country,name,res){
 const k=key(url);if(!k)return false;
 if(idx[k]!==undefined){const it=reg[idx[k]];if(!it.country&&country)it.country=country;if(!it.name&&name)it.name=name;if(!it.res&&res)it.res=res;render(idx[k]);return false}
 idx[k]=reg.length;reg.push({url:k,country:country||"",name:name||"",res:res||null});render(reg.length-1);return true}
/* ---------- file parsers ---------- */
function fromJson(t){const out=[];
 function w(o,ctx){
  if(Array.isArray(o)){o.forEach(x=>w(x,ctx));return}
  if(o&&typeof o=="object"){
   const u=o.url||o.input||o.link||o.channel_url||o.youtube||o.youtube_url||o.href;
   const country=(typeof o.country=="string"&&o.country)||ctx.country||"";
   if(looksUrl(u))out.push({url:u,country:country,name:o.name||o.title||o.channel||"",res:(o.verdict&&o.checks)?o:null});
   const c2={country:country};
   for(const k in o){if(o[k]&&typeof o[k]=="object")w(o[k],c2)}
  }else if(looksUrl(o))out.push({url:o,country:ctx.country||"",name:"",res:null})}
 w(JSON.parse(t),{country:""});return out}
function fromTxt(t){const out=[];
 t.split(/\r?\n/).forEach(l=>{l=l.trim();if(!l||l[0]=="#")return;
  if(l.includes("|")){const p=l.split("|").map(s=>s.trim());const u=p[p.length-1];
   if(looksUrl(u)){out.push({url:u,country:p.length>=3?p[0]:"",name:p.length>=3?p[1]:(p.length==2?p[0]:""),res:null});return}}
  const m=l.match(URL_RE);
  if(m){m.forEach(u=>out.push({url:u,country:"",name:m.length==1?l.replace(u,"").replace(/[\s\-\u2013|:,;]+$/,"").replace(/^[\s\-\u2013|:,;]+/,""):"",res:null}));return}
  if(/^https?:\/\/\S+$/i.test(l))out.push({url:l,country:"",name:"",res:null})});
 return out}
function parseCSV(t){
 const first=t.split(/\r?\n/)[0]||"";let d=",",best=0;
 [",",";","\t","|"].forEach(c=>{const n=first.split(c).length;if(n>best){best=n;d=c}});
 const rows=[];let row=[],cell="",q=false;
 for(let i=0;i<t.length;i++){const c=t[i];
  if(q){if(c=='"'){if(t[i+1]=='"'){cell+='"';i++}else q=false}else cell+=c}
  else if(c=='"')q=true;
  else if(c==d){row.push(cell);cell=""}
  else if(c=="\n"||c=="\r"){if(c=="\r"&&t[i+1]=="\n")i++;row.push(cell);rows.push(row);row=[];cell=""}
  else cell+=c}
 if(cell!==""||row.length){row.push(cell);rows.push(row)}
 return rows.filter(r=>r.some(x=>x.trim()))}
function fromCsv(t){const rows=parseCSV(t),out=[];if(!rows.length)return out;
 const h=rows[0].map(x=>x.trim().toLowerCase());
 const hasHead=!rows[0].some(looksUrl)&&h.some(x=>/url|link|input|youtube/.test(x));
 let ui=-1,ci=-1,ni=-1;
 if(hasHead){ui=h.findIndex(x=>/url|link|input|youtube/.test(x));ci=h.findIndex(x=>/country|region/.test(x));ni=h.findIndex(x=>/name|title|channel/.test(x)&&!/url|link/.test(x))}
 (hasHead?rows.slice(1):rows).forEach(r=>{
  let u=ui>=0?r[ui]:r.find(looksUrl);if(!looksUrl(u)){const f=r.find(looksUrl);if(!f)return;u=f}
  let country=ci>=0?r[ci]:"",name=ni>=0?r[ni]:"";
  if(!hasHead){const rest=r.filter(x=>x!==u&&x.trim());if(rest.length>=2){country=rest[0];name=rest[1]}else if(rest.length==1)name=rest[0]}
  out.push({url:u.trim(),country:(country||"").trim(),name:(name||"").trim(),res:null})});
 return out}
async function loadFiles(files){
 let added=0,seen=0;
 for(const f of [...files]){try{
   const t=await f.text();const ext=(f.name.split(".").pop()||"").toLowerCase();let items;
   if(ext=="json"||/^\s*[\[{]/.test(t))items=fromJson(t);
   else if(ext=="csv"||ext=="tsv")items=fromCsv(t);
   else items=fromTxt(t);
   seen+=items.length;items.forEach(x=>{if(addItem(x.url,x.country,x.name,x.res))added++})
  }catch(e){alert("Could not read "+f.name+": "+e.message)}}
 status("Read "+seen+" links from "+files.length+" file(s): "+added+" new, "+(seen-added)+" duplicates skipped.")}
function addPasted(){const items=fromTxt($("t").value);let n=0;items.forEach(x=>{if(addItem(x.url,x.country,x.name,null))n++});
 $("t").value="";status("Added "+n+" new links.")}
const dz=$("drop");
["dragover","dragenter"].forEach(e=>document.addEventListener(e,ev=>{ev.preventDefault();dz.classList.add("on")}));
["dragleave","drop"].forEach(e=>document.addEventListener(e,ev=>{ev.preventDefault();dz.classList.remove("on")}));
document.addEventListener("drop",ev=>{if(ev.dataTransfer&&ev.dataTransfer.files.length)loadFiles(ev.dataTransfer.files)});
/* ---------- table ---------- */
function status(m){$("p").textContent=m;counter()}
function counter(){if(cq)return;cq=true;requestAnimationFrame(()=>{cq=false;
 const n={TRUSTED:0,GOOD:0,REVIEW:0,RISKY:0,REJECT:0,ERROR:0,un:0,live:0};
 reg.forEach(x=>{if(!x.res)n.un++;else{n[x.res.verdict]=(n[x.res.verdict]||0)+1;if(x.res.live&&x.res.live.is_live)n.live++}});
 $("c").textContent="Total "+reg.length+" | Trusted "+n.TRUSTED+" | Good "+n.GOOD+" | Review "+n.REVIEW+" | Risky "+n.RISKY+" | Rejected "+n.REJECT+" | Errors "+n.ERROR+" | Unchecked "+n.un+" | Live now "+n.live})}
function visible(it){const v=$("flt").value,r=it.res;
 if(v=="all")return true;if(v=="unchecked")return !r;if(v=="live")return !!(r&&r.live&&r.live.is_live);return !!(r&&r.verdict==v)}
const ICON={ok:"\u2714",warn:"\u26A0",bad:"\u2716",info:"\u2022"};
function detail(r){if(!r)return "Not checked yet.";let h="";
 (r.checks||[]).forEach(c=>{h+="<div class='sec'><b>"+ICON[c.state]+" "+esc(c.title)+"</b><span class='pt'>"+(c.na?"n/a":c.pts+"/"+c.max)+"</span>";
  c.notes.forEach(n=>{h+="<div class='n "+n[0]+"'>"+esc(n[1])+"</div>"});h+="</div>"});
 if(r.live&&r.live.h247&&r.live.h247!="n/a")h+="<div class='n'>24/7 status: <b>"+esc(r.live.h247)+"</b>"+(r.live.uptime_pct!=null?" | uptime "+r.live.uptime_pct+"% over "+r.live.checks_done+" check(s)":"")+"</div>";
 if(r.embed_url)h+="<div class='n'>Embed URL: "+esc(r.embed_url)+"</div>";
 if(r.channel_id)h+="<div class='n'>Channel ID: "+esc(r.channel_id)+"</div>";
 return h}
function render(i){
 const it=reg[i],r=it.res||{verdict:"WAIT",score:"",message:"not checked yet"};
 let tr=$("row"+i),dr=$("det"+i);
 if(!tr){tr=document.createElement("tr");tr.id="row"+i;tr.className="m";tr.onclick=()=>{open[i]=!open[i];render(i)};tb.appendChild(tr);
  dr=document.createElement("tr");dr.id="det"+i;tb.appendChild(dr)}
 const show=visible(it);
 tr.style.display=show?"":"none";
 tr.innerHTML="<td>"+(i+1)+"</td><td><span class='b "+r.verdict+"'>"+r.verdict+(r.score!==""?" "+r.score:"")+"</span></td><td>"+
  esc((it.country?it.country+" - ":"")+(it.name?it.name+" - ":"")+(r.title||""))+"<br><small>"+esc(it.url)+"</small></td><td>"+esc(r.message)+"</td>";
 dr.style.display=(show&&open[i])?"":"none";
 dr.innerHTML=open[i]?"<td></td><td colspan='3'>"+detail(it.res)+"</td>":"";
 counter()}
function applyFilter(){reg.forEach((_,i)=>render(i))}
/* ---------- running checks ---------- */
async function doOne(i){const it=reg[i];let r;
 try{const ac=new AbortController();const to=setTimeout(()=>ac.abort(),70000);
  const resp=await fetch("/check?u="+encodeURIComponent(it.url)+"&c="+encodeURIComponent(it.country)+"&n="+encodeURIComponent(it.name),{signal:ac.signal});
  clearTimeout(to);r=await resp.json()}
 catch(e){r={input:it.url,status:"ERROR",verdict:"ERROR",score:0,message:"Server not reachable or too slow (is Pydroid still running?)",checks:[]}}
 it.res=r;render(i)}
function prog(done,total,t0){const el=(Date.now()-t0)/1000,eta=done?Math.round(el/done*(total-done)):0;
 $("bar").firstChild.style.width=(100*done/total)+"%";
 status("Checking "+done+" / "+total+"  |  about "+(eta>=60?Math.round(eta/60)+" min":eta+" s")+" left")}
async function runIdx(list){
 if(run.on){alert("A check is already running.");return}
 if(!list.length){status("Nothing to check.");return}
 run.on=true;run.stop=false;$("stopb").style.display="";
 const t0=Date.now(),W=parseInt($("spd").value);let next=0,done=0;
 async function worker(){while(!run.stop&&next<list.length){const i=list[next++];await doOne(i);done++;prog(done,list.length,t0)}}
 await Promise.all(Array.from({length:W},worker));
 if(!run.stop){const bad=list.filter(i=>reg[i].res&&reg[i].res.verdict=="ERROR");
  if(bad.length){status("Retrying "+bad.length+" failed link(s) gently...");await sleep(3000);let n2=0;
   const w2=async()=>{while(!run.stop&&n2<bad.length){await doOne(bad[n2++])}};await Promise.all([w2(),w2()])}}
 run.on=false;$("stopb").style.display="none";$("bar").firstChild.style.width="0";
 status(run.stop?"Stopped.":"Done: "+list.length+" link(s) in "+Math.round((Date.now()-t0)/1000)+" s.")}
const all=()=>reg.map((_,i)=>i);
function runNew(){runIdx(all().filter(i=>!reg[i].res))}
function runErr(){runIdx(all().filter(i=>!reg[i].res||reg[i].res.verdict=="ERROR"))}
function runAll(){runIdx(all())}
function autoSet(){clearInterval(timer);const m=parseInt($("auto").value);
 if(m>0)timer=setInterval(()=>{if(!run.on)runIdx(all().filter(i=>reg[i].res&&reg[i].res.status!="NOT_YOUTUBE"))},m*60000);
 status(m>0?"Auto re-check every "+m+" min (keep this tab open).":"Auto re-check off.")}
function clearAll(){if(!confirm("Remove all items from the screen? (Saved files on the phone stay.)"))return;reg=[];idx={};open={};tb.innerHTML="";status("Cleared.")}
/* ---------- export ---------- */
function save(name,t,type){const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([t],{type:type}));a.download=name;a.click()}
function merged(){return reg.map(it=>Object.assign({country:it.country,name:it.name,input:it.url},it.res||{status:"UNCHECKED",verdict:"UNCHECKED"}))}
function passes(r){const inc=$("inc").value;
 const ok=r.verdict=="TRUSTED"||(inc!="strict"&&r.verdict=="GOOD")||(inc=="loose"&&r.verdict=="REVIEW");
 return ok&&(!$("liveonly").checked||(r.live&&r.live.is_live))}
function dlApp(){const g={};merged().filter(passes).forEach(r=>{const c=r.country||"Other";(g[c]=g[c]||[]).push({name:r.name||r.title,url:r.input,channel_id:r.channel_id,video_id:r.video_id,embed_url:r.embed_url,type:r.type,verdict:r.verdict,score:r.score,is_live:!!(r.live&&r.live.is_live),live_hours:r.live&&r.live.hours,h247:r.live&&r.live.h247,uptime_pct:r.live&&r.live.uptime_pct,subscribers:r.stats&&r.stats.subs,verified:!!(r.stats&&r.stats.verified),checked_at:r.checked_at})});
 const o={generated_at:new Date().toISOString(),note:"Only items that passed the trust check ("+$("inc").value+"). Live status changes - re-check regularly.",total_channels:Object.values(g).reduce((a,b)=>a+b.length,0),countries:Object.keys(g).sort().map(c=>({country:c,channels:g[c]}))};
 save("news_channels_app_ready.json",JSON.stringify(o,null,2),"application/json")}
function dlTxt(){save("trusted_urls.txt",merged().filter(passes).map(r=>(r.country?r.country+" | ":"")+(r.name||r.title||"")+(r.country||r.name||r.title?" | ":"")+r.input).join("\n"),"text/plain")}
function dlFull(){save("embed_results_full.json",JSON.stringify(merged(),null,2),"application/json")}
function dlCsv(){const q=s=>'"'+String(s==null?"":s).replace(/"/g,'""')+'"';
 const rows=[["country","name","url","verdict","score","status","live_now","h247","uptime_pct","subscribers","channel_id","embed_url","warnings"]];
 merged().forEach(r=>rows.push([r.country,r.name,r.input,r.verdict,r.score,r.status,r.live&&r.live.is_live?"yes":"no",r.live&&r.live.h247,r.live&&r.live.uptime_pct,r.stats&&r.stats.subs,r.channel_id,r.embed_url,(r.warnings||[]).join(" ; ")]));
 save("embed_results.csv",rows.map(r=>r.map(q).join(",")).join("\n"),"text/csv")}
(async()=>{try{const resp=await fetch("/results");const arr=await resp.json();
 arr.forEach(r=>addItem(r.input,r.country,r.name||r.title,r.verdict?r:null));
 status(arr.length?"Loaded "+arr.length+" saved results from last time.":"Ready. Add files or paste links.")}catch(e){}})();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, ctype, body):
        b = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except Exception:
            pass

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        if p.path == "/":
            self.send(200, "text/html; charset=utf-8", PAGE)
        elif p.path == "/check":
            qs = urllib.parse.parse_qs(p.query)
            u = qs.get("u", [""])[0]
            try:
                r = check_one(u)
            except Exception as e:
                r = {"input": u, "status": "ERROR", "verdict": "ERROR", "score": 0, "checks": [],
                     "message": "Internal error: %s" % e, "confidence": "none", "checked_at": now()}
            if qs.get("c", [""])[0]:
                r["country"] = qs["c"][0]
            if qs.get("n", [""])[0]:
                r["name"] = qs["n"][0]
            if r["status"] != "ERROR":
                with LOCK:
                    SAVED[u] = r
                    DIRTY["v"] = True
            self.send(200, "application/json; charset=utf-8", json.dumps(r, ensure_ascii=False))
        elif p.path == "/results":
            with LOCK:
                data = json.dumps(list(SAVED.values()), ensure_ascii=False)
            self.send(200, "application/json; charset=utf-8", data)
        else:
            self.send(404, "text/plain", "not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] != "serve":
        for line in sys.argv[1:]:
            print(json.dumps(check_one(line), ensure_ascii=False, indent=2))
    else:
        load_saved()
        atexit.register(save_now)
        threading.Thread(target=saver, daemon=True).start()
        print("Open http://localhost:%d in your browser (Ctrl+C to stop)" % PORT)
        try:
            Server(("127.0.0.1", PORT), H).serve_forever()
        except KeyboardInterrupt:
            save_now()
