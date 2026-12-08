import contextlib
import contextvars
import json
import logging
import os
import requests
import config

CALLER = contextvars.ContextVar("caller", default=None)   # whose ERP session the AI calls use
SESSIONS = {}  

audit = logging.getLogger("query_audit")
_handler = logging.FileHandler(os.path.join(config.DATA_DIR, "query_audit.log"), encoding="utf8", delay=True)
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
audit.addHandler(_handler)
audit.setLevel(logging.INFO)


class LoginFailed(Exception):
    pass


class SessionExpired(Exception):
    pass


class NotPermitted(Exception):
    pass


def allowed(user: str) -> bool:
    return user.lower() in config.ALLOWED_USERS 


def erp_login(username: str, password: str) -> dict:
    s = requests.Session() 
    signed_in = False
    try:
        r = s.post(f"{config.FRAPPE_URL}/api/method/login", data={"usr": username, "pwd": password}, timeout=30)
        if r.status_code != 200:
            raise LoginFailed("Incorrect username or password")
        who = s.get(f"{config.FRAPPE_URL}/api/method/frappe.auth.get_logged_user", timeout=30).json().get("message")
        if not who or who == "Guest":
            raise LoginFailed("Incorrect username or password")
        if not allowed(who):   
            raise LoginFailed("Your account is not allowed to use the chatbot")
        signed_in = True
        return {"user": who.lower(), "full_name": r.json().get("full_name") or who, "cookies": s.cookies.get_dict()}
    except requests.RequestException as e:
        print("sign-in could not reach the ERP:", e)
        raise LoginFailed("The ERP could not be reached. Try again shortly")
    finally:
        if not signed_in:
            erp_logout(s.cookies.get_dict())   


def erp_logout(cookies: dict):
    try:
        requests.get(f"{config.FRAPPE_URL}/api/method/logout", cookies=cookies, timeout=15)
    except requests.RequestException as e:
        print("ERP sign-out failed:", e)


def run_sql(sql: str, erp: dict = None, timeout: int = 60):
    who = erp["user"] if erp else "api-key"
    credentials = {"cookies": erp["cookies"]} if erp else {"headers": config.AUTH}
    audit.info("user=%s sql=%s", who, " ".join(sql.split()))
    r = requests.post(f"{config.FRAPPE_URL}/api/method/rag_run_sql", timeout=timeout,
                      data={"sql": sql}, **credentials)
    if r.status_code == 200:
        return r.json()["message"]
    audit.info("user=%s FAILED status=%s", who, r.status_code)
    if erp and r.status_code in (401, 403):
        me = requests.get(f"{config.FRAPPE_URL}/api/method/frappe.auth.get_logged_user", cookies=erp["cookies"], timeout=30)
        if me.status_code != 200 or me.json().get("message") in (None, "Guest"):
            raise SessionExpired()
        raise NotPermitted()
    raise RuntimeError(f"ERP rejected query ({r.status_code}): {r.text[:300]}")


@contextlib.contextmanager
def acting_as(erp: dict):
    """AI calls made inside this block run under the signed-in person's ERP session."""
    token = CALLER.set(erp)
    try:
        yield
    finally:
        CALLER.reset(token)


def llm_relay(kind: str, payload: dict, timeout: int = 150):
    erp = CALLER.get()   # None = no one is signed in (rebuilding the search data): the backend's API key
    credentials = {"cookies": erp["cookies"]} if erp else {"headers": config.AUTH}
    r = requests.post(f"{config.FRAPPE_URL}/api/method/rag_llm", timeout=timeout,
                      data={"kind": kind, "payload": json.dumps(payload)}, **credentials)
    if erp and r.status_code in (401, 403):
        me = requests.get(f"{config.FRAPPE_URL}/api/method/frappe.auth.get_logged_user", cookies=erp["cookies"], timeout=30)
        if me.status_code != 200 or me.json().get("message") in (None, "Guest"):
            raise SessionExpired()
        raise NotPermitted()
    r.raise_for_status()
    return r.json()["message"]
