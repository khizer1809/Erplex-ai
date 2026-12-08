# Source for the "rag_schedule_runner" Server Script (Scheduler Event, cron every 5 minutes) on the ERP.
# Runs the saved queries of scheduled reports on the ERP itself: no computer of ours and no AI.
# It runs as Administrator and a record can be edited by its owner, so everything read from a record is checked again.
# (Sandbox: no `import`, no `next`, no `strftime` (it imports), no unpacking (`a, b =`), no `+=` on an item. The __NAMES__ are filled in by deploy.py.)
ALLOWED = __TABLES__
USERS = __ALLOWED_USERS__
BUSINESS_TZ = "__TIMEZONE__"
MAIL_ROWS = 200


def guard(sql):   # the checks of rag_run_sql, put here by deploy.py
__GUARD__


def num(v):
    if v is None or isinstance(v, str) or isinstance(v, bool):
        return None
    return v


def whole(v):
    f = float(v or 0)
    return int(f) if f.is_integer() else f


def clean(v):
    if v is None or isinstance(v, str) or isinstance(v, int):
        return v
    try:
        f = float(v)
    except Exception:
        return str(v)   # a date or a time
    return int(f) if f.is_integer() else f


def period(label, today):
    """(from, to) for words that move with the calendar; None for a fixed date."""
    add = frappe.utils.add_days
    first_of = frappe.utils.get_first_day
    monday = add(today, -today.weekday())
    first = first_of(today)
    year = frappe.utils.getdate(str(today.year) + "-01-01")
    spans = {"today": (today, today), "yesterday": (add(today, -1), add(today, -1)),
             "day before yesterday": (add(today, -2), add(today, -2)), "this week": (monday, today),
             "last week": (add(monday, -7), add(monday, -1)), "this month": (first, today),
             "last month": (first_of(add(first, -1)), add(first, -1)), "this year": (year, today),
             "last year": (frappe.utils.getdate(str(today.year - 1) + "-01-01"), add(year, -1))}
    words = (label or "").split()
    if len(words) == 3 and words[0] in ("last", "past") and words[1].isdigit() and words[2] in ("day", "days"):
        return (add(today, -int(words[1])), today)
    return spans.get(label)


def pivot(rows, not_additive):
    """The same totals as to_pivot in rag.py."""
    if len(rows) < 1 or len(rows[0]) < 4:
        return rows
    cols = list(rows[0].keys())
    label = cols[0]
    if num(rows[0][label]) is not None:
        return rows
    for r in rows:
        for c in cols[1:]:
            if r[c] is not None and num(r[c]) is None:
                return rows
    cols = [c for c in cols if not ((c.lower() == "other" or " / " in c) and all([not num(r[c]) for r in rows]))]
    totals = [c for c in cols[1:] if c.lower().startswith("total") and c not in not_additive]
    tot = totals[0] if totals else None
    parts = [c for c in cols[1:] if c != tot]
    counts = [c for c in parts if c not in not_additive and all([float(num(r[c]) or 0).is_integer() for r in rows])]
    if not counts:
        return rows
    kinds = set(["call" if "call" in c.lower() else "quote" for c in counts
                 if any([w in c.lower() for w in ("call", "quote", "request", "receiv")])])
    across = bool(tot) or (len(counts) > 1 and len(kinds) < 2)
    data = []
    for r in rows:
        values = {c: (whole(r[c]) if c in counts or r[c] is not None else None) for c in parts}
        line = {label: r[label] if r[label] is not None else "Not specified"}
        if across:
            line["Grand Total"] = whole(r[tot]) if tot else sum([values[c] for c in counts])
        line.update(values)
        data.append(line)
    total = {label: "Grand Total"}
    if across:
        total["Grand Total"] = sum([d["Grand Total"] for d in data])
    for c in parts:
        total[c] = sum([d[c] for d in data]) if c in counts else None
    return data + [total]


