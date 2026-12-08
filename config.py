import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"), override=True)   # the .env next to this file

FRAPPE_URL = os.environ["FRAPPE_URL"]
AUTH = {"Authorization": f"token {os.environ['FRAPPE_API_KEY']}:{os.environ['FRAPPE_API_SECRET']}"}


def _users(name):
    return {u.strip().lower() for u in os.getenv(name, "").split(",") if u.strip()}


ALLOWED_USERS = _users("RAG_ALLOWED_USERS")
ADMINS = _users("RAG_ADMINS")   # who receives shared prompts and chats
CHAT_STORE = os.getenv("CHAT_STORE", "sqlite")   # "erp": chats, memories and shares live in the ERP DocTypes

DOCTYPE = os.getenv("RAG_DOCTYPE")
TABLE = f"tab{DOCTYPE}"
PAGE_NAME = os.getenv("RAG_PAGE")
BACKEND_URL = os.getenv("RAG_BACKEND_URL")  
RATE_LIMIT = 40

CHROMA_DIR = os.path.join(os.path.dirname(__file__), "chroma_db")
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")   # the json files: columns, values, glossary, field descriptions, chunks
COLLECTION = "erp_doctype_metadata"
EMBED_MODEL = os.getenv("EMBED_MODEL")
EMBED_API_URL = os.getenv("EMBED_API_URL", "").rstrip("/")   # the OpenAI-compatible server that makes the embeddings
EMBED_API_KEY = os.getenv("EMBED_API_KEY", "")

LOOKUPS = {"Project": ["project_name", "status", "project_type", "city", "is_active", "custom_business_model", "priority",
                       "expected_start_date", "expected_end_date", "actual_start_date", "actual_end_date",
                       "percent_complete", "custom_project_group", "department", "company", "notes",
                       "list_price", "base_price", "estimated_costing", "total_costing_amount", "total_expense_claim",
                       "total_purchase_cost", "total_sales_amount", "total_billable_amount", "total_billed_amount",
                       "total_consumed_material_cost", "gross_margin", "per_gross_margin"]}

ALLOWED_TABLES = {TABLE, "tabProject", "tabActive City Child Table", "tabQuote Record",
                  "tabCall Status Partner Directory Mod Tracker", "tabDM Info", "tabDeals in Segment Child Table",
                  "tabFollow Up Tracking", "tabMail Details", "tabAccount Manager", "tabProject Module", "tabReference",
                  "tabRemarks History Tracking", "tabPartner Directory Meeting", "tabType of Account Child Table",
                  "tabSupplier Call Tracking", "tabchange log item", "tabOnboarding Scoring Child"}

TIMEZONE = "America/Chicago"


def now():
    return datetime.now(ZoneInfo(TIMEZONE))

FIELD_CHECK_SECONDS = 3600   # how often (at most) the ERP is checked for new fields
MAX_FIELD_CHARS = 10000   # field descriptions in the SQL prompt, so it fits the local model's context
TOP_K = 12
CANDIDATES = 30
RERANK_MODEL = os.getenv("RERANK_MODEL")  

LLM_API_URL = os.getenv("LLM_API_URL", "").rstrip("/")   # the LiteLLM proxy (OpenAI-compatible) that writes every answer
LLM_API_KEY = os.getenv("LLM_API_KEY", "")   # only needed to deploy the ERP relay; with LLM_VIA_ERP the backend never uses it
LLM_VIA_ERP = os.getenv("LLM_VIA_ERP", "0") == "1"   # 1 = AI and embedding calls go through the ERP script rag_llm (the key lives on the ERP)
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-oss-120b-cloud")
MAX_AI_ROWS = 60

# Columns whose real values the bot looks up to match names in a question (e.g. "Robin" -> robin@example.com).
# (table, column) pairs; built into values.json by ingest.py.
VALUE_COLUMNS = [(TABLE, "referred_by"), (TABLE, "account_manager"), (TABLE, "city"), (TABLE, "type_of_main_segment1"),
                 (TABLE, "lead_source"), (TABLE, "referral_type"),("tabCall Status Partner Directory Mod Tracker", "modified_by1"), ("tabProject", "project_name")]
