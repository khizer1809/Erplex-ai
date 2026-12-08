# Source for the "rag_stt" Server Script (type: API, allow_guest=0) on the ERP: speech to text for the chat page's microphone.
# The page sends {audio: <the recording, one character per byte>, kind: webm | ogg | mp4 | wav}; this forwards it to Whisper
# on the AI proxy and returns the words. Nothing is stored. The key stays here, on the ERP.
# Limitation: if the call fails, the ERP's Error Log can record the request headers, including the key.
user = frappe.session.user.lower()
if user != "__API_USER__" and user not in __ALLOWED_USERS__:
    frappe.throw("Not permitted")
audio = frappe.form_dict.get("audio") or ""
kind = frappe.form_dict.get("kind")
if kind not in ("webm", "ogg", "mp4", "wav"):
    frappe.throw("Unknown kind of recording")
if not audio or len(audio) > 3000000:
    frappe.throw("The recording is empty or too long")
mark = "----rag-stt-7f3a9c1e5b2d4806a1c4"
head = ""
# words this business uses, so that "quote status" is not heard as "bitstatus"
words = ("A question about partner reports: quote status, quotes requested, quotes received, contact status, call status, "
         "Discussed, NIS, NR and VM, YTD, account manager, type of main segment, lead source, organisation name, Catering, SECURITY.")
for name, value in (("model", "whisper"), ("language", "en"), ("prompt", words)):
    head = head + "--" + mark + "\r\nContent-Disposition: form-data; name=\"" + name + "\"\r\n\r\n" + value + "\r\n"
head = head + "--" + mark + "\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech." + kind + "\"\r\n"
head = head + "Content-Type: audio/" + kind + "\r\n\r\n"
body = (head + audio + "\r\n--" + mark + "--\r\n").encode("latin-1")   # back to the recorded bytes
result = frappe.make_post_request(
    "__LLM_URL__/v1/audio/transcriptions",
    headers={"Authorization": "Bearer __LLM_KEY__", "Content-Type": "multipart/form-data; boundary=" + mark},
    data=body)
frappe.response["message"] = (result or {}).get("text") or ""
