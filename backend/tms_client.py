import os
import time
import random
import threading

import httpx
from dotenv import load_dotenv

load_dotenv()


class TMSClient:
    def __init__(self):
        self.base_url = os.getenv("TMS_BASE_URL", "").rstrip("/")
        self.api_key = os.getenv("TMS_API_KEY")

        if not self.base_url or not self.api_key:
            raise RuntimeError("TMS configuration is missing")

        self.client = httpx.Client(
            timeout=25,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json"
            }
        )

        self.last_request_time = 0
        self.rate_lock = threading.Lock()

    def _wait_for_rate_limit(self):
        # Maximum 30 requests per minute per key.
        # We use a little extra spacing for safety.
        with self.rate_lock:
            elapsed = time.monotonic() - self.last_request_time
            wait = max(0, 2.1 - elapsed)

            if wait:
                time.sleep(wait)

            self.last_request_time = time.monotonic()

    def request(self, method, path, params=None,
                payload=None, idempotency_key=None):

        method = method.upper()

        if method not in ("GET", "HEAD") and not idempotency_key:
            raise ValueError("Every TMS write needs an Idempotency-Key")

        headers = {}

        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        url = f"{self.base_url}{path}"

        for attempt in range(5):
            self._wait_for_rate_limit()

            try:
                response = self.client.request(
                    method,
                    url,
                    params=params,
                    json=payload,
                    headers=headers
                )

                if response.status_code == 429:
                    delay = response.headers.get("Retry-After", "5")
                    try:
                        delay = float(delay)
                    except ValueError:
                        delay = 5

                    if attempt == 4:
                        response.raise_for_status()

                    time.sleep(min(delay, 60))
                    continue

                if response.status_code >= 500:
                    if attempt == 4:
                        response.raise_for_status()

                    time.sleep((2 ** attempt) + random.uniform(0, 0.5))
                    continue

                response.raise_for_status()

                if not response.content:
                    return {}

                return response.json()

            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt == 4:
                    raise RuntimeError(
                        "TMS response unavailable after retries; "
                        "write outcome may be unknown"
                    )

                time.sleep((2 ** attempt) + random.uniform(0, 0.5))

        raise RuntimeError("TMS request failed")

    def get_ndr_page(self, page=1, status="open"):
        return self.request(
            "GET",
            "/v1/ndr",
            params={
                "status": status,
                "page": page,
                "per_page": 50
            }
        )

    def close(self):
        self.client.close()