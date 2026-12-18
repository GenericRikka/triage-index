"""Conservative HTTPS JSON transport. No retries or access-control workarounds."""
import json
import http.client
import time
import urllib.error
import urllib.parse
import urllib.request

class ApiError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ApiError(f"HTTP {code}: redirect refused (check upstream API endpoint)")

class Client:
    def __init__(self, delay=1.0, timeout=30):
        self.delay = delay
        self.timeout = timeout
        self._last = None
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, url, params=None, data=None, headers=None):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ApiError("Only HTTPS API endpoints without embedded credentials are accepted")
        host = parsed.hostname
        if params:
            url += ("&" if parsed.query else "?") + urllib.parse.urlencode(params, doseq=True)
        if self._last is not None:
            time.sleep(max(0, self.delay - (time.monotonic() - self._last)))
        self._last = time.monotonic()
        h = {"Accept": "application/json", "User-Agent": "triage-index/0.2 (unofficial FreeBSD triage prototype)"}
        h.update(headers or {})
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
            h["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=h, method="POST" if body is not None else "GET")
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                raw = response.read(32 * 1024 * 1024 + 1)
                if len(raw) > 32 * 1024 * 1024:
                    raise ApiError(f"{host}: response exceeds 32 MiB")
                try:
                    value = json.loads(raw)
                except (UnicodeError, ValueError):
                    raise ApiError(f"{host}: non-JSON response (possible login/challenge page); stop and check access") from None
                return value, dict(response.headers.items())
        except urllib.error.HTTPError as e:
            hint = " (rate limit or access restriction; check authorization, do not bypass)" if e.code in (401, 403, 429) else ""
            retry = e.headers.get("Retry-After") if e.headers else None
            if retry and retry.isdecimal():
                hint += f"; retry after {retry} seconds"
            raise ApiError(f"{host}: HTTP {e.code}{hint}", status=e.code) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            raise ApiError(f"{host}: connection or timeout error") from None

    def get(self, url, params=None, headers=None):
        return self.request(url, params=params, headers=headers)

    def post(self, url, data, headers=None):
        return self.request(url, data=data, headers=headers)
