"""Steps 1-3: connect to ERP, extract DocType metadata (parent + child tables), embed it, store in ChromaDB."""
import json
import os
import requests
import chromadb
import auth
from embeddings import embed_documents
import config

BASE = config.DATA_DIR   # where columns.json, values.json and the field descriptions live
LAYOUT = {"Column Break", "Section Break", "Tab Break", "HTML", "Button", "Fold", "Heading", "Image"}
TABLE_FIELDS = ("Table", "Table MultiSelect")
STANDARD_COLS = {"name": "Document ID (unique record id)", "creation": "Created on (datetime)",
                 "modified": "Last modified (datetime)", "owner": "Creator user email"}
CHILD_STD = {"name": "row id", "parent": "id (`name`) of the parent record this row belongs to",
             "parentfield": "which parent field/table this row belongs to", "parenttype": "DocType of the parent record", "idx": "row order number",
             "creation": "created on", "modified": "last modified"}


def fetch_meta(doctype=None):
    r = requests.get(f"{config.FRAPPE_URL}/api/method/frappe.desk.form.load.getdoctype",
                     params={"doctype": doctype or config.DOCTYPE}, headers=config.AUTH, timeout=60)
    r.raise_for_status()
    return r.json()["docs"]


def _load_descriptions():
    """Column descriptions written by Claude (field_descriptions.json); field_overrides.json
    (hand-written, same shape: {table: {column: text}}) wins over them."""
    out = {}
    for name in ("field_descriptions.json", "field_overrides.json"):
        path = os.path.join(BASE, name)
        if os.path.exists(path):
            for table, cols in json.load(open(path, encoding="utf8")).items():
                out.setdefault(table, {}).update(cols)
    return out


DESC = _load_descriptions()


def fetch_lookups():
    return {n: next(d for d in fetch_meta(n) if d["name"] == n) for n in config.LOOKUPS}


def describe(f, table):
    """One metadata sentence for a column (+ the AI-written meaning when available)."""
    fn, ft = f["fieldname"], f["fieldtype"]
    text = f"Column `{fn}` in table `{table}`: label '{f['label']}', type {ft}."
    meaning = DESC.get(table, {}).get(fn)
    if meaning:
        text += f" Meaning: {meaning}"
    if ft == "Select" and f.get("options"):
        vals = [o for o in f["options"].split("\n") if o and o not in ("Select", "Select an Option")]
        text += f" Allowed values (exact, case-sensitive): {', '.join(repr(v) for v in vals)}."
    elif ft in ("Link", "Dynamic Link"):
        text += f" Stores the ID/name of a linked '{f.get('options')}' record."
    elif ft == "Check":
        text += " Flag: 1 = yes/checked, 0 = no."
    return text


def build_documents(docs, lookup_docs=None):
    main = next(d for d in docs if d["name"] == config.DOCTYPE)
    children = {d["name"]: d for d in docs if d["name"] != config.DOCTYPE}
    out = []
    tables = {config.TABLE: dict(STANDARD_COLS)}   # table -> {column: description}
    child_lines = []

    for f in main["fields"]:
        if f["fieldtype"] in LAYOUT:
            continue
        fn, ft = f["fieldname"], f["fieldtype"]
        if ft in TABLE_FIELDS:
            ch = children.get(f["options"])
            if not ch or f"tab{ch['name']}" not in config.ALLOWED_TABLES:
                continue
            ctable = f"tab{ch['name']}"
            ccols = {k: v for k, v in CHILD_STD.items()}
            fields = [c for c in ch["fields"] if c["fieldtype"] not in LAYOUT and c["fieldtype"] not in TABLE_FIELDS]
            for c in fields:
                ccols[c["fieldname"]] = f"{c['label']} ({c['fieldtype']})"
            tables.setdefault(ctable, {}).update(ccols)
            colnames = ", ".join(f"{c['fieldname']} ('{c['label']}')" for c in fields)
            out.append((f"child:{fn}", (
                f"CHILD TABLE `{ctable}` = '{f['label']}' of {config.DOCTYPE} (many rows per record, parent field '{fn}'). "
                f"Join: FROM `{config.TABLE}` p JOIN `{ctable}` c ON c.parent = p.name AND c.parentfield = '{fn}'. "
                f"If querying the child table alone, add WHERE c.parenttype = '{config.DOCTYPE}' AND c.parentfield = '{fn}'. "
                f"Columns: {colnames}."), {"kind": "child_table", "fieldname": fn}))
            for c in fields:
                out.append((f"childcol:{fn}:{c['fieldname']}",
                            describe(c, ctable) + f" (child table of '{f['label']}', parent field '{fn}')",
                            {"kind": "child_field", "fieldname": c["fieldname"]}))
            child_lines.append(f"`{ctable}` ('{f['label']}', parentfield '{fn}')")
            continue
        tables[config.TABLE][fn] = f"{f['label']} ({ft})"
        out.append((f"field:{fn}", describe(f, config.TABLE), {"kind": "field", "fieldname": fn}))

    for fn, desc in STANDARD_COLS.items():
        out.append((f"std:{fn}", f"Standard column `{fn}` in table `{config.TABLE}`: {desc}.", {"kind": "field", "fieldname": fn}))

    # lookup tables (e.g. Project): which Link columns point at them, and what they contain
    links = {}
    scan = [(config.TABLE, main["fields"])] + [(f"tab{n}", d["fields"]) for n, d in children.items()]
    for tname, flds in scan:
        for f in flds:
            if f["fieldtype"] == "Link" and f.get("options") in config.LOOKUPS:
                links.setdefault(f"tab{f['options']}", []).append([tname, f["fieldname"]])
    for lname, ld in (lookup_docs or {}).items():
        lt, keep = f"tab{lname}", config.LOOKUPS[lname]
        lfields = [f for f in ld["fields"] if f["fieldname"] in keep]
        tables[lt] = {"name": f"{lname} ID (the value stored in link columns)", "creation": "created", "modified": "modified"}
        for f in lfields:
            tables[lt][f["fieldname"]] = f"{f['label']} ({f['fieldtype']})"
            out.append((f"lookupcol:{lname}:{f['fieldname']}", describe(f, lt) + f" (lookup table for '{lname}' details)",
                        {"kind": "lookup_field", "fieldname": f["fieldname"]}))
        where = ", ".join(f"`{t}`.{c}" for t, c in links.get(lt, []))
        out.append((f"lookup:{lname}", (
            f"LOOKUP TABLE `{lt}` holds the details of '{lname}' records (read-only). Child/parent columns that store a {lname} ID "
            f"(e.g. 'PROJ-0000'): {where}. To show the {lname} name/details, join: JOIN `{lt}` pr ON pr.name = c.<that column> "
            f"(e.g. JOIN `{lt}` pr ON pr.name = c.site_name). Columns: "
            + ", ".join(f"{f['fieldname']} ('{f['label']}')" for f in lfields) + "."),
            {"kind": "lookup", "fieldname": lname}))

    overview = (f"DocType '{config.DOCTYPE}' is stored in MariaDB table `{config.TABLE}` (one row per record). "
                f"Quote table names with backticks. Columns: {', '.join(tables[config.TABLE])}. "
                f"Related child tables (join via child.parent = parent.name): {'; '.join(child_lines)}.")
    out.append(("doctype:overview", overview, {"kind": "overview", "fieldname": ""}))
    gpath = os.path.join(config.DATA_DIR, "glossary.json")  # business rules, always given to the SQL model
    if os.path.exists(gpath):
        for i, rule in enumerate(json.load(open(gpath, encoding="utf8"))):
            out.append((f"glossary:{i}", rule, {"kind": "glossary", "fieldname": ""}))
    return out, tables, links


