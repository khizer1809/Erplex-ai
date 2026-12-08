# Source for the "rag_llm" Server Script (type: API, allow_guest=0) on the ERP.
# The AI proxy key lives here, on the ERP, not on the machine that runs the chatbot backend.
# The backend sends {kind: chat | embed, payload: <the OpenAI-style request>}; this script forwards it to the proxy.
# The people on the allowed list (and the maintenance account) may call it, only with the two models, only on the two routes below.
# Limitation: if the call fails, the ERP's Error Log can record the request headers, including the key.
user = frappe.session.user.lower()
if user != "__API_USER__" and user not in __ALLOWED_USERS__:
    frappe.throw("Not permitted")
kind = frappe.form_dict.get("kind")
if kind == "chat":
    path = "/v1/chat/completions"
elif kind == "embed":
    path = "/v1/embeddings"
else:
    frappe.throw("Unknown kind")
payload = frappe.form_dict.get("payload") or "{}"   # already JSON text: forwarded as it is
if json.loads(payload).get("model") not in __MODELS__:
    frappe.throw("Model not allowed")
frappe.response["message"] = frappe.make_post_request(
    "__LLM_URL__" + path,
    headers={"Authorization": "Bearer __LLM_KEY__", "Content-Type": "application/json"},
    data=payload)
