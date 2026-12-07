"""Official GigaChat v1 transport. OAuth credentials never enter the model cache."""
import os
import ssl
from threading import Lock
import time
from uuid import uuid4

import httpx


ULTRA = "GigaChat-3-Ultra"
API = "https://api.giga.chat/v1"
OAUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"


class GigaChatTransport:
    def __init__(self, credentials, timeout):
        context = ssl.create_default_context()
        if bundle := os.getenv("GIGACHAT_CA_BUNDLE_FILE"):
            context.load_verify_locations(bundle)
        self.http = httpx.Client(verify=context, timeout=timeout)
        self.credentials = credentials
        self.token = ""
        self.expires_at = 0
        self.lock = Lock()

    def bearer(self):
        with self.lock:
            if time.time() + 60 >= self.expires_at:
                response = self.http.post(OAUTH, headers={"Authorization": "Basic " + self.credentials,
                                          "RqUID": str(uuid4())},
                                          data={"scope": os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")})
                response.raise_for_status()
                token = response.json()
                self.token = token["access_token"]
                self.expires_at = token["expires_at"] / 1000
            return self.token

    def complete(self, model, messages, temperature, max_tokens):
        start = time.monotonic()
        for attempt in range(6):
            token = self.bearer()
            response = self.http.post(API + "/chat/completions", headers={"Authorization": "Bearer " + token},
                                      json={"model": model, "messages": messages, "temperature": temperature,
                                            "max_tokens": max_tokens, "stream": False})
            if response.status_code == 401 and attempt == 0:
                with self.lock:
                    if token == self.token:
                        self.expires_at = 0
                continue
            if response.status_code in (429, 502, 503, 504) and attempt < 5:
                retry_after = response.headers.get("Retry-After", "")
                time.sleep(min(60, int(retry_after)) if retry_after.isdigit() else min(45, 3 * 2 ** attempt))
                continue
            response.raise_for_status()
            data = response.json()
            choice = data["choices"][0]
            usage = dict(data.get("usage", {}), provider="GigaChat")
            return choice["message"]["content"], usage, time.monotonic() - start, choice.get("finish_reason")
