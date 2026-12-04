"""Visitor analytics: one append-only JSONL file per day (brief section 9).

    <data_dir>/analytics/events_YYYYMMDD.jsonl

Every line is one event with `ts` (ISO local time), `t` (seconds since pickup), `sid` and
`ev`. Lines are flushed as written and synced at session end, so a power cut loses at most
the half-written last line, which the readers simply skip. A session's events all go into
the file of the day it started, so a call across midnight is never split.

The engine calls start() on pickup, event() as things happen, and end() when the session
is over. end() writes the session summary (section 9.2): the engine passes what only it
knows (seconds per state, talk time, recording name...) and the rest is worked out here
from the session's own events. daily() and sessions_csv() read the files back for the
status page and s2l-admin.
"""
import csv
import io
import json
import os
import secrets
import statistics
import time
from pathlib import Path

# Session summary columns, in CSV order (section 9.2, plus consent_s for the consent line).
SUMMARY = ["duration_s", "consent_s", "intro_s", "wait_press_s", "talking_s", "echo_s",
           "parked_s", "pressed", "furthest_stage", "replies", "cancelled", "talk_time_s",
           "speech_ratio", "speech_runs", "mean_run_s", "median_pause_s", "longest_silence_s",
           "time_to_stage_5_s", "time_to_stage_9_s", "echo_listen_s", "murmur_s", "murmur_bed",
           "pedal_presses_after_start", "pedal_holds", "longest_hold_s", "voice", "recording"]
CSV_HEAD = ["sid", "day", "start", "via", "why", "held_s"] + SUMMARY
HOLD_S = 1.2   # a pedal press longer than this counts as a hold


def read_events(path):
    """All events in one day file. Skips blank or broken lines (power cut mid-write)."""
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and "ev" in e:
                    out.append(e)
    except OSError:
        pass
    return out


def _r(x, nd=1):
    return None if x is None else round(x, nd)