def arrange(rows, spec):
    """Status columns under their heading, then the person's hidden columns, order and sort (drop_columns in context.py)."""
    heading = spec.get("headings") or {}
    rows = [{heading.get(k, k): r[k] for k in r.keys()} for r in rows]
    hide = spec.get("hide") or []
    order = spec.get("order") or []
    sort = spec.get("sort") or []
    if not rows or not (hide or order or sort):
        return rows
    columns = list(rows[0].keys())
    first = columns[0]
    place = {order[i]: i for i in range(len(order))}
    names = columns[:1] + sorted(columns[1:], key=lambda c: place.get(c, len(place)))
    names = [c for c in names if c == first or c not in hide]
    if sort and sort[0] in rows[0]:
        column = sort[0]
        total = [r for r in rows if r[first] == "Grand Total"]
        body = [r for r in rows if r[first] != "Grand Total"]
        empty = [r for r in body if r.get(column) is None or r.get(column) == ""]
        filled = [r for r in body if not (r.get(column) is None or r.get(column) == "")]
        number = all([isinstance(r[column], (int, float)) for r in filled])
        filled = sorted(filled, key=lambda r: r[column] if number else str(r[column]).lower(), reverse=sort[1] == "desc")
        rows = filled + empty + total
    return [{k: r.get(k) for k in names} for r in rows]


def build(sql, spec, span):
    """The report's tables: [{"title", "rows"}]. One table, or one for each value of a split report."""
    if span:
        sql = sql.replace("__D_FROM__", str(span[0])).replace("__D_TO__", str(span[1]))
        sql = sql.replace("__D_NEXT__", str(frappe.utils.add_days(span[1], 1)))
    tables = []
    for value in spec.get("sections") or [None]:
        query = sql
        if value is not None:
            query = sql.replace("'__SPLIT__'", "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'")
        query = query.strip()
        guard(query)
        rows = [{k: clean(r[k]) for k in r.keys()} for r in frappe.db.sql(query, as_dict=1)]
        if value is None:
            rows = pivot(rows, spec.get("not_additive") or [])
        tables.append({"title": value, "rows": arrange(rows, spec)})
    return tables


def mail_body(name, owner, job, span, tables):
    esc = lambda v: frappe.utils.escape_html("" if v is None else str(v))
    cell = "border:1px solid #d0d7de;padding:5px 9px"
    dates = "" if not span else "<br>Period: " + str(span[0]) + ("" if span[0] == span[1] else " to " + str(span[1]))
    out = ["<p><b>" + esc(job.title) + "</b><br>Scheduled by: " + esc(name) + " (" + esc(owner) + ")<br>Question: "
           + esc(job.question) + dates + "</p>"]
    for table in tables:
        rows = table["rows"]
        if table["title"]:
            out.append("<h3>" + esc(table["title"]) + "</h3>")
        if not rows:
            out.append("<p>No records.</p>")
            continue
        columns = list(rows[0].keys())
        shown = rows[:MAIL_ROWS]
        if len(rows) > MAIL_ROWS and rows[-1][columns[0]] == "Grand Total":
            shown = shown + rows[-1:]
        lines = ["<tr>" + "".join(["<th style='" + cell + ";background:#e8edf5'>" + esc(c) + "</th>" for c in columns]) + "</tr>"]
        for r in shown:
            lines.append("<tr>" + "".join(["<td style='" + cell + "'>" + esc(r.get(c)) + "</td>" for c in columns]) + "</tr>")
        out.append("<table style='border-collapse:collapse;font-size:13px'>" + "".join(lines) + "</table>")
        if len(rows) > MAIL_ROWS:
            out.append("<p>First " + str(MAIL_ROWS) + " of " + str(len(rows)) + " rows. The chat has all of them.</p>")
    return "".join(out)


