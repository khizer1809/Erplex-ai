"""Picks up fields added in the ERP: the AI describes them, the changed search entries are embedded, and columns.json
is updated. server.py calls check() after a reply (at most once per FIELD_CHECK_SECONDS), so nobody waits for it.
Run `python refresh.py` to check right now. Only field definitions are sent to the AI - never record data.
Only tables in ALLOWED_TABLES (and the LOOKUPS columns of lookup tables) are considered. Log: field_updates.log"""
import json
import logging
import os
import re
import threading
import time

import chromadb

import config
import ingest
import llm
from embeddings import embed_documents

BATCH = 15
log = logging.getLogger("field_updates")
_handler = logging.FileHandler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "field_updates.log"),
                               encoding="utf8", delay=True)
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
log.addHandler(_handler)
log.addHandler(logging.StreamHandler())
log.setLevel(logging.INFO)

_last = 0.0
_lock = threading.Lock()


def queryable_fields(docs, lookup_docs):
    """{table: {column: field definition}} of every ERP field the chatbot is allowed to know about."""
    main = next(d for d in docs if d["name"] == config.DOCTYPE)
    others = {d["name"]: d for d in docs if d["name"] != config.DOCTYPE}
    found = {config.TABLE: main["fields"]}
    for f in main["fields"]:
        if f["fieldtype"] in ingest.TABLE_FIELDS and f.get("options") in others:
            found[f"tab{f['options']}"] = others[f["options"]]["fields"]
    for name, doc in lookup_docs.items():
        found[f"tab{name}"] = [f for f in doc["fields"] if f["fieldname"] in config.LOOKUPS[name]]
    skip = ingest.LAYOUT | set(ingest.TABLE_FIELDS)
    return {t: {f["fieldname"]: f for f in fields if f["fieldtype"] not in skip}
            for t, fields in found.items() if t in config.ALLOWED_TABLES}


def describe(table, fields, all_columns):
    """{column: description} written by the AI from the field definitions."""
    items = [{"column": f["fieldname"], "label": f.get("label"), "type": f["fieldtype"],
              "options": str(f.get("options") or "")[:300], "help_text": f.get("description") or ""} for f in fields]
    prompt = (f"You document an ERP database for a text-to-SQL assistant. Table `{table}` of '{config.DOCTYPE}'. "
              f"All its columns: {', '.join(all_columns)}.\n\nDescribe these new columns:\n{json.dumps(items)}\n\n"
              "Return ONLY a JSON object mapping each column name to a description of at most 35 words: what it holds in "
              "business terms and when to use it, and how it differs from a similar column. Do not invent facts about the data.")
    reply = llm.cloud_chat([{"role": "system", "content": "Be factual and concise. Output valid JSON only."},
                            {"role": "user", "content": prompt}], temperature=0)
    answer = json.loads(re.search(r"\{.*\}", reply, re.S).group(0))
    wanted = {f["fieldname"] for f in fields}
    return {k: " ".join(str(v).split())[:400] for k, v in answer.items() if k in wanted and str(v).strip()}


def _read_json(name):
    path = os.path.join(ingest.BASE, name)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf8") as f:
        return json.load(f)


def _write_json(name, data):
    path = os.path.join(ingest.BASE, name)
    with open(path + ".tmp", "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)   # the running chatbot never sees a half-written file


def update_search_data(items):
    """Embeds and stores only the entries whose text is new or changed. Returns how many."""
    col = chromadb.PersistentClient(path=config.CHROMA_DIR).get_collection(config.COLLECTION)
    stored = col.get()
    stored = dict(zip(stored["ids"], stored["documents"]))
    changed = [item for item in items if stored.get(item[0]) != item[1]]
    if changed:
        ids, texts, metas = (list(x) for x in zip(*changed))
        col.upsert(ids=ids, documents=texts, metadatas=metas, embeddings=embed_documents(texts))
    gone = list(set(stored) - {item[0] for item in items})
    if gone:
        col.delete(ids=gone)
    return len(changed)


def refresh():
    """Returns the "table.column" names that were added or newly described ([] when there is nothing to do)."""
    docs, lookup_docs = ingest.fetch_meta(), ingest.fetch_lookups()
    fields = queryable_fields(docs, lookup_docs)
    known = _read_json("columns.json").get("tables", {})
    ingest.DESC = ingest._load_descriptions()
    new = {(t, c) for t, cols in fields.items() for c in cols if c not in known.get(t, [])}
    undescribed = {(t, c) for t, cols in fields.items() for c in cols if not ingest.DESC.get(t, {}).get(c)}
    if not new and not undescribed:
        return []
    if new:
        log.info("new fields: %s", ", ".join(sorted(f"{t}.{c}" for t, c in new)))

    written = _read_json("field_descriptions.json")
    described = set()
    for table in sorted({t for t, _ in undescribed}):
        todo = [fields[table][c] for t, c in sorted(undescribed) if t == table]
        for i in range(0, len(todo), BATCH):
            try:
                got = describe(table, todo[i:i + BATCH], list(fields[table]))
            except Exception as e:   # the field is still added with its ERP facts; the next check tries again
                log.info("no description yet for %s: %s", table, e)
                continue
            for column, text in got.items():
                written.setdefault(table, {})[column] = text
                described.add((table, column))
                log.info("described %s.%s: %s", table, column, text)
    if described:
        _write_json("field_descriptions.json", written)
    if not new and not described:
        return []

    ingest.DESC = ingest._load_descriptions()
    items, tables, links = ingest.build_documents(docs, lookup_docs)
    count = update_search_data(items)   # first: a failure here leaves columns.json as it was, so it is retried
    _write_json("columns.json", {"parent": config.TABLE, "tables": {t: sorted(c) for t, c in tables.items()},
                                 "lookups": links})
    log.info("search data updated: %d entries embedded", count)
    return sorted(f"{t}.{c}" for t, c in new | described)


def check(force=False):
    """Runs refresh() if the interval has passed and no other check is running. Never raises."""
    global _last
    if not force and time.time() - _last < config.FIELD_CHECK_SECONDS:
        return None
    if not _lock.acquire(blocking=False):
        return None
    try:
        _last = time.time()
        return refresh()
    except Exception as e:
        log.info("field check failed: %s", e)
        return None
    finally:
        _lock.release()


if __name__ == "__main__":
    result = check(force=True)
    print("check failed, see above" if result is None else f"added or described: {result or 'nothing new'}")
