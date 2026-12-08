"""Deploy to the ERP.
  python webpage/deploy.py scripts  -> create/update the Server Scripts: rag_run_sql (read-only SQL) and rag_llm (AI proxy relay)
                               (re-run after changing the API key, RAG_ALLOWED_USERS or the table list)
  python webpage/deploy.py llm      -> update only rag_llm and rag_stt (keeps the key already on the ERP when LLM_API_KEY is empty)
  python webpage/deploy.py doctypes -> create the chat storage DocTypes (existing ones are left as they are)
  python webpage/deploy.py schedule -> create/update the cron script that runs and emails the scheduled reports
  python webpage/deploy.py page     -> push chatbot.* into Web Page 'chat-bot' (original backed up in backup/)
Backend URL baked into the page: env RAG_BACKEND_URL (default http://127.0.0.1:8008)."""
import os, re, sys, requests
BASE = os.path.dirname(os.path.abspath(__file__))   # the webpage folder: everything that is sent to the ERP
sys.path.insert(0, os.path.dirname(BASE))           # config.py is in the project folder above
import config
H = {**config.AUTH, "Content-Type": "application/json"}
U = config.FRAPPE_URL
BACKEND_URL = config.BACKEND_URL


def read(name):
    return open(os.path.join(BASE, name), encoding="utf8").read()


def put_script(name, file, subs=None):
    src = read(file)
    for k, v in (subs or {}).items():
        src = src.replace(k, v)
    body = {"name": name, "script_type": "API", "api_method": name, "allow_guest": 0, "script": src}
    r = requests.put(f"{U}/api/resource/Server Script/{name}", headers=H, json=body)
    if r.status_code == 404:
        r = requests.post(f"{U}/api/resource/Server Script", headers=H, json=body)
    print(name, r.status_code, "" if r.ok else r.text[:300])


def put_llm(api_user):
    """The AI relay script. An empty LLM_API_KEY means: keep the key the ERP script already holds."""
    key = config.LLM_API_KEY
    if not key:
        r = requests.get(f"{U}/api/resource/Server Script/rag_llm", headers=H, timeout=30)
        found = re.search(r"Bearer ([^\s\"']+)", r.json()["data"]["script"]) if r.ok else None
        if not found:
            return print("rag_llm skipped: set LLM_API_KEY in .env for the first deploy")
        key = found.group(1)
    put_script("rag_llm", "rag_llm_server_script.py", {
        "__API_USER__": api_user.lower(), "__LLM_URL__": config.LLM_API_URL, "__LLM_KEY__": key,
        "__ALLOWED_USERS__": repr(sorted(config.ALLOWED_USERS)), "__MODELS__": repr([config.LLM_MODEL, config.EMBED_MODEL])})
    put_script("rag_stt", "rag_stt_server_script.py", {   # the microphone: speech to text with the same key
        "__API_USER__": api_user.lower(), "__LLM_URL__": config.LLM_API_URL, "__LLM_KEY__": key,
        "__ALLOWED_USERS__": repr(sorted(config.ALLOWED_USERS))})


def schedule_script():
    """The cron script, with the same query checks as rag_run_sql copied into it."""
    checks = read("rag_run_sql_server_script.py")
    checks = checks[checks.index("if not sql.lower().startswith"):checks.index('frappe.response["message"]')]
    src = read("rag_schedule_server_script.py")
    for name, value in {"__GUARD__": "\n".join("    " + line if line else line for line in checks.rstrip().splitlines()),
                        "__TABLES__": repr(sorted(t.lower() for t in config.ALLOWED_TABLES)),
                        "__ALLOWED_USERS__": repr(sorted(config.ALLOWED_USERS)), "__TIMEZONE__": config.TIMEZONE}.items():
        src = src.replace(name, value, 1) if name == "__GUARD__" else src.replace(name, value)
    return src


def put_schedule():
    name = "rag_schedule_runner"
    body = {"name": name, "script_type": "Scheduler Event", "event_frequency": "Cron", "cron_format": "*/5 * * * *",
            "script": schedule_script()}
    r = requests.put(f"{U}/api/resource/Server Script/{name}", headers=H, json=body)
    if r.status_code == 404:
        r = requests.post(f"{U}/api/resource/Server Script", headers=H, json=body)
    print(name, r.status_code, "" if r.ok else r.text[:600])


