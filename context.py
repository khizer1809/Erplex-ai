import copy
import difflib
import json
import re
from datetime import date, timedelta

import sqlglot
from sqlglot import exp

import config
import fields as field_catalog
import grounding
import sql_guard

TURNS_KEPT = 5
DATED_SUBJECTS = {"calls", "quotes", "supplier calls", "follow-ups", "meetings", "remarks"}   # a carried date applies to these
SUBJECT_ONLY_FILTERS = {"status"}   # a call outcome and a quote status are different things: dropped when the subject changes

# words in the user's message that allow a subject / grouping to be set
SUBJECTS = {"supplier calls": ("supplier call",), "calls": ("call", "dial"), "quotes": ("quote",), "follow-ups": ("follow",),
            "meetings": ("meeting",), "remarks": ("remark",), "projects": ("project",),
            "organizations": ("organization", "organisation", "lead", "supplier", "record", "compan", "partner", "supplier")}
DIMENSIONS = {"account manager": ("manager", "account", "caller", "person", "who"), "city": ("city", "cities", "location", "town"),
              "status": ("status", "outcome"), "segment": ("segment",), "lead source": ("source",), "project": ("project",),
              "referred by": ("referred", "refered", "reffered", "reffred"),
              "date": ("date", "day", "daily", "week", "month")}
GROUP_COLUMNS = {"account manager": {"account_manager", "modified_by1"}, "city": {"city"},
                 "status": {"status", "contact_status", "new_value", "call_status", "quote_analysis_status"},
                 "segment": {"type_of_main_segment1", "type_of_segment", "segment", "deals_in_segment_child_table", "type_of_main_segment"},
                 "lead source": {"lead_source"}, "referred by": {"referred_by"}, "qualified": {"qualified"},
                 "site name": {"project_name", "site_name"}}

_PERIOD = r"today|day before yesterday|yesterday|this week|last week|this month|last month|this year|last year|last \d+ days?"
_CLEAR_DATE = re.compile(r"\ball[ -]?time\b|\ball dates\b|\bany date\b|\btill date\b|\bsince the beginning\b|"
                         r"\b(remove|clear|drop|without|no|ignore)( the| any)? date\b", re.I)
_DATE_WORDS = re.compile(r"\d|today|yesterday|tonight|week|month|year|\bday|date|since|between|january|february|march|april|\bmay\b|"
                         r"june|july|august|september|october|november|december", re.I)
# "dont take today", "not just for today": the period named is the one NOT wanted
_NOT_PERIOD = re.compile(r"\b(?:do ?n[o'’]?t|not|never|without|instead of|remove|ignore|drop)\s+"
                         r"(?:(?:take|show|give|use|consider|filter|just|only|for|of|the|to|on|it|by)\s+){0,4}"
                         r"(?:" + _PERIOD + r")(?:'s)?\b", re.I)
# "overall" = all dates, unless it describes a score ("overall onboarding score") or the message names a date
_OVERALL = re.compile(r"\bover[ -]?all\b(?!\s+(?:onboarding\s+)?(?:scor|rating|rank))", re.I)
# "overall" is not here: it changes the date only, never the filters or the grouping
_REMOVAL_WORDS = re.compile(r"\b(all|any|every|remove|clear|without|drop|ignore|entire|total|regardless|ever|no|not|forget|delete|undo|skip)\b", re.I)
_NO_IN_A_VALUE = re.compile(r"\bno response\b|\bqualified\s+(?:to\s+)?no\b|\bnumber not in service\b", re.I)
_TAKING_OUT = re.compile(r"\b(remove|drop|forget|delete|undo|skip|ignore|clear|without|get rid of|take (?:it |that |this )?(?:off|out)|no longer)\b", re.I)
_CALL_WORDS = {"call", "calls", "called", "dial", "dials", "dialed", "dialled"}
# filters whose real values are a short fixed list: what the user typed is matched to the stored name
CLOSED_LISTS = {"referral type": "p.referral_type", "lead source": "p.lead_source"}
# "get me a report ..." starts a new report: the filters of the earlier one do not belong to it
_FRESH_REPORT = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay|now|so|then|next|just|simply|please|kindly|can you|could you|would you|will you|"
                           r"forget (?:that|this|it))\b[\s,]*)*"
                           r"(?:(?:i (?:want|need)|get|give|show|make|create|build|prepare|pull|generate|start)\s+(?:me\s+|us\s+)?)"
                           r"(?:a|an|one|another)\s+(?:(?:new|fresh|different)\s+)?report\b", re.I)
# "now I want count of quotes by segment": a whole question of its own, unless it points back at what is on screen
_FULL_QUESTION = re.compile(r"^\W*(?:(?:ok|okay|now|so|then|next|please)\b[\s,]*)*(?:(?:i (?:want|need)|give me|show me|get me)\s+(?:the |a )?)?"
                            r"(?:count|number|total) of (?:leads|organi[sz]ations|quotes|calls|suppliers|companies|partners|records)\b[^,]*?\bby\b", re.I)
_POINTS_BACK = re.compile(r"\b(?:same|these|those|them|too|also|again|instead|above)\b", re.I)
_FORGET_THAT = re.compile(r"^\W*(?:(?:ok|okay|now)\W+)?forget (?:that|this|it)\b\W*", re.I)
# "count of leads by contact status and segment": the words after "by", when every one of them is a known grouping
_BY_LIST = re.compile(r"\b(?:count|number|total) of [a-z]+(?: [a-z]+)? by (.+?)(?=[,.:?;]|$|\s+(?:last|this)\s+(?:week|month|year)\b|"
                      r"\s+(?:today|yesterday|for|in|where|with|only|excluding)\b)", re.I)
_GROUP_NAMES = {"segment": "segment", "type of main segment": "segment", "city": "city", "lead source": "lead source",
                "account manager": "account manager", "manager": "account manager", "caller": "account manager",
                "status": "status", "contact status": "status", "quote status": "status", "outcome": "status", "call outcome": "status",
                "qualified": "qualified", "site name": "site name", "referred by": "referred by"}
_ONE_MORE = re.compile(r"\b(?:add|also group by|break it down by)\s+(qualified|site name)\b(?!\s+(?:yes|no|leads?)\b)", re.I)
_UNGROUP = re.compile(r"\b(?:remove|drop)\s+(?:the\s+)?([a-z ]+?)\s+grouping\b", re.I)
_VALUE_CUE = r"\b(?:only|include|add|also|exclude|excluding|filter to|show only)\s+(?:include\s+)?"
# "qualified" asked for as a column, which is not the same as asking for the qualified ones only
_QUALIFIED_AS_COLUMN = re.compile(r"\b(?:by(?:\s+[a-z]+){0,3}?\s+and|by|add|include)\s+qualified\b(?!\s+(?:yes|no|only|leads?|organi|suppliers?|"
                                  r"compan|partners?|records?|contacts?))|\bqualified\s+(?:column|to the report|too)\b", re.I)
_ADD_WORDS = re.compile(r"\b(add|also|include|plus|along with|as well|in addition|too)\b", re.I)
_REPLACE_WORDS = re.compile(r"\b(instead|only|just|rather|replace|change|switch)\b", re.I)
_CLEAR_GROUP = re.compile(r"\b(no|without|remove( the)?|drop( the)?) group(ing)?\b|\b(just|only) the total\b|\btotal only\b", re.I)
_RESET = re.compile(r"\b(start over|start fresh|from scratch|reset( all| the)?( filters)?|clear (all|the) filters|new topic|"
                    r"forget (?:about )?(?:the |all |that |this |my |your |every ?thing |previous |earlier )*(?:logic|conditions?|criteria|filters?|"
                    r"every ?thing|previous|earlier|above|before)|"
                    r"new (?:logic|conditions?|criteria|filters?)|(?:ignore|discard|drop) (?:all |the )?(?:previous|earlier|above|old))\b", re.I)


_NOT_VALUES = {"wise", "each", "every", "per", "all", "any", "by", "the", "a", "an", "of", "for"}
_REFERS = re.compile(r"\b(top|first|highest|that|this|those|these|him|her|them|same)\b", re.I)


def needless_question(intent, reply, message, state):
    """True when the router asks the user something although the state already gives the context: an ASK, or a "chat"
    reply that is a question, or quotes old figures, in answer to a message about the data."""
    if not (state or {}).get("subject"):
        return False
    if intent == "ASK":
        return True
    about_data = date_in_message(fix_date_typos(message)) or any(
        _mentions(message, stems) for stems in [*SUBJECTS.values(), *DIMENSIONS.values()])
    if intent != "CHAT" or not about_data or re.search(
            r"\b(can|could|do) you\b|\bwhat (is|are|does)\b|\bhow (do|did|come)\b|\bwhy\b|\bthank", message, re.I):
        return False
    asks = reply.rstrip().rstrip("*_ ").endswith("?")
    # figures quoted from an old table in answer to a message naming a period: that needs a fresh lookup
    stale = bool(date_in_message(fix_date_typos(message))) and bool(re.search(r"\d", reply)) \
        and not re.search(r"\b(that|this|above|which)\b", message, re.I)
    return asks or stale


_LISTING = re.compile(r"\blist\b|\b(which|show( me)?( all)?( the)?) (organi[sz]ations|suppliers|companies|records|partners)\b", re.I)
_GROUPING_WORDS = re.compile(r"\b(by|per|each|group(ed)?|break ?down|wise)\b", re.I)


def wants_listing(message):
    """The user asks for the records themselves (one row each), not for totals per group."""
    return bool(_LISTING.search(message)) and not _GROUPING_WORDS.search(message)


# the team's words -> one fixed wording, so the same question always asks for the same thing
_TERMS = ((r"\b(?:accepted quotes?|quotes?[ -](?:accept(?:ed|ance)?s?|receiv(?:ed|es?)))\b", "quotes received"),
          (r"\bquotes?[ -]request(?:ed|s)?\b", "quotes requested"),
          (r"\bonboarding[ -]scor(?:es?|ing)\b", "onboarding score"))
