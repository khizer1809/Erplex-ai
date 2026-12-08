"""Scheduled reports. The ERP runs them (webpage/rag_schedule_server_script.py), so no computer of ours has to be on.
This side only prepares them while the person is signed in: the report's query is saved in the ERP with its dates left
blank, together with how its columns are laid out. No AI is involved when it runs."""
import json
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import sqlglot
from sqlglot import exp

import config
import context
import rag
import storage
import storage_erp

DOCTYPE = "RAG Schedule"
EVERY = ("daily", "weekdays", "weekly")
MAX_PER_USER = 10
_NAME = re.compile(r"[0-9a-z]{6,40}")
_DAY = re.compile(r"(\d{4}-\d\d-\d\d)(.*)", re.S)


def save_answer(cid, question, result):
    """Puts one question and its answer into a chat. The query and the report settings stay on the server."""
    sql, state = result.pop("sql", None), result.pop("state", None)
    if state:
        storage.set_state(cid, state)
    storage.add_message(cid, "user", question)
    payload = {"sections": result["sections"]} if result.get("sections") else \
        {"options": result["options"]} if result.get("options") else result.get("rows")
    storage.add_message(cid, "assistant", result.get("answer") or "", result.get("intent"), payload, question, sql)


def next_time(every, at, weekday, tz, after):
    """The first moment after `after` that matches. `at` is "HH:MM" in the person's own time zone; weekday 0 = Monday.
    "weekdays" means the business's working days: 08:00 in India on Saturday is still the US Friday."""
    zone = ZoneInfo(tz)
    first = datetime.fromtimestamp(after, zone).date()
    hour, minute = map(int, at.split(":"))
    for n in range(9):
        day = first + timedelta(n)
        moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp()
        if moment > after and (every == "daily"
                               or (every == "weekdays" and datetime.fromtimestamp(moment, ZoneInfo(config.TIMEZONE)).weekday() < 5)
                               or (every == "weekly" and day.weekday() == weekday)):
            return moment


def moving(label):
    """True for words such as "today" or "last week", which mean other days at another time."""
    first = context.resolve_date(label, date(2001, 3, 15))
    return bool(first) and first != context.resolve_date(label, date(2002, 7, 10))


def _role(literal):
    """Whether a date in a query is the start or the end of the period, judged by the comparison around it."""
    child, parent = literal, literal.parent
    while parent is not None:
        if isinstance(parent, exp.Between):
            return "__D_TO__" if child is parent.args.get("high") else "__D_FROM__"
        if isinstance(parent, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
            lower = isinstance(parent, (exp.GT, exp.GTE))
            if child is parent.this:   # '2026-12-07' <= column
                lower = not lower
            return "__D_FROM__" if lower else "__D_TO__"
        child, parent = parent, parent.parent
    return "__D_FROM__"


def blank_dates(sql, start, end):
    """The query with the period's dates replaced by marks the ERP fills in at every run. Returns (query, marks made)."""
    tree = sqlglot.parse_one(sql, read="mysql")
    after = (date.fromisoformat(end) + timedelta(1)).isoformat()
    found = 0
    for literal in list(tree.find_all(exp.Literal)):
        match = literal.is_string and _DAY.fullmatch(literal.this)
        if not match or match.group(1) not in (start, end, after):
            continue
        day = match.group(1)
        mark = "__D_NEXT__" if day == after else _role(literal) if start == end else \
            "__D_FROM__" if day == start else "__D_TO__"
        literal.set("this", mark + match.group(2))
        found += 1
    return tree.sql(dialect="mysql", identify=True), found


def prepare(question, state):
    """What the ERP needs to run a chat's current report again: (query, layout, settings)."""
    if not state or not state.get("turns"):
        raise ValueError("This chat has no report to schedule")
    sql = state["turns"][-1]["sql"]
    names = [column.alias_or_name for column in sqlglot.parse_one(sql, read="mysql").selects]
    headed = list(rag.under_headings([dict.fromkeys(names, 0)], f"{question} {context.render(state)}")[0])
    spec = {"headings": {a: b for a, b in zip(names, headed) if a != b},
            "not_additive": [n for n in names if rag._NOT_ADDITIVE.search(n)],
            "hide": state.get("hide") or [], "order": state.get("order") or [], "sort": state.get("sort") or [],
            "sections": state.get("sections") if "__SPLIT__" in sql else None, "label": None}
    period = state.get("date")
    if not period:   # "next 30 days": the query itself holds today's date
        today = config.now().date().isoformat()
        if f"'{today}" in sql:
            period = {"label": "today", "from": today, "to": today}
    if period and moving(period.get("label")):
        sql, found = blank_dates(sql, period["from"], period["to"])
        if not found:
            raise ValueError("I cannot move the dates of this report to a new day, so it cannot be scheduled")
        spec["label"] = period["label"]
    kept = {**{k: v for k, v in state.items() if k != "pending"}, "turns": state["turns"][-1:]}
    return sql, spec, kept


def _rows(user):
    return storage_erp._list(DOCTYPE, ["title", "question", "spec", "every", "at_time", "weekday", "tz", "run_now", "last_ts",
                                       "last_chat", "error"], [["owner", "=", user]], "creation asc", 100)


def listing(user):
    out = []
    for r in _rows(user):
        try:
            upcoming = next_time(r["every"], r["at_time"], r["weekday"], r["tz"], time.time())
            label = json.loads(r["spec"] or "{}").get("label")
        except (KeyError, ValueError):
            upcoming, label = None, None
        out.append({"id": r["name"], "title": r["title"], "question": r["question"], "every": r["every"], "at": r["at_time"],
                    "weekday": r["weekday"], "next_run": upcoming, "run_now": bool(r["run_now"]), "last_run": r["last_ts"] or None,
                    "last_chat": r["last_chat"] or None, "error": r["error"] or None, "period": label})
    return out


def check_when(every, at, weekday, tz):
    try:
        ok = every in EVERY and next_time(every, at, weekday, tz, time.time()) is not None
    except (KeyError, ValueError):   # a time zone or a time that does not exist
        ok = False
    if not ok:
        raise ValueError("Choose how often and at what time")


def check_room(user):
    if config.CHAT_STORE != "erp":
        raise ValueError("Scheduled reports need the chats to be stored in the ERP")
    if len(_rows(user)) >= MAX_PER_USER:
        raise ValueError(f"You can keep {MAX_PER_USER} scheduled reports. Delete one first")


def add(user, title, question, state, every, at, weekday, tz):
    check_when(every, at, weekday, tz)
    check_room(user)
    sql, spec, kept = prepare(question, state)
    now = datetime.now(ZoneInfo(tz))
    storage_erp._create(DOCTYPE, {
        "title": title[:60], "question": question, "query_sql": sql, "spec": json.dumps(spec, default=str),
        "chat_state": json.dumps(kept, default=str), "every": every, "at_time": at, "weekday": weekday, "tz": tz, "run_now": 0,
        # today's time has already passed: the first run is the next one, not at once
        "last_day": now.strftime("%Y-%m-%d") if now.strftime("%H:%M") >= at else ""})


def _own(user, sid):
    return _NAME.fullmatch(sid) and any(r["name"] == sid for r in _rows(user))


def remove(user, sid):
    if _own(user, sid):
        storage_erp._erase(DOCTYPE, sid, {"title": "deleted", "question": "", "query_sql": "", "spec": "", "chat_state": ""})


def run_now(user, sid):
    if _own(user, sid):
        storage_erp._update(DOCTYPE, sid, {"run_now": 1, "error": ""})
