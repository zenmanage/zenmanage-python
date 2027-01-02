"""HTTP API client for fetching rules and reporting usage."""

from __future__ import annotations

import copy
import json
import os
import time
from functools import partial
from typing import Optional, cast
from urllib.parse import quote, urlsplit

import requests

from ._version import SDK_VERSION
from .context import Context
from .errors import FetchRulesError, InvalidRulesError
from .rules_cache_key import rules_cache_key
from .types import FlagValue, Logger, RulesResponse
from .usage_queue import usage_queue

CLIENT_AGENT = "zenmanage-python"
DEFAULT_API_ENDPOINT = "https://api.zenmanage.com"
RULES_PATH = "/v1/flag-json"
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 0.1
# A bad key, a suspended account or a missing file: asking again can't change the answer.
REJECTION_STATUSES = (401, 403, 404)
REQUEST_TIMEOUT_SECONDS = 10
USAGE_TIMEOUT_SECONDS = 5
FLUSH_TIMEOUT_SECONDS = 10.0


def _describe(error: Exception) -> str:
    """The text of a failed rules request, with the host but not the full address.

    ``requests`` puts the path of the URL in its messages. Whoever has the address of a rules file
    can read it, and an app can show this text to its users.
    """
    if not isinstance(error, requests.RequestException) or isinstance(
        error, requests.exceptions.JSONDecodeError
    ):
        return str(error)

    url = getattr(error.request, "url", None)
    host = urlsplit(url).hostname if isinstance(url, str) else None
    # urllib3 keeps the cause, such as a refused connection, apart from the URL.
    reason = getattr(error.args[0], "reason", None) if error.args else None
    text = type(error).__name__ + (f" (host: {host})" if host else "")
    if reason is None:
        return text
    # One from an app's own session or adapter can have the address too. Then only its type is told.
    return f"{text}: {type(reason).__name__ if '/' in str(reason) else reason}"