_ORG_NAME = re.compile(r"(?:also )?(?:(?:add|include|show)(?: the)? )?(?:organi[sz]ation|company) names?", re.I)


def team_terms(text):
    """"quote accepted" means a quote received."""
    for pattern, wording in _TERMS:
        text = re.sub(pattern, wording, text, flags=re.I)
    return text


# A word that can mean more than one column. The bot asks which one is meant, then remembers the answer for the chat.
# "said" = wording that already makes the choice clear (checked in this order). The first option is number 1.
AMBIGUOUS = {
    "project": {
        "mentions": re.compile(r"\bprojects?\b", re.I),
        "said": {
            "own": re.compile(r"\bproject (?:field|column)\b|\b(?:not|no|without|instead of|never)\b[^.?]{0,30}\bchild\b|"
                              r"\b(?:main|own|parent) (?:record|table)\b|\beo[ -]owned\b|\bparent\b", re.I),
            "quotes": re.compile(r"\bquotes?\b|\bquoting\b|\bchild (?:table|record)s?\b|\bquote record\b", re.I)},
        "options": {"own": "the **Project field on the company's own record** (the project a event organiser owns, e.g. PROJ-0000)",
                    "quotes": "the **projects the company has quote on** (the quote list, a child table)"},
        "label": {"own": "project from the company's own record", "quotes": "project from the quote list"},
        "instruction": {
            "own": "\"project\" means the Project field on the company's own record: JOIN `tabProject` pr ON pr.name = p.project and "
                   "use pr.project_name. Never take projects from the `tabQuote Record` table (c.site_name).",
            "quotes": "\"project\" means the projects in the quote list: JOIN `tabQuote Record` c ON c.parent = p.name AND "
                    "c.parentfield = 'quote', then `tabProject` pr ON pr.name = c.site_name. Do not use p.project."}}}


def options_of(term):
    """The choices of an ambiguous word as [{"value", "label"}], for the page's option buttons."""
    return [{"value": k, "label": text.replace("**", "")} for k, text in AMBIGUOUS[term]["options"].items()]


def pick_choice(term, message, bare_only=False):
    """Which option of an ambiguous word the message chooses: "1", "2", "first", or (unless bare_only) wording like
    "not from the child table"."""
    keys, said = list(AMBIGUOUS[term]["options"]), message.strip().lower().rstrip(".!")
    for i, key in enumerate(keys):
        if re.fullmatch(rf"(?:option |number |no\.? )?{i + 1}|{('first', 'second', 'third')[i]}(?: one| option)?", said):
            return key
    if bare_only:
        return None
    return next((k for k, pattern in AMBIGUOUS[term]["said"].items() if pattern.search(message)), None)


def settle(state, message):
    """-> (state, question, pending). `question` is what to ask when the message uses a word with more than one meaning
    that the chat has not settled yet (pending = what to remember until the user answers); otherwise None."""
    s = copy.deepcopy(state) if state else new_state()
    s.setdefault("choices", {})
    for term, a in AMBIGUOUS.items():
        if not a["mentions"].search(message):
            continue
        said = pick_choice(term, message)
        if said:
            s["choices"][term] = said
        elif term not in s["choices"]:
            options = "\n".join(f"{i}. {text}" for i, text in enumerate(a["options"].values(), 1))
            return s, f"Quick check before I answer: by \"{term}\" do you mean\n{options}\n\nReply 1 or 2.", {"term": term, "question": message}
    return s, None, None


# Names that are never guessed: when what was typed fits several stored values, the user is asked which one.
_ORG_FILTER = re.compile(r"(?:organi[sz]ation|company)(?: name)?")
_CALLERS = "tabCall Status Partner Directory Mod Tracker.modified_by1"


def matching(typed, stored):
    """"SECURITY" fits "SECURITY" and "Security Systems"; a person's name fits every email that starts with it."""
    def words(text):
        return " " + " ".join(w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower())) + " "
    said = words(typed)
    if not said.strip() or "@" in typed:
        return []
    return [v for v in stored if (v.split("@")[0].lower().startswith(typed.strip().lower()) if "@" in v else said in words(v))]


def chosen(state, name):
    """The values of this filter that the user picked from a "which one?" question."""
    value = state.get("filters", {}).get(name, "")
    value = value[4:] if value.lower().startswith("not ") else value
    known = dict.fromkeys(v for values in state.get("picked", {}).get(name, {}).values() for v in values)
    return [v for v in known if v in value.split(", ") or v == value or (", " in v and v in value)]


def unclear(state, find_organizations):
    """Applies earlier picks to the filters. Returns (filter, typed, values) for the first name that fits several values."""
    for name, value in list(state["filters"].items()):
        organization = bool(_ORG_FILTER.fullmatch(name))
        if name not in ("segment", "account manager") and not organization:
            continue
        sign = "not " if value.lower().startswith("not ") else ""
        body = value[len(sign):]
        done = state.get("picked", {}).get(name, {})
        known = {v for values in done.values() for v in values}
        parts = []
        for typed in [body] if organization else body.split(", "):
            if typed.lower() in done:
                parts += done[typed.lower()]
                continue
            if typed not in known:
                if organization:
                    found = find_organizations(typed)
                else:
                    key = "p.type_of_main_segment1" if name == "segment" else \
                        _CALLERS if state["subject"] == "calls" else "p.account_manager"
                    found = matching(typed, [str(v) for v, _ in grounding.values(key)])
                if len(found) > 1:
                    return name, typed, found[:12]
            parts.append(typed)
        state["filters"][name] = sign + ", ".join(dict.fromkeys(parts))
    return None


def which_one(name, typed, values):
    """The question to ask, and its buttons."""
    labels = values + ["All of these" if len(values) < 12 else "These 12 only (type a fuller name for others)"]
    text = f"Which \"{typed}\" do you mean for {name}?\n" + "\n".join(f"{i}. {v}" for i, v in enumerate(labels, 1)) \
        + "\n\nReply with a number."
    return text, [{"value": str(i), "label": v} for i, v in enumerate(labels, 1)]


def picked_values(values, reply):
    """What the reply to which_one() chooses ([] if it is not an answer to it)."""
    said = reply.strip().lower().rstrip(".!")
    if said in ("all", "both", "all of these", "all of them", str(len(values) + 1)):
        return list(values)
    if said.isdigit():
        return values[int(said) - 1:int(said)] if int(said) else []
    return [v for v in values if v.lower() == said]


def new_state():
    return {"subject": None, "metrics": [], "date": None, "group_by": [], "filters": {}, "show": "", "turns": [], "choices": {}, "picked": {}, "sections": [],
            "fields": [], "columns": [], "sql_columns": [], "hide": [], "order": [], "sort": [], "keep_columns": False}   # "fields": columns the user picked on the page: [{id, table, column, label, kind}]


def reset(state):
    """A fresh state: filters, date and grouping are gone. The recent turns and what "project" means are kept."""
    s = state or new_state()
    return {**new_state(), "turns": s.get("turns", []), "choices": s.get("choices", {}), "picked": s.get("picked", {})}


_FILLER = {"i", "ill", "will", "give", "you", "me", "a", "an", "the", "my", "to", "and", "now", "ok", "okay", "please", "then",
           "is", "here", "are", "going", "shall", "let", "us", "lets", "it", "this", "that", "so", "just", "new", "can", "we"}


def reset_only(message):
    """True when the message only says to drop the earlier conditions ("forget the logic, I will give new condition")."""
    left = _words(_RESET.sub(" ", message))
    return bool(_RESET.search(message)) and not [w for w in left if w not in _FILLER]


def parse_changes(text):
    """The router's JSON object, or {} if it did not send a usable one."""
    found = re.search(r"\{.*\}", text or "", re.S)
    try:
        value = json.loads(found.group(0)) if found else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _words(value):
    return re.findall(r"[a-z0-9]+", str(value).lower())


def _list(value):
    items = value if isinstance(value, list) else [value] if value else []
    return [" ".join(str(x).split()) for x in items if str(x).strip()]


def _mentions(message, stems):
    return any(re.search(r"\b" + re.escape(s), message, re.I) for s in stems)


def subject_of(value, message):
    """The new subject, only if the user's words point to it."""
    text = str(value or "").lower().strip()
    if not text:
        return None
    for name, stems in SUBJECTS.items():
        if name == text or _mentions(text, stems):
            return name if _mentions(message, stems) else None
    return text[:40] if _mentions(message, [w[:5] for w in _words(text)]) else None


def dimension_of(value):
    text = str(value).lower()
    for name, stems in DIMENSIONS.items():
        if _mentions(text, stems):
            return name
    return " ".join(text.split())[:40]


def resolve_date(token, today=None):
    """'yesterday', 'last week', 'last 7 days', '2026-11-30', '2026-11-01 to 2026-11-15' -> {label, from, to}."""
    today = today or config.now().date()
    text = " ".join(str(token or "").lower().replace("_", " ").split())
    monday, first = today - timedelta(today.weekday()), today.replace(day=1)
    periods = {"today": (today, today), "yesterday": (today - timedelta(1),) * 2, "day before yesterday": (today - timedelta(2),) * 2,
               "this week": (monday, today),
               "last week": (monday - timedelta(7), monday - timedelta(1)), "this month": (first, today),
               "last month": ((first - timedelta(1)).replace(day=1), first - timedelta(1)),
               "this year": (today.replace(month=1, day=1), today),
               "last year": (date(today.year - 1, 1, 1), date(today.year - 1, 12, 31))}
    span = periods.get(text)
    days = re.fullmatch(r"(?:last|past) (\d{1,4}) days?", text)
    if days:
        span = (today - timedelta(int(days.group(1))), today)
    iso = re.findall(r"\d{4}-\d{2}-\d{2}", text)
    if not span and iso:
        try:
            span = tuple(sorted(date.fromisoformat(d) for d in (iso[0], iso[-1])))
        except ValueError:
            return None
    return {"label": text, "from": span[0].isoformat(), "to": span[1].isoformat()} if span else None