# Chat storage. Only the person who created a record can see it: System Managers deliberately get no row.
# The ERP lets only Administrator use "All"/"Desk User", so a role every chatbot user already has is named.
CHAT_ROLE = "Report Users"
DOCTYPES = {
    "RAG Chat": "chat_id:Data title:Data chat_state:Long_Text summary:Long_Text summarized_upto:Int updated_ts:Float",
    "RAG Message": "chat:Data msg_no:Int msg_role:Data content:Long_Text intent:Data payload:Long_Text question:Long_Text query_sql:Long_Text sent_ts:Float",
    "RAG Share": "from_user:Data from_name:Data kind:Data title:Data messages:Long_Text shared_ts:Float removed:Check",
    "RAG Memory": "memory_text:Long_Text saved_ts:Float",
    "RAG Schedule": "title:Data question:Long_Text query_sql:Long_Text spec:Long_Text chat_state:Long_Text every:Data at_time:Data "
                    "weekday:Int tz:Data run_now:Check last_day:Data last_ts:Float last_chat:Data error:Data",
}


def doctype_body(name, spec):
    fields = []
    for item in spec.split():
        fieldname, kind = item.split(":")
        fields.append({"fieldname": fieldname, "label": fieldname.replace("_", " ").title(), "fieldtype": kind.replace("_", " "),
                       "ignore_xss_filter": 1,   # text is stored exactly as written; the chat page escapes it when showing it
                       "search_index": int(fieldname in ("chat", "updated_ts")),
                       "unique": int(fieldname == "chat_id"), "reqd": int(fieldname in ("chat_id", "chat"))})
    owner_only = {"role": CHAT_ROLE, "if_owner": 1, "read": 1, "write": 1, "create": 1, "delete": 1,
                  "share": int(name == "RAG Share"),   # the sender shares that one record with the admin
                  "report": 0, "export": 0, "print": 0, "email": 0}
    return {"name": name, "module": "Custom", "custom": 1, "track_changes": 0, "fields": fields, "permissions": [owner_only],
            "autoname": "field:chat_id" if name == "RAG Chat" else "hash"}


what = sys.argv[1] if len(sys.argv) > 1 else ""
if what in ("scripts", "script", "llm"):
    who = requests.get(f"{U}/api/method/frappe.auth.get_logged_user", headers=config.AUTH, timeout=30)
    who.raise_for_status()
    api_user = who.json()["message"]
    allowed = sorted(config.ALLOWED_USERS)
    print("maintenance account:", api_user)
    print("allowed users:", ", ".join(allowed) or "every user who can read " + config.DOCTYPE)
    if what != "llm":
        put_script("rag_run_sql", "rag_run_sql_server_script.py", {
            "__TABLES__": repr(sorted(t.lower() for t in config.ALLOWED_TABLES)), "__API_USER__": api_user.lower(),
            "__DOCTYPE__": config.DOCTYPE, "__ALLOWED_USERS__": repr(allowed)})
    if config.LLM_API_URL:
        put_llm(api_user)
elif what == "doctypes":
    for name, spec in DOCTYPES.items():
        if requests.get(f"{U}/api/resource/DocType/{name}", headers=H, timeout=30).ok:
            print(name, "already exists")
            continue
        r = requests.post(f"{U}/api/resource/DocType", headers=H, json=doctype_body(name, spec), timeout=120)
        print(name, r.status_code, "created" if r.ok else r.text[:500])
        r.raise_for_status()
elif what == "schedule":
    put_schedule()
elif what == "page":
    js = read("chatbot.js").replace("__BACKEND_URL__", BACKEND_URL)
    body = {"main_section_html": read("chatbot.html"), "javascript": js, "css": read("chatbot.css")}
    r = requests.put(f"{U}/api/resource/Web Page/{config.PAGE_NAME}", headers=H, json=body)
    print(r.status_code, r.text[:200])
else:
    print(__doc__)
