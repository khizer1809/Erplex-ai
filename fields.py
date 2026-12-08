import difflib
import json
import os
import re
import config

PROJECT = "tabProject"
WHERE = {config.TABLE: "Lead record", PROJECT: "Project of the company"}
TYPES = {"Data", "Select", "Link", "Dynamic Link", "Check", "Date", "Datetime", "Int", "Float", "Currency", "Percent", "Phone", "Small Text",
         "Text", "Long Text", "Read Only"}
GROUP_TYPES = {"Select", "Link", "Dynamic Link", "Check"}   # a few repeating values: they become a grouping with counts
CATEGORICAL = {"city", "referred_by", "account_manager", "type_of_main_segment1", "lead_source", "referral_type",
               "status", "contact_status"}   # text columns that also hold repeating values
SUGGESTED = ["referred_by", "city", "type_of_main_segment1", "lead_source", "referral_type", "account_manager", "contact_status"]
SYNONYMS = {"phone": ["number", "mobile"], "telephone": ["number"], "mail": ["email"], "referral": ["referred"]}   # what people type -> words in labels
_LABEL = re.compile(r"^(.*) \(([A-Za-z ]+)\)$")


def catalog():
    """[{id, table, column, label, type, kind ("group" or "detail"), where}] for every field that may be added."""
    with open(os.path.join(config.DATA_DIR, "columns.json")) as f:
        raw = json.load(f).get("fields", {})
    out = []
    for table in (config.TABLE, PROJECT):
        for column, text in raw.get(table, {}).items():
            found = _LABEL.match(text)
            if not found or found.group(2) not in TYPES or (table == config.TABLE and column == "project"):
                continue   # the Project link itself is an ID: its details are offered as Project fields
            label, ftype = found.groups()
            out.append({"id": f"{table}.{column}", "table": table, "column": column, "label": label, "type": ftype,
                        "kind": "group" if ftype in GROUP_TYPES or column in CATEGORICAL else "detail", "where": WHERE[table]})
    return out


def get(field_id):
    return next((f for f in catalog() if f["id"] == field_id), None)


def _norm(text):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower().replace("_", " ")).split())


def _score(words, field):
    label, column = _norm(field["label"]), _norm(field["column"])
    query = " ".join(words)
    if query in label:
        return 100 - label.index(query) / 10
    if query in column:
        return 90
    known, total = set(label.split()) | set(column.split()), 0
    for w in words:
        best = max((1.0 if x.startswith(c) else difflib.SequenceMatcher(None, c, x).ratio()) for c in [w] + SYNONYMS.get(w, []) for x in known)
        if best < 0.7:   # a word that fits nothing: not a match ("refered" still fits "referred")
            return 0
        total += best
    return 60 * total / len(words)


def search(text, limit=8):
    """The best fields for what the user typed; with nothing typed, the usual ones."""
    words = _norm(text).split()
    items = catalog()
    if not words:
        ranked = [next((f for f in items if f["column"] == c and f["table"] == config.TABLE), None) for c in SUGGESTED]
        return [f for f in ranked if f][:limit]
    scored = sorted(((_score(words, f) + (1 if f["table"] == config.TABLE else 0), f) for f in items), key=lambda x: -x[0])
    return [f for score, f in scored if score > 1][:limit]