def _med_max(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return {"median": _r(statistics.median(xs)) if xs else None,
            "max": _r(max(xs)) if xs else None}


class Analytics:
    def __init__(self, data_dir, clock=time.time):
        self.dir = Path(data_dir) / "analytics"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.sid = None
        self.t0 = None
        self.day = None
        self.events = []   # the open session's events, for the summary

    # --- writing -------------------------------------------------------------------------
    def path(self, day):
        return self.dir / f"events_{day}.jsonl"

    def _day(self, ts):
        return time.strftime("%Y%m%d", time.localtime(ts))

    def _write(self, e, day, sync=False):
        try:
            with open(self.path(day), "a", encoding="utf-8") as f:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")
                f.flush()
                if sync:
                    os.fsync(f.fileno())
        except OSError:
            pass   # analytics must never stop the booth

    def start(self, via):
        """New session: returns its id and logs `pickup`. An unfinished session is closed first."""
        if self.sid:
            self.end("service_stop")
        now = self.clock()
        self.sid = time.strftime("%H%M%S", time.localtime(now)) + secrets.token_hex(2)
        self.t0, self.day, self.events = now, self._day(now), []
        self.event("pickup", via=via)
        return self.sid

    def event(self, ev, **fields):
        """Log one event. Outside a session (background jobs) `sid` and `t` are null."""
        now = self.clock()
        e = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
             "t": round(now - self.t0, 2) if self.sid else None, "sid": self.sid, "ev": ev}
        e.update(fields)
        if self.sid:
            self.events.append(e)
        self._write(e, self.day if self.sid else self._day(now), sync=(ev == "end"))
        return e

    def end(self, how, **summary):
        """Close the session with an `end` event carrying the summary; returns the summary."""
        if not self.sid:
            return {}
        s = derive(self.events, self.clock() - self.t0)
        s.update(summary)
        self.event("end", why=how, **s)
        self.sid, self.events = None, []
        return s

    # --- reading -------------------------------------------------------------------------
    def days(self):
        return sorted(p.stem.split("_", 1)[1] for p in self.dir.glob("events_*.jsonl"))

    def sessions(self, day=None, events=None):
        """One dict per session in the day file (today by default): sid, start, via,
        end event (or None if still open) and its events."""
        day = day or self._day(self.clock())
        out = {}
        for e in read_events(self.path(day)) if events is None else events:
            sid = e.get("sid")
            if not sid:
                continue
            s = out.setdefault(sid, {"sid": sid, "day": day, "start": e.get("ts"),
                                     "via": None, "end": None, "events": []})
            s["events"].append(e)
            if e["ev"] == "pickup":
                s["start"], s["via"] = e.get("ts"), e.get("via")
            elif e["ev"] == "end":
                s["end"] = e
        return list(out.values())

    def daily(self, day=None):
        """Today's numbers for the status page and `s2l-admin stats` (section 9.3)."""
        day = day or self._day(self.clock())
        all_ev = read_events(self.path(day))
        ss = self.sessions(day, all_ev)
        summ = [s["end"] or derive(s["events"]) for s in ss]
        ev = lambda s, name: [e for e in s["events"] if e["ev"] == name]
        stage = [x.get("furthest_stage") or 0 for x in summ]
        funnel = {
            "pickups": len(ss),
            "consent": sum(1 for s in ss if ev(s, "consent_played")),
            "heard_intro": sum(1 for s in ss if any(not e.get("cut") for e in ev(s, "intro_done"))),
            "pressed": sum(1 for x in summ if x.get("pressed")),
            "spoke": sum(1 for s in ss if ev(s, "first_speech")),
            "stage_5": sum(1 for n in stage if n >= 5),
            "stage_9": sum(1 for n in stage if n >= 9),
            "echo_30s": sum(1 for x in summ if (x.get("echo_listen_s") or 0) > 30),
        }
        ended = [s["end"] for s in ss if s["end"]]
        endings, hung_at = {}, {}
        for e in ended:
            endings[e.get("why")] = endings.get(e.get("why"), 0) + 1
            if e.get("why") == "hangup":
                n = e.get("furthest_stage") or 0
                k = "9+" if n >= 9 else str(n)
                hung_at[k] = hung_at.get(k, 0) + 1
        hist = {}
        for n in stage:
            hist[str(n)] = hist.get(str(n), 0) + 1
        hours = {}
        for s in ss:
            h = (s["start"] or "T??")[11:13]
            hours[h] = hours.get(h, 0) + 1
        press_delay = [e.get("since_intro_s") for s in ss for e in ev(s, "press")]
        last = lambda name: next((e for e in reversed(all_ev) if e["ev"] == name), None)
        return {
            "day": day,
            "pickups": funnel["pickups"],
            "starts": funnel["pressed"],
            "open": sum(1 for s in ss if not s["end"]),
            "funnel": funnel,
            "times": {"session_s": _med_max(x.get("duration_s") for x in ended),
                      "press_delay_s": _med_max(press_delay),
                      "talk_s": _med_max(x.get("talk_time_s") for x in ended),
                      "echo_s": _med_max(x.get("echo_listen_s") for x in ended)},
            "median_duration_s": _med_max(x.get("duration_s") for x in ended)["median"],
            "stages": dict(sorted(hist.items(), key=lambda kv: int(kv[0]))),
            "endings": endings,
            "hangup_stage": hung_at,
            "by_hour": dict(sorted(hours.items())),
            "murmur_ingest": last("murmur_ingest"),
            "murmur_bed": last("murmur_bed"),
        }

    def sessions_csv(self, day=None, all_days=False):
        """sessions.csv text: one row per finished session (section 9.4)."""
        buf = io.StringIO()
        w = csv.DictWriter(buf, CSV_HEAD, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for d in (self.days() if all_days else [day or self._day(self.clock())]):
            for s in self.sessions(d):
                if s["end"]:
                    w.writerow({**s["end"], "sid": s["sid"], "day": d, "start": s["start"],
                                "via": s["via"]})
        return buf.getvalue()

    def export_csv(self, out, day=None):
        """Write sessions.csv (every day unless `day` is given) and return its path."""
        out = Path(out)
        out.write_text(self.sessions_csv(day, all_days=day is None), encoding="utf-8")
        return out


def derive(events, duration=None):
    """The summary fields that follow from a session's own events. The engine's values win."""
    t = lambda e: e.get("t") or 0
    first = lambda name: next((e for e in events if e["ev"] == name), None)
    stages = [e.get("stage") or 0 for e in events if e["ev"] in ("reply", "stage")]
    press = first("press")
    pedals = [e for e in events if e["ev"] == "pedal"]
    holds = [e.get("held_s") or 0 for e in pedals]
    reach = lambda n: next((t(e) for e in events if e["ev"] in ("reply", "stage")
                            and (e.get("stage") or 0) >= n), None)
    echo = first("echo_start")
    intro = first("intro_done")
    consent = first("consent_played")
    if duration is None:
        duration = max((t(e) for e in events), default=0)
    s = {
        "duration_s": _r(duration),
        "pressed": press is not None,
        "furthest_stage": max(stages, default=0),
        "replies": sum(1 for e in events if e["ev"] == "reply"),
        "cancelled": sum(1 for e in events if e["ev"] == "reply_cancelled"),
        "time_to_stage_5_s": _r(reach(5)),
        "time_to_stage_9_s": _r(reach(9)),
        "echo_listen_s": _r(duration - t(echo)) if echo else 0,
        "pedal_presses_after_start": len(pedals),
        "pedal_holds": sum(1 for h in holds if h > HOLD_S),
        "longest_hold_s": _r(max(holds, default=0)),
        "voice": intro.get("voice") if intro else None,
    }
    if consent:
        s["consent_s"] = _r(t(consent))
    return s