def fix_date_typos(message):
    """"ystrdy", "yestarday", "toady" -> the word meant, so a typo does not lose the date."""
    def fix(match):
        word = match.group(0).lower()
        for target in ("yesterday", "today"):
            if len(word) >= 4 and difflib.SequenceMatcher(None, word, target).ratio() >= 0.75:
                return target
        return match.group(0)

    return re.sub(r"[A-Za-z]+", fix, message)


def date_in_message(message):
    """What the user's own words say about the date: 'all', one period, or None (nothing, or several to compare)."""
    if _CLEAR_DATE.search(message):
        return "all"
    wanted = _NOT_PERIOD.sub(" ", message)
    found = {m.lower() for m in re.findall(r"\b(" + _PERIOD + r")\b", wanted, re.I)}
    if len(found) == 1:   # a period the user names always wins, also over "overall"
        return found.pop()
    years = {y for y in re.findall(r"\b(?:in|for|during|of|year)\s+(20\d\d)\b", wanted, re.I)}
    if not found and len(years) == 1:   # "quotes received in 2026"
        year = years.pop()
        return f"{year}-01-01 to {year}-12-31"
    if not found and (wanted != message or (_OVERALL.search(wanted) and not _DATE_WORDS.search(wanted))):
        return "all"
    return None


def _singular(value):
    return {w.rstrip("s") for w in _words(value)}


def real_value(name, typed):
    """"Event Organisers Dialled" -> "Event Organisers". None if no stored value fits what was typed."""
    said = _singular(typed)
    if "eo" in said:   # the team's short word for Event Organisers
        said |= {"event", "organiser"}
    fits = [v for v, _ in grounding.values(CLOSED_LISTS[name]) if _singular(v) and _singular(v) <= said]
    return max(fits, key=lambda v: len(_singular(v)), default=None)


def unknown_values(state):
    """One sentence for each filter naming a value that is not in the records, with the ones that are."""
    notes = []
    for name, value in state["filters"].items():
        known = [v for v, _ in grounding.values(CLOSED_LISTS[name])] if name in CLOSED_LISTS else []
        if known and any(part not in known for part in value.split(", ")):
            notes.append(f"There is no {name} called \"{value}\". The ones in the records are: {', '.join(known)}.")
    return notes


CONTACT_STATUSES = ["Discussed", "No Response", "Voicemail", "Irrelevant", "Number not in service", "Wrong Number", "Call Back",
                    "On Hold", "Front Desk Message", "NA", "Requested", "YTD", "Yet to Discuss"]
QUOTE_STATUSES = ["Requested", "Received", "Revised", "Shortlisted", "Selected", "Rejected", "Declined to quote"]


def real_statuses(value, subject):
    """The parts of a status filter that are real statuses: quote statuses for quotes ('declined' is 'Declined to quote'), contact
    statuses for everything else. Whatever else the model put there ("Never", "Received" for a lead) is dropped."""
    allowed = QUOTE_STATUSES if subject == "quotes" else CONTACT_STATUSES
    kept = []
    for part in str(value).split(","):
        word = " ".join(part.split()).lower()
        if subject == "quotes" and word in ("declined", "decline", "declined quote"):
            word = "declined to quote"
        match = next((a for a in allowed if a.lower() == word or (a == "Revised" and word.startswith("revised"))), None)
        if match:
            kept.append(part.strip() if match == "Revised" else match)
    return ", ".join(dict.fromkeys(kept))


_THE_ONE = re.compile(r"\bwhich\b(?:\s+\S+){1,4}?\s+(?:has|had|is|was)\b[^.?]{0,60}\b(?:highest|lowest|most|least|largest|smallest|biggest|maximum|minimum|best|worst)\b", re.I)   # "which segment has the highest ..."
_GENERIC_VALUES = {"all", "not specified", "other", "others", "none", "n/a"}


def _named_values(message, key):
    """Stored values of a column (cities, segments) that the message names, longest match first."""
    text = " " + " ".join(re.findall(r"[a-z0-9_&'.-]+", message.lower())) + " "
    found = []
    for value, _ in grounding.values(key):
        words = " ".join(re.findall(r"[a-z0-9&'.-]+", str(value).lower()))
        if len(words) >= 4 and words not in _GENERIC_VALUES and f" {words} " in text:
            found.append(str(value).strip())
    return [v for v in found if not any(v != o and v.lower() in o.lower() for o in found)]


def _signed(existing, text, message):
    """The filter value with a "not " in front when the user wants it LEFT OUT ("exclude Google", "excluding X"),
    joined with the ones already excluded ("exclude Website too")."""
    words = [w for w in _words(text) if w != "not" and len(w) > 2]
    left_out = text.lower().startswith("not ") or bool(
        words and re.search(r"\b" + _EXCLUDE_WORDS + r"\b[^.;]{0,40}?\b" + re.escape(words[0]), message, re.I)
        and text.lower() not in ("yes", "no"))
    if not left_out:
        return text
    values = text[4:] if text.lower().startswith("not ") else text
    if existing.lower().startswith("not "):
        values = ", ".join(dict.fromkeys(existing[4:].split(", ") + values.split(", ")))
    return "not " + values


def _referrers(message):
    """The people named after "referred by": "referred by robin casey, dj and nadia" -> ["robin casey", "dj", "nadia"]."""
    m = re.search(r"\b(?:referred|refered|reffered|reffred)\s+by\s+(.+?)(?=\s+(?:and then|then|by|for|in|with|who|where|but|not|only|type|count|total)\b|[.?;]|$)",
                  message, re.I)
    if not m:
        return []
    if m.group(1).split()[0].lower() in {"in", "the", "this", "that", "it", "each", "every", "all", "a", "an", "my", "our", "them", "with", "and", "then", "type", "count", "total", "number", "for", "wise"}:
        return []   # "add referred by in the report": a column to add, not a person
    names = [" ".join(x.split()) for x in re.split(r",|\band\b|\bor\b", m.group(1)) if x.strip()]
    return [n for n in names if len(n) >= 2 and n.lower() not in _NOT_VALUES][:6]


_LEFT_OUT_PHRASE = re.compile(r"\b(?:exclude|excluding|except(?: for)?|other than|apart from)\s+(.+?)(?:\s+(?:too|also))?[.?!]?\s*$", re.I)
_QUALIFIED_LEADS = re.compile(r"\bqualified\s+(?:[a-z]+\s+){0,2}?(?:leads?|organi[sz]ations?|suppliers?|companies|partners?|records?|contacts?)\b", re.I)


def removing_all(message):
    return bool(_TAKING_OUT.search(message))


def _grouped_by(message):
    """Dimensions the message groups by: "by city", "for each segment", "per manager", "segment wise"."""
    found = []
    for name, stems in DIMENSIONS.items():
        if name in ("date", "status"):
            continue
        alt = "|".join(re.escape(s) for s in stems)
        if re.search(r"(?:by|per|each|every|for each)[ ]+(?:(?:the|type of|main|lead)[ ]+){0,2}(?:" + alt + ")", message, re.I) or                 re.search(r"(?:" + alt + r")[a-z]*[ -]?wise", message, re.I):
            found.append(name)
    return found[:3]


# "i need the site name": the report is fine, only the IDs in it should be names
_NAME_NOT_ID = re.compile(r"\W*(?:(?:no|but|please|pls|i|we|can|could|you|give|show|me|need|want|add|the|with|only|just|their|its)\b\W*)*"
                          r"(?:sites?|projects?)(?:'s)?[ _]names?(?:\W+(?:not|instead of)\b\W*(?:the\W+)?(?:(?:site|project)\W+)?ids?)?"
                          r"(?:\W+(?:please|pls))?\W*", re.I)
_PROJECT_IN_SQL = re.compile(r"site_name|project__name|tabProject|`project", re.I)


def same_report_with_names(state, message):
    """The state for the same report with project names, or None if the message asks for more than that."""
    turns = (state or {}).get("turns")
    if not turns or not _NAME_NOT_ID.fullmatch(message.strip()) or not _PROJECT_IN_SQL.search(turns[-1].get("sql") or ""):
        return None
    s = copy.deepcopy(state)
    limit = re.search(r"LIMIT (\d+)\s*$", turns[-1]["sql"])
    note = ("show each site's NAME (pr.project_name), not its ID; otherwise keep exactly the same columns, figures and order"
            + (f", LIMIT {limit.group(1)}" if limit else ""))
    s["show"] = "; ".join(x for x in (s["show"].split("; show each site's NAME")[0], note) if x)
    s["keep_columns"] = bool(s.get("columns"))
    return s


def said_filters(message):
    """Filters the user spells out ("qualified no", "lead source Google", "only Voicemail calls"). Read from the words,
    so that they are remembered even when the router leaves them out or writes them wrongly."""
    found = {}
    yes_no = {v.lower() for v in re.findall(r"\b(?:only|filter to|excluding|exclude|where|change the)\s+qualified\s+(?:is\s+|to\s+|=\s*)?"
                                           r"(yes|no)\b(?!\.|\s+(?:count|column))", message, re.I)}
    if len(yes_no) == 1 and not _VALUES_WORDS.search(message):
        found["qualified"] = [yes_no.pop().capitalize()]
    sources = [str(v) for v, _ in grounding.values("p.lead_source")]
    named = [v for v in sources if re.search(r"\blead source\s+(?:to\s+|is\s+)?" + re.escape(v) + r"\b", message, re.I)]
    if named:
        found["lead source"] = named
    status = [v for v in CONTACT_STATUSES + QUOTE_STATUSES if re.search(
        r"\b(?:contact status|quote status|call outcome)\s+(?:filter\s+)?(?:to\s+|is\s+)?" + re.escape(v) + r"\b", message, re.I)]
    for noun, allowed in (("calls", CONTACT_STATUSES), ("quotes", QUOTE_STATUSES)):
        either = "|".join(re.escape(v) for v in allowed)
        if re.search(_VALUE_CUE + r"(?:" + either + r")\s+" + noun + r"\b", message, re.I):
            status += [v for v in allowed if re.search(r"\b" + re.escape(v) + r"\s+" + noun + r"\b", message, re.I)]
    if status:
        found["status"] = list(dict.fromkeys(status))
    return found


