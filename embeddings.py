import numpy as np
import requests
import auth
import config
import llm

QUERY_TASK = "Given a web search query, retrieve relevant passages that answer the query"   # the model makers' line: found 43/46 test fields, ours found 41


def _embed(texts):
    for attempt in range(3):   # the proxy is sometimes slow or answers 5xx: try again
        try:
            if config.LLM_VIA_ERP:
                data = auth.llm_relay("embed", {"model": config.EMBED_MODEL, "input": texts})
            else:
                r = requests.post(f"{config.EMBED_API_URL}/v1/embeddings", timeout=300, headers={"Authorization": f"Bearer {config.EMBED_API_KEY}"},
                                  json={"model": config.EMBED_MODEL, "input": texts})
                r.raise_for_status()
                data = r.json()
            break
        except requests.RequestException as e:
            if attempt == 2:
                raise llm.Unavailable(f"Could not get embeddings: tried 3 times and failed. Last error: {e}") from e
    v = np.array([d["embedding"] for d in sorted(data["data"], key=lambda d: d["index"])], dtype="float32")
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v.tolist()


def embed_documents(texts):
    out = []
    for text in texts:   # one at a time: the proxy times out (504) on batches
        out += _embed([text])
    return out


def embed_query(question):
    return _embed([f"Instruct: {QUERY_TASK}\nQuery:{question}"])[0]
