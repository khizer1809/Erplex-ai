"""Validates LLM-generated SQL: ONE read-only SELECT over the parent table and/or its own child tables.
Joins are allowed only as `child.parent = parent.name`. Columns/functions are allow-listed.
Returns regenerated SQL (comments stripped, every identifier backtick-quoted)."""
import json
import os
import sqlglot
from sqlglot import exp
import config

ALLOWED_ANON = {"CURDATE", "NOW", "DATE_SUB", "DATE_ADD", "IFNULL", "COALESCE", "LOWER", "UPPER", "CONCAT",
                "YEAR", "MONTH", "DAY", "DATEDIFF", "PRINTING", "LENGTH", "ROUND", "CURRENT_DATE", "WEEK", "DATE_FORMAT"}
BANNED_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Into,
                exp.Union, exp.Subquery, exp.Lock, exp.Set, exp.Use,
                # database / session details
                exp.CurrentUser, exp.CurrentVersion, exp.CurrentSchema, exp.SessionUser, exp.SessionParameter, exp.Parameter)
MAX_TABLES = 4


class SQLRejected(ValueError):
    pass


def _schema():
    with open(os.path.join(config.DATA_DIR, "columns.json")) as f:
        d = json.load(f)
    tables = {t: set(c) for t, c in d["tables"].items() if t in config.ALLOWED_TABLES}
    return d["parent"], tables, d.get("lookups", {})


def validate(sql: str) -> str:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise SQLRejected("empty query")
    try:
        stmts = sqlglot.parse(sql, read="mysql")
    except sqlglot.errors.ParseError as e:
        raise SQLRejected(f"cannot parse SQL: {str(e)[:150]}")
    if len(stmts) != 1 or stmts[0] is None:
        raise SQLRejected("exactly one statement allowed")
    tree = stmts[0]
    if not isinstance(tree, exp.Select):
        raise SQLRejected("only SELECT is allowed")
    if any(tree.find_all(*BANNED_NODES)):
        raise SQLRejected("unions, subqueries and write/DDL statements are not allowed")

    parent, schema, lookups = _schema()
    inst = {}  # alias (or table name) -> real table name
    table_nodes = list(tree.find_all(exp.Table))
    if not table_nodes or len(table_nodes) > MAX_TABLES:
        raise SQLRejected(f"query must use 1 to {MAX_TABLES} tables")
    for t in table_nodes:
        if t.name not in schema:
            raise SQLRejected(f"table `{t.name}` is not allowed; allowed: {sorted(schema)}")
        key = t.alias_or_name
        if key in inst:
            raise SQLRejected(f"duplicate table alias `{key}`; give each table a unique alias")
        inst[key] = t.name

    # SELECT * / alias.* could expose columns that are deliberately not allow-listed
    for s in tree.expressions:
        if isinstance(s, exp.Star) or (isinstance(s, exp.Column) and isinstance(s.this, exp.Star)):
            raise SQLRejected("list the columns explicitly instead of using *")

    # joins: only INNER/LEFT. child.parent = parent.name, or <any table>.<link column> = lookup.name
    joins = list(tree.find_all(exp.Join))
    if joins:
        parent_aliases = [a for a, t in inst.items() if t == parent]
        pa = parent_aliases[0] if len(parent_aliases) == 1 else None
        for j in joins:
            if (j.args.get("kind") or "INNER").upper() not in ("INNER",) or (j.args.get("side") or "LEFT").upper() != "LEFT" \
                    or j.args.get("method"):
                raise SQLRejected("only INNER or LEFT joins are allowed")
            jt = j.this
            if not isinstance(jt, exp.Table) or j.args.get("on") is None:
                raise SQLRejected("each join needs an ON condition")
            ca = jt.alias_or_name
            if inst[ca] == parent:
                raise SQLRejected("the main table may not be the joined table; start FROM it and join child/lookup tables")
            ok = False
            on = j.args["on"].unnest()
            # the link condition must be required: a top-level AND term, never inside OR / NOT
            for eq in (on.flatten() if isinstance(on, exp.And) else [on]):
                if not isinstance(eq, exp.EQ):
                    continue
                l, r = eq.left, eq.right
                if not (isinstance(l, exp.Column) and isinstance(r, exp.Column)):
                    continue
                pair = {(l.table, l.name), (r.table, r.name)}
                if inst[ca] in lookups:  # lookup join: <alias>.<link column> = lookup.name
                    for a, b in ((l, r), (r, l)):  # a = link column side, b = lookup.name side
                        if b.table == ca and b.name == "name" and a.table in inst and a.table != ca \
                                and [inst[a.table], a.name] in lookups[inst[ca]]:
                            ok = True
                elif pa and pair == {(ca, "parent"), (pa, "name")}:  # child join
                    ok = True
            if not ok:
                if inst[ca] in lookups:
                    raise SQLRejected(f"join `{inst[ca]}` only via its link columns: {lookups[inst[ca]]} (ON x.<link column> = {ca}.name)")
                raise SQLRejected(f"join must be ON {ca}.parent = <main table alias>.name, and the main table must be in the query")

    # columns
    aliases = {a.alias.lower(): a.this for a in tree.expressions if isinstance(a, exp.Alias)}
    alias_refs = []  # aliases used inside GROUP BY / HAVING / ORDER BY expressions
    multi = len(inst) > 1
    for c in tree.find_all(exp.Column):
        if isinstance(c.this, exp.Star):  # alias.*
            if c.table and c.table not in inst:
                raise SQLRejected(f"unknown table alias `{c.table}`")
            continue
        if c.table:
            if c.table not in inst:
                raise SQLRejected(f"unknown table alias `{c.table}`")
            if c.name not in schema[inst[c.table]]:
                raise SQLRejected(f"unknown column `{c.name}` in `{inst[c.table]}`")
        elif not multi and c.name in schema[next(iter(inst.values()))]:
            continue
        elif c.name.lower() in aliases and isinstance(c.parent, exp.Ordered):
            continue  # a bare ORDER BY term resolves to the select alias first
        elif c.name.lower() in aliases and c.find_ancestor(exp.Group, exp.Having, exp.Order):
            alias_refs.append(c)  # MariaDB could read this as a real (hidden) column: replaced below
        elif multi:
            raise SQLRejected(f"qualify column `{c.name}` with its table alias (e.g. p.{c.name} or c.{c.name})")
        else:
            raise SQLRejected(f"unknown column `{c.name}`")
    for fn in tree.find_all(exp.Anonymous):
        if fn.name.upper() not in ALLOWED_ANON:
            raise SQLRejected(f"function {fn.name} not allowed")
    for c in alias_refs:  # after all checks: the select expressions copied here have been validated
        c.replace(aliases[c.name.lower()].copy())
    today = config.now()   # the database's own clock is in another time zone, so its date and time are never used
    for node in list(tree.find_all(exp.CurrentDate, exp.CurrentTimestamp, exp.Anonymous)):
        if isinstance(node, exp.CurrentDate):
            node.replace(exp.Literal.string(today.strftime("%Y-%m-%d")))
        elif isinstance(node, exp.CurrentTimestamp) or node.name.upper() == "NOW":
            node.replace(exp.Literal.string(today.strftime("%Y-%m-%d %H:%M:%S")))
    for node in tree.walk():
        node = node[0] if isinstance(node, tuple) else node
        node.comments = None
    return tree.sql(dialect="mysql", identify=True)
