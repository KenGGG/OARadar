"""Explicitly authorized proxy for Pending summaries only.

This client is intentionally separate from the local-only enrichment provider.
Neither archive classification nor document parsing can select it implicitly.
"""
from __future__ import annotations

import httpx


class PendingProxyClient:
    def __init__(self, config):
        self.config = config

    def chat(self, system_prompt, user_prompt, *, json_schema=None):
        key = self.config.resolved_key()
        if not key:
            return {"error": "pending_proxy_key_missing", "content": None}
        # Keep the supplied /v1 prefix; never use environment HTTP proxies or
        # follow a redirect carrying the bearer token to another host.
        payload = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": user_prompt}],
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }
        try:
            with httpx.Client(timeout=self.config.timeout_seconds, trust_env=False,
                              follow_redirects=False) as client:
                response = client.post(self.config.base_url + "/chat/completions",
                                       headers={"Authorization": f"Bearer {key}"}, json=payload)
                response.raise_for_status()
                data = response.json()
                content = data["choices"][0]["message"]["content"]
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("empty response")
                return {"content": content, "model": data.get("model", self.config.model), "error": None}
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            # Do not include response bodies, headers or exception text.
            return {"error": "pending_proxy_request_failed", "content": None}