def listed_groups(message):
    """The groupings of "count of ... by A and B", or [] when any part of it is something else."""
    m = _BY_LIST.search(message)
    parts = [" ".join(x.lower().split()) for x in re.split(r"\band\b", m.group(1))] if m else []
    return list(dict.fromkeys(_GROUP_NAMES[p] for p in parts))[:3] if parts and all(p in _GROUP_NAMES for p in parts) else []


def merge(state, changes, message):
    """The new state after the user's latest message. `changes` is what the router thinks the message changes."""
    named = same_report_with_names(state, message)
    if named:
        return named
    s = copy.deepcopy(state) if state else new_state()
    changes = changes or {}
    message = fix_date_typos(message)
    if _RESET.search(message) or _FRESH_REPORT.search(message) or (
            _FULL_QUESTION.search(message) and not _POINTS_BACK.search(message)):
        s = reset(s)
        message = _FORGET_THAT.sub("", message) or message   # "forget that, ..." is not a request to take a filter out
    ungroup = _UNGROUP.search(message)
    ungrouped = _GROUP_NAMES.get(" ".join(ungroup.group(1).lower().split())) if ungroup else None
    grouped_before = list(s["group_by"])
    removing = bool(_REMOVAL_WORDS.search(_NO_IN_A_VALUE.sub(" ", message)))
    remove = {dimension_of(x) if str(x).lower() not in ("date", "group_by", "show", "metrics") else str(x).lower()
              for x in _list(changes.get("remove"))} if removing else set()

    subject = subject_of(changes.get("subject"), message)
    if not subject and not s["subject"]:   # first question: from the user's words, else the router's (nothing to overwrite)
        subject = next((n for n, stems in SUBJECTS.items() if _mentions(message, stems)), None)
        if not subject and str(changes.get("subject") or "").lower().strip() in SUBJECTS:
            subject = str(changes["subject"]).lower().strip()
    switched = bool(subject and s["subject"] and subject != s["subject"])
    # "now show quotes requested too": one more metric on the same report, not a new report about something else
    additive = bool(switched and _ADD_WORDS.search(message) and not _REPLACE_WORDS.search(message))
    if additive:
        if not s["metrics"]:
            s["metrics"] = [s["subject"]]   # the report so far (calls) stays one of its figures
        subject, switched = None, False
    if switched:
        s["metrics"], s["show"] = [], ""
        for key in SUBJECT_ONLY_FILTERS:
            s["filters"].pop(key, None)
        if subject not in DATED_SUBJECTS:
            s["date"] = None
    s["subject"] = subject or s["subject"]
    if switched:
        s.pop("company_status", None)
    if _CONTACT_STATUS.search(message):
        s["company_status"] = True
    said_terms = f"{message} {team_terms(message)}"
    if _list(changes.get("metrics")) and (switched or not s["metrics"] or _mentions(said_terms, [w[:5] for m in _list(changes["metrics"])
                                                                                             for w in _words(m)])):
        new_metrics = _list(changes["metrics"])[:6]
        if s["metrics"] and not switched and _ADD_WORDS.search(message) and not _REPLACE_WORDS.search(message):
            new_metrics = list(dict.fromkeys(s["metrics"] + new_metrics))[:6]   # "also ...", "... too": keep the metrics already there
        s["metrics"] = new_metrics

    grouping = [d for d in dict.fromkeys(dimension_of(g) for g in _list(changes.get("group_by")))
                if _mentions(message, DIMENSIONS.get(d, [w[:5] for w in _words(d)]))]
    if grouping:
        if s["group_by"] and _ADD_WORDS.search(message) and not _REPLACE_WORDS.search(message):   # "also add X": keep what is there
            grouping = list(dict.fromkeys(s["group_by"] + grouping))
        if grouping != s["group_by"]:
            s["show"] = ""
        s["group_by"] = grouping[:3]
    if not grouping and not s["group_by"]:   # "count of leads by type of main segment": the words say what the rows are grouped by
        s["group_by"] = _grouped_by(message)
    added = []
    plus = _ADD_WORDS.search(message)
    if plus and s["group_by"] and not _REPLACE_WORDS.search(message):   # "also add referred by": one more grouping, whatever the router wrote
        added = [d for d in DIMENSIONS if d not in ("date", "status") and d not in s["group_by"]
                 and _mentions(message[plus.end():], DIMENSIONS[d])]
        s["group_by"] = (s["group_by"] + added)[:3]
    s["group_by"] = listed_groups(message) or s["group_by"]
    one_more = _ONE_MORE.search(message)
    if one_more and s["group_by"] and one_more.group(1).lower() not in s["group_by"]:
        s["group_by"] = (s["group_by"] + [one_more.group(1).lower()])[:3]
    values = said_filters(message)
    if values and not _GROUPING_WORDS.search(message):   # "also include Cleaning segment": one more value, not a grouping
        s["group_by"] = [g for g in s["group_by"] if g in grouped_before or g not in values]
        added = [d for d in added if d in s["group_by"]]
    if not _GROUPING_WORDS.search(message) and _named_values(message, "p.type_of_main_segment1") and "segment" not in grouped_before:
        s["group_by"] = [g for g in s["group_by"] if g != "segment"]
        added = [d for d in added if d != "segment"]
    if ungrouped:
        s["group_by"] = [g for g in grouped_before if g != ungrouped]
    if re.search(r"diversif", message, re.I):   # "contact status diversified": the statuses are columns, not a grouping of the rows
        s["group_by"] = [g for g in s["group_by"] if g != "status"]
    if "group_by" in remove or _CLEAR_GROUP.search(message):
        s["group_by"] = []
    if wants_listing(message):   # a list has one row per record: earlier grouping and report wording no longer apply
        s["group_by"], s["metrics"], s["show"] = [], _list(changes.get("metrics"))[:6], ""

    filters = changes.get("filters") if isinstance(changes.get("filters"), dict) else {}
    touched = set()   # filters the router set in this message
    for key, value in filters.items():
        key = str(key).lower().replace("_", " ").replace("referal", "referral")
        if key.split()[:1] == ["referral"]:   # "referral eo", "referral" -> the referral type column
            key = "referral type"
        name = dimension_of(key) if dimension_of(key) in DIMENSIONS else " ".join(key.split())
        if name == "account manager" and "referred by" in s["filters"] and _REPLACE_WORDS.search(message) \
                and not _mentions(message, DIMENSIONS["account manager"]):
            name = "referred by"   # "now for dj instead" after "referred by robin": the new person takes the place of the referrer
        if name == "lead source" and _mentions(message, DIMENSIONS["referred by"]) and \
                not all(real_value("lead source", part) for part in ", ".join(_list(value)).split(", ")):
            name = "referred by"   # "referred by robin casey": a person, not one of the lead sources
        if value in (None, "", []):
            if removing:
                s["filters"].pop(name, None)
            continue
        text = ", ".join(_list(value))
        if name == "date" or text.lower().strip(" :") in _NOT_VALUES or re.fullmatch(r"(?:top|bottom|first|last)?\s*\d+|(?:top|bottom|first|last)\s+\d+", text.lower().strip()):
            continue   # "manager wise": 'wise' is not a person; a date condition is handled by the date logic
        # the value (or the name of a yes/no style filter) has to come from the user, not from the model's imagination
        said = set(_words(message))
        if "eo" in said:
            said |= {"event", "organiser", "organisers"}
        if s["turns"] and _REFERS.search(message):   # "the top one": a value shown in the last result counts as said
            said |= set(_words(s["turns"][-1]["result"]))
        if said & set(_words(text)) or (text.lower() in ("yes", "no", "1", "0") and said & set(_words(name))):
            touched.add(name)
            s["filters"][name] = _signed(s["filters"].get(name, ""), text, message)[:120]
    for name in remove:
        s["filters"].pop(name, None)
    for name, value in list(s["filters"].items()):   # "dialled" says that calls are wanted, it is not a value to filter by
        if _words(value) and set(_words(value)) <= _CALL_WORDS:
            del s["filters"][name]
    if "referred by" not in touched and not removing:
        who = _referrers(message)
        if who:
            s["filters"]["referred by"] = ", ".join(who)
    if _TAKING_OUT.search(message) and not ungroup:   # "forget the qualified one", "remove the city filter", "remove Lakeside"
        for name, value in list(s["filters"].items()):
            for word in {w for w in _words(name) + _words(value) if len(w) > 3 and w != "filter"}:
                if re.search(_TAKING_OUT.pattern + r"[ ,]+(?:[a-z]+[ ,]+){0,3}?" + re.escape(word) + r"\b", message, re.I):
                    del s["filters"][name]
                    break
    if not removing:   # the city / segment the message names must be remembered, whatever the router wrote
        for dim, key in (("city", "p.city"), ("segment", "p.type_of_main_segment1")):
            others = " ".join(v.lower() for k, v in s["filters"].items() if k != dim)   # "event organisers" is already the referral type
            named = [v for v in _named_values(message, key) if v.lower().strip() not in others]
            if named and dim not in touched:
                joined = ", ".join(named[:5])
                old_value = s["filters"].get(dim, "")
                s["filters"][dim] = (", ".join(dict.fromkeys(old_value.split(", ") + named[:5])) if old_value and _ADD_WORDS.search(message)
                                     else joined)[:120]
    for name in list(set(s["filters"]) & set(CLOSED_LISTS)):   # "referral type Test_Agents1" written as a lead source: move it
        body = s["filters"][name][4:] if s["filters"][name].lower().startswith("not ") else s["filters"][name]
        parts = body.split(", ")
        if not all(real_value(name, part) for part in parts):
            for other in CLOSED_LISTS:
                if other != name and other not in s["filters"] and all(real_value(other, part) for part in parts):
                    s["filters"][other] = s["filters"].pop(name)
                    break
    left = _LEFT_OUT_PHRASE.search(message)
    if left and not removing_all(message):   # "exclude Google", "exclude Website too": the closed lists know what these are
        parts = [x.strip() for x in re.split(r",|\band\b|\bor\b", left.group(1)) if x.strip()]
        for name in CLOSED_LISTS:
            real = [real_value(name, part) for part in parts]
            if parts and all(real):
                s["filters"][name] = _signed(s["filters"].get(name, ""), ", ".join(real), message)
                break
    if "qualified" not in touched and not removing and _QUALIFIED_LEADS.search(message) and not _NOT_QUALIFIED.search(message) \
            and not _VALUES_WORDS.search(message) and not _QUALIFIED_AS_COLUMN.search(message):   # "by qualified and lead source"
        s["filters"]["qualified"] = "Yes"   # "list qualified cleaning leads": it stays for the follow-ups
    elif _QUALIFIED_AS_COLUMN.search(message) and "qualified" in touched and "qualified" not in said_filters(message):
        was = (state or {}).get("filters", {}).get("qualified")
        s["filters"].pop("qualified", None)
        if was and "qualified" in grouped_before + list((state or {}).get("filters", {})):
            s["filters"]["qualified"] = was
    if not _TAKING_OUT.search(message):
        for name, said in said_filters(message).items():
            old_value = (state or {}).get("filters", {}).get(name, "") if name in s["filters"] else ""
            if old_value and _ADD_WORDS.search(message) and not _REPLACE_WORDS.search(message) and not old_value.startswith("not "):
                said = list(dict.fromkeys(old_value.split(", ") + said))
            s["filters"][name] = _signed(s["filters"].get(name, ""), ", ".join(said), message)[:120]
    for name in list(s["filters"]):   # the router's own "requested: yes" beside status Requested says the same thing, wrongly
        if "status" in s["filters"] and name.lower() in {v.lower() for v in QUOTE_STATUSES + CONTACT_STATUSES}:
            del s["filters"][name]
    for name in set(s["filters"]) & set(CLOSED_LISTS):
        value = s["filters"][name]
        sign = "not " if value.lower().startswith("not ") else ""
        s["filters"][name] = sign + ", ".join(real_value(name, part) or part for part in value[len(sign):].split(", "))
    if "status" in s["filters"]:   # "received quote", "never called" are not statuses of the lead: only real ones stay
        value = s["filters"]["status"]
        sign = "not " if value.lower().startswith("not ") else ""
        kept = real_statuses(value[len(sign):], s["subject"])
        if kept:
            s["filters"]["status"] = sign + kept
        else:
            del s["filters"]["status"]

    if _list(changes.get("show")):
        show = " ".join(_list(changes["show"]))[:300]
        if not any(_mentions(show, DIMENSIONS[d]) for d in added):   # a column that became a grouping is not also a layout note
            s["show"] = show
    if "show" in remove:
        s["show"] = ""

    if _VALUES_WORDS.search(message) and re.search(r"\bqualified\b", message, re.I):
        s["group_by"] = [g for g in s["group_by"] if g != "qualified"]
        s["filters"].pop("qualified", None)
        if not s["group_by"] and "segment" in s["filters"]:   # the rows are the segment asked about: Segment | Total | Yes | No
            s["group_by"] = ["segment"]
        s["show"] = "; ".join(x for x in (s["show"].replace(QUALIFIED_COLUMNS, "").strip("; "), QUALIFIED_COLUMNS) if x)

    said_date = date_in_message(message)
    router_date = changes.get("date") if _DATE_WORDS.search(message) else None
    if said_date == "all" or (not said_date and ("date" in remove or (removing and str(router_date).lower() == "all"))):
        s["date"] = None
    elif said_date or router_date:
        s["date"] = resolve_date(said_date or router_date) or resolve_date(router_date) or s["date"]
    s["metrics"] = list(dict.fromkeys(team_terms(m) for m in s["metrics"]))
    s["show"] = team_terms(s["show"])
    # "add contact status" / "add quote status" on a grouped report: the statuses are columns, not one more grouping. This is
    # last, so that the router's own wording cannot undo it, and the columns stay for the follow-ups that change nothing else
    before = "" if switched else (state or {}).get("show", "")
    wanted = status_columns(before, message)
    asked_now = wanted != status_columns(before, "")
    if wanted and "show" not in remove and not wants_listing(message) and any("status" not in g for g in s["group_by"]) \
            and (asked_now or status_columns(before, "") == wanted):
        s["group_by"] = [g for g in s["group_by"] if "status" not in g]
        s["show"] = ", ".join(wanted)
    same = state and state.get("columns") and (state.get("subject"), sorted(state.get("metrics") or []), state.get("group_by")) == \
        (s["subject"], sorted(s["metrics"]), s["group_by"])
    s["keep_columns"] = bool(same)
    if not same:
        s["columns"], s["sql_columns"], s["hide"], s["order"], s["sort"] = [], [], [], [], []
    return s