class ApiClient:
    def __init__(
        self,
        environment_token: str,
        api_endpoint: str = DEFAULT_API_ENDPOINT,
        logger: Optional[Logger] = None,
        enable_usage_reporting: bool = True,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = api_endpoint.rstrip("/")
        self.rules_cache_key = rules_cache_key(api_endpoint, environment_token)
        self.enable_usage_reporting = enable_usage_reporting
        self.logger = logger
        self.session = session or requests.Session()
        self._own_session = None if session else self.session
        self._session_process = os.getpid()

        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-ZEN-API-KEY": environment_token,
            "X-ZEN-CLIENT-AGENT": f"{CLIENT_AGENT}/{SDK_VERSION}",
        }

    def _session_for_this_process(self) -> requests.Session:
        """The HTTP session, or a copy of it with no open connections in a forked process.

        A server that loads the rules before it forks would share its open connection with every
        worker. A session that the SDK didn't make is kept.
        """
        if self.session is self._own_session and self._session_process != os.getpid():
            self.session = self._own_session = copy.deepcopy(self.session)
            self._session_process = os.getpid()
        return self.session

    def get_rules(self) -> RulesResponse:
        last_error: Optional[Exception] = None

        for attempt in range(MAX_RETRIES):
            try:
                if attempt > 0:
                    delay = RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
                    self._debug(
                        "Retrying rules request",
                        extra={"attempt": attempt + 1, "delay": delay},
                    )
                    time.sleep(delay)

                cdn_url = self._get_cdn_rules_url()
                response = self._session_for_this_process().get(
                    cdn_url,
                    headers={"Accept": "application/json"},
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                if response.status_code >= 400:
                    raise FetchRulesError(
                        f"CDN request failed with status {response.status_code}",
                        response.status_code,
                    )

                data = response.json()
                if not self._is_valid_rules_response(data):
                    raise InvalidRulesError("Invalid response format from CDN")

                return cast(RulesResponse, data)
            except (
                requests.RequestException,
                ValueError,
                FetchRulesError,
                InvalidRulesError,
            ) as error:
                last_error = error
                self._warning(
                    "Failed to fetch rules",
                    extra={"attempt": attempt + 1, "error": _describe(error)},
                )
                if isinstance(error, FetchRulesError) and error.status_code in REJECTION_STATUSES:
                    raise

        status_code = last_error.status_code if isinstance(last_error, FetchRulesError) else None
        reason = _describe(last_error) if last_error else None
        raise FetchRulesError(
            f"Failed to fetch rules after {MAX_RETRIES} attempts: {reason}", status_code
        )

    def report_usage(
        self,
        key: str,
        context: Optional[Context] = None,
        default_value: Optional[FlagValue] = None,
    ) -> None:
        """Queue a usage report. It is sent in the background and never raises."""
        if not self.enable_usage_reporting:
            self._debug("Usage reporting disabled")
            return

        headers = dict(self.headers)
        if context is not None and self._should_send_context(context):
            headers["X-ZEN-CONTEXT"] = json.dumps(context.to_dict())

        if default_value is not None:
            try:
                headers["X-ZEN-DEFAULT-VALUE"] = json.dumps({key: default_value})
            except (TypeError, ValueError) as error:
                self._debug(
                    "Failed to serialize default value",
                    extra={"key": key, "error": str(error)},
                )

        url = f"{self.base_url}/v1/flags/{quote(key, safe='')}/usage"

        # The headers are built above, so a context changed after this call can't change the report.
        if not usage_queue.submit(self, partial(self._send_usage, key, url, headers)):
            self._debug("Usage report dropped", extra={"key": key})

    def flush_usage(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> bool:
        """Wait for queued usage reports. False means ``timeout`` seconds passed first."""
        return usage_queue.flush(timeout, self)

    def close(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> None:
        self.flush_usage(timeout)
        self.session.close()

    def _send_usage(self, key: str, url: str, headers: dict[str, str]) -> None:
        try:
            self._session_for_this_process().post(
                url, headers=headers, timeout=USAGE_TIMEOUT_SECONDS
            )
        except Exception as error:
            self._debug("Failed to report usage", extra={"key": key, "error": str(error)})

    def _get_cdn_rules_url(self) -> str:
        url = f"{self.base_url}{RULES_PATH}"
        response = self._session_for_this_process().get(
            url, headers=self.headers, timeout=REQUEST_TIMEOUT_SECONDS
        )

        if response.status_code >= 400:
            raise FetchRulesError(
                f"API metadata request failed with status {response.status_code}",
                response.status_code,
            )

        try:
            metadata = response.json()
        except ValueError as error:
            raise InvalidRulesError("API response is not valid JSON") from error

        if not self._is_valid_metadata_response(metadata):
            raise InvalidRulesError("API response missing cdn or path fields")

        cdn = metadata["data"]["cdn"]
        path = metadata["data"]["path"]
        if not isinstance(cdn, str) or not isinstance(path, str):
            raise InvalidRulesError("cdn or path fields are not strings")

        if not cdn.startswith("https://"):
            raise InvalidRulesError("CDN URL must use HTTPS")

        return cdn + path

    def _is_valid_metadata_response(self, data: object) -> bool:
        if not isinstance(data, dict):
            return False

        payload = data.get("data")
        if not isinstance(payload, dict):
            return False

        return "cdn" in payload and "path" in payload

    def _is_valid_rules_response(self, data: object) -> bool:
        if not isinstance(data, dict):
            return False
        return isinstance(data.get("version"), str) and isinstance(data.get("flags"), list)

    def _should_send_context(self, context: Context) -> bool:
        return not (
            context.type == "anonymous"
            and context.name is None
            and context.identifier is None
            and len(context.get_attributes()) == 0
        )

    def _debug(self, message: str, extra: Optional[dict[str, object]] = None) -> None:
        if self.logger is not None:
            self.logger.debug(message, extra=extra)

    def _warning(self, message: str, extra: Optional[dict[str, object]] = None) -> None:
        if self.logger is not None:
            self.logger.warning(message, extra=extra)
