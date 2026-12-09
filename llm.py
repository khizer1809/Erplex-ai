"""Every AI answer comes from the company's LiteLLM proxy (OpenAI-compatible)."""
import time

import requests

import auth
import config


class Busy(RuntimeError):
    """The proxy is over its rate limit."""


class Unavailable(RuntimeError):
    """The AI service did not answer."""


def cloud_chat(messages, temperature=0.2, max_wait=60):
    """The model's reply. Waits and retries when the proxy is busy."""
    err, waited = "", 0
    for attempt in range(4):
        try:
            body = {"model": config.LLM_MODEL, "temperature": temperature, "messages": messages}
            if config.LLM_VIA_ERP:   # the ERP script makes the call (it holds the key)
                return auth.llm_relay("chat", body)["choices"][0]["message"]["content"].strip()
            r = requests.post(f"{config.LLM_API_URL}/v1/chat/completions", timeout=120,
                              headers={"Authorization": f"Bearer {config.LLM_API_KEY}"}, json=body)
            if r.status_code == 429:
                pause = float(r.headers.get("retry-after") or 10)
                if waited + pause > max_wait:
                    raise Busy("the AI proxy is over its rate limit")
                time.sleep(pause)
                waited += pause
                continue
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"].strip()
        except (Busy, auth.SessionExpired, auth.NotPermitted):
            raise
        except Exception as e:
            err = str(e)[:120]
            time.sleep(2)
    raise Unavailable(err or "the AI proxy did not answer")