def _period(d):
    if not d:
        return "all dates"
    return d["from"] if d["from"] == d["to"] else f"{d['from']} to {d['to']}"


def render(state):
    """The complete standalone question, written from the state."""
    metrics = state["metrics"]
    what = (", ".join(metrics[:-1]) + " and " + metrics[-1] if len(metrics) > 1 else "".join(metrics)) \
        or state["subject"] or "records"
    if state["subject"] and state["subject"].rstrip("s") not in what.lower():
        what += f" ({state['subject']})"
    text = f"Show {what} for {_period(state['date'])}"
    if state["date"] and state["date"]["label"] not in (state["date"]["from"],):
        text += f" ({state['date']['label']})"
    picked = state.get("fields") or []
    groups, extra = list(state["group_by"]) + [f["label"].lower() for f in picked if f["kind"] == "group"], state["show"]
    if _ORG_NAME.fullmatch(extra.strip()):   # "add the organization name" is part of the layout, not a loose remark
        if groups and not any("organi" in g or "company" in g for g in groups):
            groups.append("organization name")
        extra = "" if groups else "include the organization name"
    if groups:
        text += ", grouped by " + " and ".join(groups)
    if any(f["kind"] == "detail" for f in picked):
        text += ", with the columns " + " and ".join(f["label"] for f in picked if f["kind"] == "detail")
    if state["filters"]:
        text += ", only where " + " and ".join(f"{k} is {v}" for k, v in state["filters"].items())
    if any("onboarding score" in m for m in metrics):
        text += ". The onboarding score is each organization's own total score"
    return text + (f". Also: {extra}" if extra else "")


def footer(state):
    """One line under the answer, so the user sees which filters were applied."""
    parts = [state["subject"] or "records", _period(state["date"])]
    picked = state.get("fields") or []
    by = list(state["group_by"]) + [f["label"] for f in picked if f["kind"] == "group"]
    if by:
        parts.append("by " + ", ".join(by))
    if any(f["kind"] == "detail" for f in picked):
        parts.append("columns: " + ", ".join(f["label"] for f in picked if f["kind"] == "detail"))
    parts += [f"{k}: {v}" for k, v in state["filters"].items()]
    shown = json.dumps({k: v for k, v in state.items() if k not in ("turns", "pending", "choices", "picked", "sections")})
    parts += [AMBIGUOUS[k]["label"][v] for k, v in state.get("choices", {}).items()
              if k in AMBIGUOUS and v in AMBIGUOUS[k]["label"] and AMBIGUOUS[k]["mentions"].search(shown)]   # only if it matters here
    return "Showing: " + " · ".join(parts)


_VALUES_WORDS = re.compile(r"\b(yes (?:or|and|/) no|all the values|all values|each value|every value|values as columns|as columns|"
                           r"(?:split|broken?) (?:by|into|down))\b", re.I)
VALUES_AS_COLUMNS = (
    "- VALUES AS COLUMNS: the user wants the values of a field shown as columns (\"qualified yes or no\", \"quote status all the "
    "values\"). Do NOT GROUP BY that field. First column: the group (for example Type of Main Segment). Second column: the total, "
    "named `Total Orgs` = COUNT(DISTINCT p.name). Then ONE column per allowed value of each such field, taken from the allowed "
    "values in the schema (skip 'Select an Option' and the values that never occur; never join values with LIKE: 'Revised – V1', "
    "'Revised – V2' ... stay separate). Name each column `<Field> / <Value>`, for example `Qualified / Yes`, `Quote Status / Received`. "
    "Fields of the main table: ALWAYS COUNT(DISTINCT CASE WHEN p.qualified = 'Yes' THEN p.name END), never SUM(p.qualified = 'Yes'): "
    "the quote join repeats each organization once per quote, so SUM would count it many times. Quote rows (child table): "
    "SUM(c.status = 'Received'). Keep the fields in the order the user named them.\n")


QUALIFIED_COLUMNS = "qualified yes / no as columns"   # kept in the state, so that Edit report does not lose them
STATUS_COLUMNS = "contact status as columns"
QUOTE_COLUMNS = "quote status as columns"
_ADDING = re.compile(r"\b(?:add|also|include)\b([^.?!]*)", re.I)


def status_columns(old_show, message):
    """Which statuses the report shows as columns, after "add contact status" / "add quote status"."""
    said = " ".join(_ADDING.findall(message))
    return [col for word, col in (("contact", STATUS_COLUMNS), ("quote", QUOTE_COLUMNS))
            if col in (old_show or "") or re.search(word + r"[ -]?status", said, re.I)]