def save_chat(owner, job, spec, span, tables):
    """The same report as a chat of the owner, so it is also kept in the ERP and shown in the chatbot."""
    stamp = frappe.utils.get_datetime_in_timezone("UTC").timestamp()
    chat = frappe.utils.generate_hash(length=32)
    title = (job.title + " - " + str(frappe.utils.get_datetime_in_timezone(job.tz))[5:16])[:80]
    state = json.loads(job.chat_state or "{}")
    if span and state.get("date"):
        state["date"] = {"label": spec.get("label"), "from": str(span[0]), "to": str(span[1])}
    many = spec.get("sections")
    count = sum([len(t["rows"]) for t in tables])
    answer = "Scheduled report. " + ("No records." if not count else "The figures are below.")
    if span:
        answer = answer + "\n\nPeriod: " + str(span[0]) + ("" if span[0] == span[1] else " to " + str(span[1]))
    records = [{"doctype": "RAG Chat", "chat_id": chat, "title": title, "updated_ts": stamp, "chat_state": json.dumps(state)},
               {"doctype": "RAG Message", "chat": chat, "msg_no": 1, "msg_role": "user", "content": job.question, "sent_ts": stamp},
               {"doctype": "RAG Message", "chat": chat, "msg_no": 2, "msg_role": "assistant", "content": answer, "intent": "data",
                "payload": json.dumps({"sections": tables} if many else tables[0]["rows"], default=str),
                "question": job.question, "query_sql": job.query_sql, "sent_ts": stamp}]
    for record in records:
        made = frappe.get_doc(record).insert(ignore_permissions=True)
        frappe.db.set_value(record["doctype"], made.name, "owner", owner, update_modified=False)   # only they can see it
    return chat


def run_one(job):
    local = frappe.utils.get_datetime_in_timezone(job.tz)
    today = str(local)[:10]   # "2026-12-08 09:05:00+05:30"
    now = str(local)[11:16]
    business = frappe.utils.get_datetime_in_timezone(BUSINESS_TZ)
    due = bool(job.run_now)
    if not due:
        day = job.every == "daily" or (job.every == "weekly" and local.weekday() == job.weekday) \
            or (job.every == "weekdays" and business.weekday() < 5)
        due = day and now >= job.at_time and job.last_day != today
    if not due:
        return
    owner = job.owner.lower()
    if (USERS and owner not in USERS) or not frappe.db.get_value("User", job.owner, "enabled"):
        return
    # claimed before the work, so a failure is not retried every 5 minutes
    changes = {"run_now": 0, "error": "", "last_ts": frappe.utils.get_datetime_in_timezone("UTC").timestamp()}
    if not job.run_now or now >= job.at_time:
        changes["last_day"] = today
    frappe.db.set_value("RAG Schedule", job.name, changes, update_modified=False)
    frappe.db.commit()
    spec = json.loads(job.spec or "{}")
    span = period(spec.get("label"), frappe.utils.getdate(str(business)[:10])) if spec.get("label") else None
    tables = build(job.query_sql, spec, span)
    chat = save_chat(job.owner, job, spec, span, tables)
    frappe.db.set_value("RAG Schedule", job.name, "last_chat", chat, update_modified=False)
    name = frappe.db.get_value("User", job.owner, "full_name") or job.owner
    frappe.sendmail(recipients=[job.owner], subject="Scheduled report: " + job.title,
                    message=mail_body(name, job.owner, job, span, tables))   # only ever to the person who scheduled it


for job in frappe.get_all("RAG Schedule", fields=["name", "owner", "title", "question", "query_sql", "spec", "chat_state", "every",
                                                  "at_time", "weekday", "tz", "run_now", "last_day"], limit_page_length=500):
    try:
        run_one(job)
        frappe.db.commit()
    except Exception as e:
        frappe.db.rollback()
        frappe.db.set_value("RAG Schedule", job.name, "error", "The last run failed. Press Run now to try again", update_modified=False)
        frappe.log_error("Scheduled report " + job.name + ": " + str(e)[:300], "rag_schedule_runner")
        frappe.db.commit()
