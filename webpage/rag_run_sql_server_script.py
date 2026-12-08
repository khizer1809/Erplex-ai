# Source for the "rag_run_sql" Server Script (type: API, allow_guest=0) on the ERP.
# Defence in depth: the local backend already validated the SQL; re-check here.
# (Sandbox has no `import`/`re`, so plain string handling only. The __NAMES__ are filled in by deploy.py.)
ALLOWED = __TABLES__
user = frappe.session.user.lower()
if user != "__API_USER__":  # a person: must be on the list (if there is one) and be able to read the DocType
    if __ALLOWED_USERS__ and user not in __ALLOWED_USERS__:
        frappe.throw("Not permitted")
    frappe.db.get_list("__DOCTYPE__", limit_page_length=1)  # raises PermissionError without read access
sql = (frappe.form_dict.get("sql") or "").strip()
if not sql.lower().startswith("select") or ";" in sql or "--" in sql or "/*" in sql or "#" in sql:
    frappe.throw("Only a single plain SELECT is allowed")

# Split the statement into: identifiers in `backticks`, quoted string literals, and the remaining code.
# Each identifier is left in the code as a numbered marker, so table positions can be checked.
idents = []
code = ""
i = 0
n = len(sql)
while i < n:
    ch = sql[i]
    if ch == "`":
        j = sql.find("`", i + 1)
        if j < 0:
            frappe.throw("Unbalanced backtick")
        code = code + " id:" + str(len(idents)) + " "
        idents.append(sql[i + 1:j].lower())
        i = j + 1
    elif ch == "'" or ch == '"':
        j = i + 1
        while j < n:
            if sql[j] == "\\":
                j = j + 2
                continue
            if sql[j] == ch:
                if j + 1 < n and sql[j + 1] == ch:
                    j = j + 2
                    continue
                break
            j = j + 1
        if j >= n:
            frappe.throw("Unbalanced quote")
        code = code + " STR "
        i = j + 1
    else:
        code = code + ch
        i = i + 1

for p in [",", "(", ")"]:
    code = code.replace(p, " " + p + " ")
for p in ["=", "<", ">", "!", "+", "-", "*", "/", "%", ".", "\n", "\t", "\r"]:
    code = code.replace(p, " ")
tokens = code.lower().split()
BANNED = ["union", "into", "outfile", "dumpfile", "sleep", "benchmark", "load_file", "information_schema", "mysql", "sys",
          "performance_schema", "straight_join"]
for t in tokens:
    if t.startswith("tab") or t.startswith("__") or t in BANNED:
        frappe.throw("Query not allowed")
for name in idents:
    if name.startswith("tab") and name not in ALLOWED:
        frappe.throw("Table not allowed")
    if name.startswith("__") or name in BANNED:
        frappe.throw("Query not allowed")

# Every FROM / JOIN must be followed by an allowed table, and comma joins are not allowed.
found = 0
k = 0
while k < len(tokens):
    if tokens[k] == "from" or tokens[k] == "join":
        t = tokens[k + 1] if k + 1 < len(tokens) else ""
        if not t.startswith("id:") or idents[int(t[3:])] not in ALLOWED:
            frappe.throw("Table not allowed")
        # a comma at the same bracket level, before the next clause, would add another table
        depth = 0
        m = k + 2
        while m < len(tokens) and depth >= 0:
            t = tokens[m]
            if t == "(":
                depth = depth + 1
            elif t == ")":
                depth = depth - 1
            elif depth == 0 and t == ",":
                frappe.throw("Comma joins are not allowed")
            elif depth == 0 and t in ["where", "group", "having", "order", "limit"]:
                break
            m = m + 1
        found = found + 1
    k = k + 1
if not found:
    frappe.throw("Query must use an allowed table")
frappe.response["message"] = frappe.db.sql(sql, as_dict=1)