def build_values(limit=1500):
    """values.json: the most common real values of name-like columns, used by grounding.py."""
    import sql_guard
    out = {}
    for table, column in config.VALUE_COLUMNS:
        alias = "p" if table == config.TABLE else "t"
        sql = sql_guard.validate(f"SELECT {alias}.{column} AS v, COUNT(*) AS n FROM `{table}` {alias} WHERE {alias}.{column} IS NOT NULL "
                                 f"AND {alias}.{column} <> '' GROUP BY {alias}.{column} ORDER BY n DESC LIMIT {limit}")
        rows = auth.run_sql(sql, timeout=120)
        out[f"{alias}.{column}" if alias == "p" else f"{table}.{column}"] = [[x["v"], int(x["n"])] for x in rows]
    with open(os.path.join(BASE, "values.json"), "w", encoding="utf8") as f:
        json.dump(out, f, ensure_ascii=False)
    print("values.json:", {k: len(v) for k, v in out.items()})


def replace_collection(client, ids, texts, metas, vectors):
    """Builds the new search data beside the live one, checks it, then swaps names. The old one stays until then."""
    new, old = f"{config.COLLECTION}_new", f"{config.COLLECTION}_old"

    def drop(name):
        if name in [c.name for c in client.list_collections()]:
            client.delete_collection(name)

    drop(new)
    col = client.create_collection(new, metadata={"hnsw:space": "cosine"})
    col.add(ids=ids, documents=texts, metadatas=metas, embeddings=vectors)
    if col.count() != len(ids) or "doctype:overview" not in ids or not col.query(query_embeddings=vectors[:1], n_results=1)["ids"][0]:
        raise RuntimeError("the new search data failed its check; the old data is unchanged")
    if config.COLLECTION in [c.name for c in client.list_collections()]:
        drop(old)
        client.get_collection(config.COLLECTION).modify(name=old)
    col.modify(name=config.COLLECTION)
    drop(old)
    return col


def main():
    items, tables, links = build_documents(fetch_meta(), fetch_lookups())
    ids, texts, metas = zip(*items)
    vectors = embed_documents(list(texts))  # first: if this fails, the old search data stays usable
    client = chromadb.PersistentClient(path=config.CHROMA_DIR)
    col = replace_collection(client, list(ids), list(texts), list(metas), vectors)
    with open(os.path.join(BASE, "columns.json"), "w") as f:  # allow-list used by the SQL guard: parent table + its child tables
        json.dump({"parent": config.TABLE, "tables": {t: sorted(c) for t, c in tables.items()},
                   "lookups": links,
                   "fields": {t: dict(c) for t, c in tables.items()}}, f, indent=1)   # "Label (Type)" per column, for the Add field search
    build_values()
    print(f"Stored {col.count()} metadata chunks for '{config.DOCTYPE}' + {len(tables) - 1} child/lookup tables in ChromaDB")


if __name__ == "__main__":
    main()