_COLUMN_CHANGE = re.compile(r"\b(?:add|also|too|remove|drop|hide|without|instead|include|columns?|fields?)\b", re.I)


def sql_instructions(state, message):
    current = {k: v for k, v in state.items() if k not in ("turns", "pending", "choices", "picked", "sections", "fields", "columns", "sql_columns", "hide", "order", "sort", "keep_columns")}
    when =(f"filter the date column of what is counted (calls: m.modified_date; quotes requested: c.quote_requested_date; quotes "
            f"received: c.quote_received_date) using exactly these quoted dates: from '{state['date']['from']}' to "
            f"'{state['date']['to']}' inclusive. Do not use CURDATE.") if state["date"] else \
        "the user wants ALL DATES: no date condition of any kind and no CURDATE."
    return (f"CONVERSATION STATE - the filters in force. Apply every one of them and add no others:\n{json.dumps(current)}\n"
            f"- Date: {when}\n"
            + (f"- GROUP BY: {', '.join(state['group_by'])}.\n" if state["group_by"] else "")
            + "".join(f"- CHOSEN BY THE USER: {name} is exactly {', '.join(repr(v) for v in chosen(state, name))}. Use = or IN with "
                      "these exact spellings, never LIKE.\n" for name in state.get("picked", {}) if chosen(state, name))
            + ("- \"account manager\" means the caller m.modified_by1 when calls are counted, otherwise "
               "p.account_manager. Use the `tabAccount Manager` child table only if the user names the "
               "account table.\n" if "account manager" in state["group_by"] + list(state["filters"]) else "")
            + "".join(f"- {AMBIGUOUS[k]['instruction'][v]}\n" for k, v in state.get("choices", {}).items()
                      if k in AMBIGUOUS and v in AMBIGUOUS[k]["instruction"]
                      and AMBIGUOUS[k]["mentions"].search(f"{message} {json.dumps(current)}"))
            + ("- \"diversified\" next to contact status means the BUSINESS RULE 'status pivot report': the statuses as columns "
               "(Discussed, NR & VM, NIS, YTD, Other, plus the total) for each group. It is not a distinct count.\n"
               if re.search(r"diversif", message, re.I) else "")
            + ("- CONTACT STATUS AS COLUMNS: one row per group; never GROUP BY a status. After the total add the columns "
               "`Discussed`, `NR & VM`, `NIS`, `Other`. "
               + ("They are the outcome of EACH CALL: use m.new_value only, never p.contact_status.\n" if state["subject"] == "calls"
                  else "Use p.contact_status as in the status pivot report, with `YTD`.\n")
               if STATUS_COLUMNS in state["show"] else "")
            + ("- QUOTE STATUS AS COLUMNS: keep every column the report already has, and add one column per quote status: `Requested`, "
               "`Received`, `Revised`, `Shortlisted`, `Selected`, `Rejected`, `Declined to quote`. LEFT JOIN `tabQuote Record` c "
               "on the organization and count with COUNT(DISTINCT CASE WHEN c.status = ... THEN c.name END); revised statuses with "
               "LIKE 'Revised%'. With a date, count only quotes whose quote_requested_date or quote_received_date is in it. Count every "
               "other figure with COUNT(DISTINCT CASE WHEN ... THEN m.name / p.name END), never SUM, as the quote join repeats rows.\n"
               if QUOTE_COLUMNS in state["show"] else "")
            + (f"- STATUS: a status or outcome in this report is {_OWN_STATUS[state['subject']]}, never p.contact_status.\n"
               if uses_company_status(state, message) else "")
            + _field_lines(state)
            + ("- KEEP THE SAME COLUMNS as the report before, with the same names and in the same order: "
               + ", ".join(f"`{c}`" for c in state["sql_columns"]) + ". Only the rows change (the filters). Do not drop or rename a column.\n"
               if state.get("keep_columns") and state.get("sql_columns") and not _COLUMN_CHANGE.search(message) else "")
            + ("- NEVER CALLED: leads with no call at all = NOT EXISTS (SELECT 1 FROM `tabCall Status Partner Directory Mod Tracker` m "
               "WHERE m.parent = p.name AND m.parentfield = 'call_status_mod_tracker'). Do not use a status or last_called_date for it.\n"
               if re.search(r"\b(never|not|no|without|haven'?t|hasn'?t)\b.{0,15}\bcall(?:ed|s)?\b", message, re.I) else "")
            + ("- Quote status values are exactly: 'Requested', 'Received', 'Revised – V1' ... 'Revised – V8', 'Shortlisted', 'Selected', "
               "'Rejected', 'Declined to quote' ('declined' means 'Declined to quote'). A phrase like \"selected quotes\" needs c.status = 'Selected'.\n"
               if re.search(r"\bquotes?\b|declin|reject|shortlist", message, re.I) else "")
            + ("- EXCLUDE (the user does NOT want these): " + "; ".join(f"{n} = {v}" for n, v in excluded_filters(state, message))
               + ". Keep every other row, including rows with no value: (col IS NULL OR col = '' OR col <> 'x').\n"
               if excluded_filters(state, message) else "")
            + ("- The user's own date condition in words: apply it to the date column it is about. \"older than N days\" = the "
               "column is strictly before today minus N days (column < that date); \"in the next N days\" = column BETWEEN today AND "
               "today plus N days. Do not drop it and do not count rows that merely have a date.\n"
               if _OWN_DATE.search(message) else "")
            + ("- \"segment\" / \"type of main segment\" means the main table's p.type_of_main_segment1. Do not use the `tabDeals in Segment Child Table` "
               "unless the user says \"deals in\".\n"
               if ("segment" in state["group_by"] or "segment" in state["filters"]) and not re.search(r"deals? in", message, re.I) else "")
            + ("- GROUPS WITH NO QUOTES: a segment / city / manager \"with no quotes at all\" means the WHOLE group has zero quotes. LEFT JOIN "
               "the quote table, GROUP BY the group column and use HAVING COUNT(c.name) = 0. Do not use WHERE c.parent IS NULL: that "
               "keeps every group that has even one lead without a quote.\n"
               if re.search(r"\b(?:no|zero|without(?: any)?)\s+quotes?\b", message, re.I) and re.search(r"\b(?:segments?|cit(?:y|ies)|managers?|sources?)\b", message, re.I) else "")
            + ("- HOW MANY ... THAT HAVE MORE / FEWER THAN N ...: the answer is ONE number, not a list. Join, GROUP BY the thing counted, "
               "filter with HAVING, and return the number of groups with a window count: SELECT COUNT(*) OVER () AS `Leads` FROM ... "
               "GROUP BY p.name HAVING COUNT(c.name) > N LIMIT 1. Subqueries, FROM (SELECT ...), UNION and SUM over a window are "
               "refused.\n"
               if re.search(r"\bhow many\b", message, re.I) and re.search(r"\b(?:more|fewer|less|greater|at least|at most|exactly|over|under)\b[^.]{0,12}\b\d+", message, re.I) else "")
            + ("- THE ONE: the user asks which single one is highest / lowest / most / least. ORDER BY that figure and LIMIT 1 (only "
               "that row).\n" if _THE_ONE.search(message) else "")
            + ("- MONTH WISE / PER MONTH / MONTHLY: group by the month of the date column, "
               "DATE_FORMAT(<date column>, '%Y-%m') AS `Month`, one row per month (not per day).\n"
               if re.search(r"month[ -]?wise|per month|by month|monthly|each month", message, re.I) else "")
            + ("- SITE NAME = the name of the project a quote is for: JOIN `tabProject` pr ON pr.name = c.site_name "
               "(c = `tabQuote Record`) and show pr.project_name; c.site_name itself is only an ID. Group or list by the "
               "name, and by organization only if the user asks for organization names too.\n"
               if re.search(r"sites?[ ]+names?", message, re.I) else "")
            + (VALUES_AS_COLUMNS if _VALUES_WORDS.search(message) or QUALIFIED_COLUMNS in state["show"] else "")
            + ("- Each entry of \"filters\" must appear as a condition.\n" if state["filters"] else "")
            + ("- The user wants a LIST: one row per record with its name and the details asked for. Do not combine records "
               "into one row (no GROUP_CONCAT) and do not total them.\n" if wants_listing(message) else "")
            + f"The user's latest message (for wording and layout only; it never removes a filter): {message}")


def _dates_in(tree):
    """Date literals used in conditions, after working out DATE_SUB / DATE_ADD on a literal date."""
    for node in list(tree.find_all(exp.DateSub, exp.DateAdd))[::-1]:
        base, amount = node.this, node.expression
        unit = node.args.get("unit")
        if isinstance(amount, exp.Interval):
            amount, unit = amount.this, amount.args.get("unit")
        unit = unit.name.upper() if unit is not None else "DAY"
        if isinstance(base, exp.Literal) and isinstance(amount, exp.Literal) and unit in ("DAY", "WEEK"):
            days = int(amount.this) * (7 if unit == "WEEK" else 1)
            value = date.fromisoformat(base.this[:10]) + timedelta(-days if isinstance(node, exp.DateSub) else days)
            node.replace(exp.Literal.string(value.isoformat()))
    conditions = [tree.args.get("where"), tree.args.get("having")] + [j.args.get("on") for j in tree.find_all(exp.Join)]
    conditions += [n.this for n in tree.find_all(exp.If)] + [n.this for n in tree.find_all(exp.Sum)]
    return {l.this[:10] for c in conditions if c is not None for l in c.find_all(exp.Literal)
            if l.is_string and re.match(r"\d{4}-\d{2}-\d{2}", l.this)}


