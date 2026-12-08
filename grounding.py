"""Value grounding: map words in a question to REAL values stored in the data (names, cities, segments...).
values.json is built by ingest.py. Example: "Robin" -> referred_by = 'robin@example.com'."""
import difflib
import json
import os
import re

import config

_PATH = os.path.join(config.DATA_DIR, "values.json")
STOP = set("""the and for with from per top report give get show list all any each how many much what which who when where
are was were been does did made make number count total records record please also based this that those these than then
them they you your last next today yesterday week month year calls call quote quotes requested received requested
lead leads segment segments type types table tables tabular different separate individual phone phones numbers company
name names referred referral excluding except not revised yes answer need needs want each
add onboarding onboarding score scores scoring""".split())
_values = None


def _load():
    global _values
    if _values is None:
        _values = json.load(open(_PATH, encoding="utf8")) if os.path.exists(_PATH) else {}
    return _values


def values(key):
    """[[stored value, how many records], ...] of one column, most common first."""
    return _load().get(key, [])


def pick(key, *texts, n=8):
    q = " ".join(texts).lower()
    vals = _load().get(key, [])
    chosen = []
    for m in re.finditer(r"[a-z0-9@.\-]+", q):
        t = m.group()
        if len(t) < 3 or t in STOP:
            continue
        best = None
        for v, cnt in vals:
            vl = str(v).lower()
            local = vl.split("@")[0]
            words = [w for w in re.split(r"[^a-z0-9]+", vl) if w]
            sc = 3 if t in (vl, local) else 2 if (local.startswith(t) or t in words) else 0
            if sc and (best is None or (cnt, sc) > (best[1], best[0])):   # the most common matching value wins
                best = (sc, cnt, v)
        if best and best[2] not in chosen:
            chosen.append(best[2])
    return chosen[:n]


def named(key, *texts, n=8):
    """pick(), but a value written in full ("Outdoor Lighting") uses up its words, so "lighting" alone adds nothing else."""
    q = " ".join(texts).lower()
    typed, full = q, []
    for v, _ in sorted(values(key), key=lambda x: -len(str(x[0]))):
        phrase = rf"(?<![a-z0-9]){re.escape(str(v).lower())}(?![a-z0-9])"
        if " " in str(v) and re.search(phrase, q):
            full.append(v)
            q = re.sub(phrase, " ", q)
    found = full + [v for v in pick(key, q, n=n) if v not in full]
    return sorted(found, key=lambda v: typed.find(str(v).lower().split()[0]))[:n]   # in the order typed


def hints(*texts, per_column=6):
    q = " ".join(texts).lower()
    toks = {t for t in re.findall(r"[a-z0-9@.\-]+", q) if len(t) >= 2 and t not in STOP}
    out = []
    for key, vals in _load().items():
        scored = []
        for v, n in vals:
            vl = str(v).lower()
            local = vl.split("@")[0]
            words = [w for w in re.split(r"[^a-z0-9]+", vl) if w]
            sc = 0
            if len(vl) >= 4 and vl in q:
                sc = 3
            for t in toks:
                if t == vl or t == local:
                    sc = max(sc, 3)
                elif len(t) >= 3 and (local.startswith(t) or t in words):
                    sc = max(sc, 2)
                elif len(t) >= 4 and difflib.SequenceMatcher(None, t, local).ratio() >= 0.84:
                    sc = max(sc, 1)
            if sc:
                scored.append((sc, n, v))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        if scored:
            out.append(f"- {key}: " + ", ".join(repr(v) for _, _, v in scored[:per_column]))
    return out
