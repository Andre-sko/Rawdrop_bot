"""
Real-time traffic alerts: compares the FEDRO feed with the previous round
and finds what is new, what got worse (e.g. became a closure) and what reopened.
"""

import json
import os
from pathlib import Path

import traffic

STATE_FILE = Path(os.environ.get("TRAFFIC_ALERTS_FILE", "traffic_alerts.json"))
BASE_CATS = ["closed", "accident"]
OPTIONS = {
    "": BASE_CATS,
    "snow": BASE_CATS + ["winter"],
    "winter": BASE_CATS + ["winter"],
    "all": ["closed", "accident", "winter", "traffic", "works", "other"],
}


class Watcher:
    def __init__(self):
        try:
            e = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            e = {}
        self.subs: dict = e.get("subs", {})        # chat_id (str) -> {"canton", "cats", "passes"}
        self.active: dict = e.get("active", {})    # situation id -> {"category", "text", "pass"}
        self.started: bool = e.get("started", False)

    def save(self):
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"subs": self.subs, "active": self.active, "started": self.started},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)

    # ------------------------------------------------ subscriptions

    def subscribe(self, chat_id: int, canton: str, option: str = "") -> dict:
        sub = self.subs.get(str(chat_id), {"passes": False})
        sub.update(canton=canton, cats=OPTIONS.get(option, BASE_CATS))
        self.subs[str(chat_id)] = sub
        self.save()
        return sub

    def unsubscribe(self, chat_id: int):
        sub = self.subs.get(str(chat_id))
        if sub:
            sub["cats"] = []
            if not sub.get("passes"):
                self.subs.pop(str(chat_id))
        self.save()

    def set_passes(self, chat_id: int, on: bool):
        sub = self.subs.setdefault(str(chat_id), {"canton": os.environ.get("TRAFFIC_CANTON", "VS"), "cats": []})
        sub["passes"] = on
        if not on and not sub.get("cats"):
            self.subs.pop(str(chat_id))
        self.save()

    # ------------------------------------------------ comparison

    def compare(self, situations: list[dict]) -> list[dict]:
        """Returns events: new / worse / reopened. Updates the state."""
        # Safety: a suddenly empty feed is probably a failure, not "everything reopened"
        # (there is always some roadwork in Switzerland; a drop below 30% is suspicious too)
        if self.active and (not situations or (len(self.active) >= 10 and len(situations) < 0.3 * len(self.active))):
            return []
        current = {
            s["id"]: {"category": s["category"], "text": s["text"], "pass": traffic.pass_of(s["text"])}
            for s in situations
        }
        events = []
        if self.started:
            for sid, s in current.items():
                before = self.active.get(sid)
                if before is None:
                    events.append({"kind": "new", **s})
                elif traffic.PRIORITY[s["category"]] < traffic.PRIORITY[before["category"]] \
                        and s["category"] in ("closed", "accident"):
                    events.append({"kind": "worse", **s})
            for sid, before in self.active.items():
                if sid not in current and before["category"] in ("closed", "winter"):
                    events.append({"kind": "reopened", **before})
        self.active = current
        self.started = True
        self.save()
        return events

    @staticmethod
    def wants(event: dict, sub: dict) -> bool:
        cat = event["category"]
        canton = sub.get("canton", "VS")
        terms = traffic.CANTONS.get(canton, [canton])
        in_canton = traffic.matches(event["text"], terms)
        if in_canton and cat in sub.get("cats", []):
            return True
        # passes anywhere in Switzerland
        if sub.get("passes") and event.get("pass") and cat in ("closed", "winter"):
            return True
        return False


def format_event(ev: dict) -> str:
    icon = traffic.ICON[ev["category"]]
    if ev["category"] == "closed" and traffic.RE_WINTER.search(ev["text"]):
        icon = "⛔❄️"
    text = ev["text"] if len(ev["text"]) <= 350 else ev["text"][:350].rsplit(" ", 1)[0] + "…"
    pass_name = f"[{ev['pass']}] " if ev.get("pass") else ""
    if ev["kind"] == "reopened":
        return f"✅ <b>Ended / reopened</b> {pass_name}\n<s>{_esc(text)}</s>"
    if ev["kind"] == "worse":
        return f"⬆️ <b>Got worse</b> {icon} {pass_name}\n{_esc(text)}"
    return f"🆕 {icon} {pass_name}\n{_esc(text)}"


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