def _unrestricted_totals(tree):
    """Counts/sums the date does not reach: the WHERE has no date and the aggregate has none of its own."""
    dated = lambda node: node is not None and any(re.match(r"\d{4}-\d{2}-\d{2}", l.this) for l in node.find_all(exp.Literal) if l.is_string)
    if dated(tree.args.get("where")) or any(dated(j.args.get("on")) for j in tree.find_all(exp.Join)):
        return []
    return [a.sql(dialect="mysql") for item in tree.expressions for a in item.find_all(exp.Count, exp.Sum, exp.Avg) if not dated(a)]


def _group_names(tree):
    """The column names in GROUP BY (a number or a select alias leads to the columns behind it)."""
    group, columns = tree.args.get("group"), set()
    for g in (group.expressions if group else []):
        if isinstance(g, exp.Literal) and not g.is_string and 0 < int(g.this) <= len(tree.expressions):
            g = tree.expressions[int(g.this) - 1]
        names = {c.name for c in g.find_all(exp.Column)}
        for item in tree.expressions:
            if isinstance(item, exp.Alias) and item.alias in names:
                names |= {c.name for c in item.this.find_all(exp.Column)}
        columns |= names
    return columns


def _field_lines(state):
    """Prompt lines for the columns the user picked on the page."""
    picked = state.get("fields") or []
    if not picked:
        return ""
    ref = lambda f: f"{'p' if f['table'] == config.TABLE else 'pr'}.{f['column']} ('{f['label']}')"
    group, detail = [ref(f) for f in picked if f["kind"] == "group"], [ref(f) for f in picked if f["kind"] == "detail"]
    return ("- The user picked EXACT columns for this report: use them exactly as written.\n"
            + (f"  Group by each of these (together with any other grouping): {', '.join(group)}.\n" if group else "")
            + (f"  Also show these as plain columns (add them to GROUP BY if the query is grouped): {', '.join(detail)}.\n" if detail else "")
            + ("  `tabProject` columns (pr.) come from JOIN `tabProject` pr ON pr.name = p.project.\n"
               if any(f["table"] != config.TABLE for f in picked) else ""))


# the user's own condition on a date column ("older than 30 days", "in the next 7 days"): not the period of the report
_OWN_DATE = re.compile(r"\b(?:older|more|less|fewer|greater|within|over|under|before|after|since)\b.{0,20}?\b\d+\s*(?:day|week|month|year)s?\b|"
                       r"\b\d+\s*(?:day|week|month|year)s?\s+(?:ago|old)\b|\b(?:in\s+)?the\s+next\s+\d+\s*(?:day|week|month|year)s?\b", re.I)
_QUOTE_STATUS_WORD = re.compile(r"\b(selected|shortlisted|rejected|declined|requested)\s+quotes?\b", re.I)
_NOT_QUALIFIED = re.compile(r"\b(?:not|un|non|isn'?t|aren'?t)[ -]?qualified|unqualified", re.I)


_EXCLUDE_WORDS = r"(?:excluding|exclude|excludes|except(?: for)?|other than|apart from|besides|without|but not|minus|not)"
_DATE_EVIDENCE = re.compile(r"curdate|current_date|now\(|interval|date_sub|date_add", re.I)


def excluded_filters(state, message):
    """(filter name, value) the user wants LEFT OUT: "excluding referral type X", "not referred by Y"."""
    out = []
    for name, value in state["filters"].items():
        if value.lower().startswith("not "):
            out += [(name, part) for part in value[4:].split(", ")]
            continue
        for part in value.split(", "):
            words = [w for w in _words(part) if len(w) > 2]
            if words and re.search(r"\b" + _EXCLUDE_WORDS + r"\b[^.;]{0,40}?\b" + re.escape(words[0]), message, re.I):
                out.append((name, part))
    return out


_OWN_STATUS = {"calls": "the outcome of EACH CALL (m.new_value)", "quotes": "the status of EACH QUOTE (c.status)"}


_CONTACT_STATUS = re.compile(r"contact[ _-]?status", re.I)


def uses_company_status(state, message):
    """True when a status in a calls / quotes report must be the call's outcome / the quote's status: nobody asked for
    "contact status"."""
    return (state.get("subject") in ("calls", "quotes") and ("status" in state["filters"] or "status" in state["group_by"])
            and not state.get("company_status") and not _CONTACT_STATUS.search(message)
            and not any(f["column"] == "contact_status" for f in state.get("fields") or []))


def check_sql(state, sql, grouping=True, message=""):
    """Raises SQLRejected if the query does not apply the state (the message goes back to the model for another try)."""
    tree = sqlglot.parse_one(sql, read="mysql")
    dates, wanted = _dates_in(tree), state["date"]
    low = sql.lower()
    show = state.get("show", "") if grouping else ""
    if STATUS_COLUMNS in show:
        if "`discussed`" not in low:
            raise sql_guard.SQLRejected("the contact status columns are missing: add `Discussed`, `NR & VM`, `NIS`, `Other`")
        if not any(isinstance(item.unalias(), exp.Count) and not item.find(exp.Case, exp.If) for item in tree.expressions):
            raise sql_guard.SQLRejected("the total column is missing: keep COUNT(*) (or COUNT(DISTINCT ...)) before the status columns")
        if state["subject"] == "calls" and "contact_status" in low:
            raise sql_guard.SQLRejected("in a calls report the statuses are the outcome of each call: use m.new_value, not contact_status")
    if uses_company_status(state, message) and "contact_status" in low:
        raise sql_guard.SQLRejected(f"in a {state['subject']} report \"status\" means {_OWN_STATUS[state['subject']]}: filter and group "
                                    "by that, never p.contact_status")
    if QUOTE_COLUMNS in show and "tabquote record" not in low:
        raise sql_guard.SQLRejected("the quote status columns are missing: LEFT JOIN `tabQuote Record` and count by c.status")
    literals = {x.this.lower() for x in tree.find_all(exp.Literal) if x.is_string}
    for name in state.get("picked", {}) if grouping else ():   # a sectioned report filters by its placeholder instead
        missing = [v for v in chosen(state, name) if v.lower() not in literals]
        if missing:
            raise sql_guard.SQLRejected(f"the user chose {name} = {missing}: compare with exactly these values (= or IN, not LIKE)")
    word = _QUOTE_STATUS_WORD.search(message)
    if word and word.group(1).lower() not in low:
        raise sql_guard.SQLRejected(f"the user asked for {word.group(1).lower()} quotes: filter the quote status "
                                    f"(c.status = '{'Declined to quote' if word.group(1).lower() == 'declined' else word.group(1).capitalize()}')")
    if re.search(r"\bqualified\b", message, re.I) and not _NOT_QUALIFIED.search(message) and not _TAKING_OUT.search(message) \
            and "qualified" not in low:
        raise sql_guard.SQLRejected("the user asked about qualified leads: use the column qualified (p.qualified = 'Yes')")
    mains = {x.alias_or_name for x in tree.find_all(exp.Table) if x.name == config.TABLE}
    if any(c.name == "status" and (c.table in mains or (not c.table and len(mains) == 1)) for c in tree.find_all(exp.Column)):
        raise sql_guard.SQLRejected("the main table's `status` is not the contact status: use p.contact_status "
                                    "(a quote's status is c.status of the quote table)")
    if re.search(r"sites?[ ]+names?", message, re.I) and "site_name" not in low:
        raise sql_guard.SQLRejected("a site name comes from the quote: JOIN `tabProject` pr ON pr.name = c.site_name "
                                    "(c = `tabQuote Record`) and select pr.project_name")
    if not wanted and dates and not _OWN_DATE.search(message):
        raise sql_guard.SQLRejected(f"the user wants all dates: remove the date condition(s) {sorted(dates)}")
    if wanted:
        start, end = wanted["from"], wanted["to"]
        after = (date.fromisoformat(end) + timedelta(1)).isoformat()
        if start not in dates or (start != end and not dates & {end, after}) or dates - {start, end, after}:
            raise sql_guard.SQLRejected(f"the date condition must use '{start}' to '{end}' and no other dates (found {sorted(dates)})")
        loose = _unrestricted_totals(tree)
        if loose:
            raise sql_guard.SQLRejected(f"these totals include all dates: {loose}. Put the date condition in WHERE")
    picked = state.get("fields") or []
    if picked:   # the columns the user picked on the page must really be in the query (and in GROUP BY for a grouping)
        tables = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
        only = next(iter(tables.values())) if len(tables) == 1 else None
        used = {(tables.get(c.table) or only, c.name) for c in tree.find_all(exp.Column)}
        for f in picked:
            if (f["table"], f["column"]) not in used:
                raise sql_guard.SQLRejected(f"the user picked the column {f['label']} ({f['column']} of {f['table']}): it must be in the query")
            if grouping and f["kind"] == "group" and f["column"] not in _group_names(tree):
                raise sql_guard.SQLRejected(f"the user picked {f['label']} ({f['column']}) as a grouping: it must be in GROUP BY")
    if grouping and state["group_by"]:
        group = tree.args.get("group")
        columns = _group_names(tree)
        if not group:
            raise sql_guard.SQLRejected("GROUP BY is required: " + ", ".join(state["group_by"]))
        for dimension in state["group_by"]:
            if dimension in GROUP_COLUMNS and not columns & GROUP_COLUMNS[dimension]:
                raise sql_guard.SQLRejected(f"GROUP BY must include the {dimension} column "
                                            f"(one of {sorted(GROUP_COLUMNS[dimension])})")
    if state.get("choices", {}).get("project") == "own" and any(c.name == "site_name" for c in tree.find_all(exp.Column)):
        raise sql_guard.SQLRejected("the user chose the Project field on the company's own record (p.project): do not use the "
                                    "quote table's site_name")
    if state.get("choices", {}).get("project") == "quotes":
        main = {t.alias_or_name for t in tree.find_all(exp.Table) if t.name == config.TABLE}
        if any(c.name == "project" and c.table in main for c in tree.find_all(exp.Column)):
            raise sql_guard.SQLRejected("the user chose the projects in the quote list: do not use the main table's project column")
    conditions = [tree.args.get("where"), tree.args.get("having")] + [j.args.get("on") for j in tree.find_all(exp.Join)]
    conditions += [n.this for n in tree.find_all(exp.If)]
    text = " ".join(c.sql().lower() for c in conditions if c is not None)
    split = {c.name for e in tree.find_all(exp.EQ) if any(x.this == "__SPLIT__" for x in e.find_all(exp.Literal))
             for c in e.find_all(exp.Column)}
    for name, value in state["filters"].items():
        if split & GROUP_COLUMNS.get(name, set()):
            continue   # separate tables: the placeholder is this filter, each table gets its own value
        words = [w for w in _words(value) if w not in ("not", "and", "or")]
        blank = {"ytd", "yet", "blank", "empty", "none", "unassigned", "specified", "yes", "no", "1", "0"}
        if words and not set(words) & blank and not any(w in text for w in words):
            raise sql_guard.SQLRejected(f"the filter {name} = {value!r} is missing from the query")
        if name in ("city", "segment", "lead source") and ", " in value:
            body = value[4:] if value.lower().startswith("not ") else value
            lost = [part for part in body.split(", ") if _words(part) and _words(part)[0] not in text]
            if lost:
                raise sql_guard.SQLRejected(f"the filter {name} = {value!r}: {', '.join(lost)} is missing from the query")
    if re.search(r"\bhow many\b", message, re.I) and re.search(r"\b(?:more|fewer|less|greater|at least|at most|exactly|over|under)\b[^.]{0,12}\b\d+", message, re.I) \
            and tree.args.get("group") and tree.args.get("having") and not state["group_by"] and not list(tree.find_all(exp.Window)):
        raise sql_guard.SQLRejected("\"how many\" asks for ONE number: keep GROUP BY ... HAVING and return SELECT COUNT(*) OVER () "
                                    "AS `n` ... LIMIT 1 (the number of groups), instead of listing the groups")
    if _THE_ONE.search(message) \
            and not tree.args.get("limit") and (tree.args.get("group") or tree.args.get("order")):
        raise sql_guard.SQLRejected("the user asks which ONE is highest / lowest: ORDER BY it and add LIMIT 1")
    left_out = excluded_filters(state, message)
    if left_out and not re.search(r"<>|!=|\bnot\b", text):
        raise sql_guard.SQLRejected("the user wants these LEFT OUT, so the condition must be NOT IN / <> (keep rows with no value): "
                                    + ", ".join(f"{n} = {v}" for n, v in left_out))
    if left_out and not re.search(r"is null|coalesce|ifnull", text):
        raise sql_guard.SQLRejected("leaving a value out must keep the rows that have no value: (col IS NULL OR col = '' OR col <> 'x')")
    if not wanted and _OWN_DATE.search(message) and not dates and not _DATE_EVIDENCE.search(sql):
        raise sql_guard.SQLRejected("the user gave a date condition in words (\"next 30 days\", \"older than 30 days\"): apply it "
                                    "to the date column it is about")


def _key(state):
    """Everything that decides what the query returns."""
    when = state["date"] and (state["date"]["from"], state["date"]["to"])
    return json.dumps([state["subject"], sorted(m.lower() for m in state["metrics"]), when, state["group_by"],
                       state["filters"], state["show"], state.get("choices", {}),
                       [f["id"] for f in state.get("fields") or []]], sort_keys=True)


def previous_sql(state, new):
    """The last query, if the new message changed nothing that matters: running it again keeps the figures consistent
    (a rewritten query may define the same thing differently)."""
    turns = (state or {}).get("turns")
    return turns[-1]["sql"] if turns and turns[-1].get("key") == _key(new) else None


def result_summary(rows):
    """A short description of a result, kept with the turn."""
    if not rows:
        return "no rows"
    pivot_total = next((r for r in rows[-1:] if "Grand Total" in r.values()), None)
    sample = pivot_total or rows[0]
    count = len(rows) - 1 if pivot_total else len(rows)
    return f"{count} row(s); {'totals' if pivot_total else 'first row'}: {json.dumps(sample, default=str)[:200]}"


def add_turn(state, question, rewritten, sql, rows):
    turn = {"question": question, "rewritten": rewritten, "sql": sql, "result": result_summary(rows), "key": _key(state)}
    return {**state, "turns": (state["turns"] + [turn])[-TURNS_KEPT:]}


def report_view(state):
    """What the Edit report panel shows: the groupings, the picked fields, the filters and the date of the current report."""
    s = state or new_state()
    view = lambda f: {"id": f["id"], "label": f["label"], "kind": f["kind"],
                      "where": (field_catalog.get(f["id"]) or {}).get("where", "")}
    return {"subject": s.get("subject"), "group_by": list(s.get("group_by", [])), "fields": [view(f) for f in s.get("fields") or []],
            "columns": [c for c in _ordered(s.get("columns") or [], s.get("order")) if c not in (s.get("hide") or [])],
            "hidden": list(s.get("hide") or []), "sort": list(s.get("sort") or []),
            "locked": (s.get("columns") or [None])[0],   # the first column names the rows: it stays first
            "groups": {} if s.get("sections") else dict(zip(s.get("columns") or [], s.get("group_by", []))),   # tables are split, not grouped
            "filters": dict(s.get("filters", {})), "date": _period(s["date"]) if s.get("date") else None}


def apply_edit(state, edit):
    """The state after the user edits the report on the page. The page may only keep what is already in the report or pick
    fields from the catalog; anything else it sends is ignored."""
    s = copy.deepcopy(state) if state else new_state()
    have = set(s["group_by"])
    s["group_by"] = [g for g in (edit.get("group_by") or []) if g in have]   # the page's order is kept (it can reorder)
    picked = []
    for fid in edit.get("fields") or []:
        f = field_catalog.get(fid)
        if f and fid not in [p["id"] for p in picked]:
            picked.append({k: f[k] for k in ("id", "table", "column", "label", "kind")})
    # a column the report already groups by under another name ("segment") is not added a second time
    picked = [f for f in picked if not (f["kind"] == "group" and any(f["column"] in GROUP_COLUMNS.get(g, ()) for g in s["group_by"]))]
    s["fields"] = picked[:8]
    if s["group_by"] != (state or {}).get("group_by", []) or [f["id"] for f in picked[:8]] != [f["id"] for f in (state or {}).get("fields") or []]:
        s["columns"], s["sql_columns"], s["hide"], s["order"], s["sort"] = [], [], [], [], []   # another grouping or another picked field: the columns are new
    if edit.get("columns") is not None and s.get("columns"):   # a column the user took out of the grid is hidden
        kept = set(edit["columns"])
        s["hide"] = [c for c in s["columns"] if c not in kept]
        if len(s["hide"]) >= len(s["columns"]):
            s["hide"] = s["hide"][1:]   # something must stay on the page
        s["order"] = [col for col in edit["columns"] if col in s["columns"]]
        wanted = edit.get("sort") or []
        s["sort"] = list(wanted) if len(wanted) == 2 and wanted[0] in s["columns"] and wanted[1] in ("asc", "desc") else []
    s["keep_columns"] = bool(s.get("columns"))
    keep_filters = set(edit.get("filters") or [])
    s["filters"] = {k: v for k, v in s["filters"].items() if k in keep_filters}
    if edit.get("keep_date") is False:
        s["date"] = None
    if any(f["table"] != config.TABLE for f in picked):
        s.setdefault("choices", {})["project"] = "own"   # Project fields come from the company's own Project
    return s


def edit_summary(state):
    """The edit in words, kept in the chat."""
    picked = state.get("fields") or []
    groups = list(state["group_by"]) + [f["label"] for f in picked if f["kind"] == "group"]
    parts = ["grouped by " + ", ".join(groups) if groups else "no grouping"]
    if any(f["kind"] == "detail" for f in picked):
        parts.append("columns " + ", ".join(f["label"] for f in picked if f["kind"] == "detail"))
    parts.append("filters " + (", ".join(f"{k}: {v}" for k, v in state["filters"].items()) or "none"))
    parts.append(_period(state["date"]))
    return "Edited the report: " + "; ".join(parts)


def _ordered(columns, order):
    """The columns in the user's order; the first one stays first, ones the user never moved go last."""
    place = {col: i for i, col in enumerate(order or [])}
    return columns[:1] + sorted(columns[1:], key=lambda col: place.get(col, len(place)))


def drop_columns(rows, hide, order=(), sort=()):
    """The result as the user arranged it: hidden columns out, their order, sorted. The first column always stays and
    the Grand Total row stays at the bottom."""
    if not rows or not (hide or order or sort):
        return rows
    first = next(iter(rows[0]))
    names = [k for k in _ordered(list(rows[0]), order) if k == first or k not in (hide or ())]
    if sort and sort[0] in rows[0]:
        column, down = sort[0], sort[1] == "desc"
        total = [r for r in rows if r[first] == "Grand Total"]
        body = [r for r in rows if r[first] != "Grand Total"]
        empty = [r for r in body if r.get(column) in (None, "")]
        filled = [r for r in body if r.get(column) not in (None, "")]
        number = all(isinstance(r[column], (int, float)) for r in filled)
        filled.sort(key=lambda r: r[column] if number else str(r[column]).lower(), reverse=down)
        rows = filled + empty + total
    return [{k: r.get(k) for k in names} for r in rows]


def for_router(state):
    """The state and recent turns, as shown to the router."""
    if not state or not state.get("subject"):
        return "CURRENT STATE: (nothing yet)"
    lines = ["CURRENT STATE: " + json.dumps({k: v for k, v in state.items() if k not in ("turns", "pending", "picked", "sections", "columns", "sql_columns", "hide", "order", "sort", "keep_columns")}), "RECENT TURNS (oldest first):"]
    lines += [f"- asked: {t['question'][:150]} | meaning: {t['rewritten'][:200]} | result: {t['result'][:150]}" for t in state["turns"]]
    return "\n".join(lines)
