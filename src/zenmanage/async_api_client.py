"""Async HTTP API client for fetching rules and reporting usage."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional, cast
from urllib.parse import quote

import httpx

from ._version import SDK_VERSION
from .context import Context
from .errors import FetchRulesError, InvalidRulesError
from .rules_cache_key import rules_cache_key
from .types import FlagValue, Logger, RulesResponse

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
MAX_CONCURRENT_USAGE_REPORTS = 8
MAX_PENDING_USAGE_REPORTS = 10_000


class AsyncApiClient:
    def __init__(
        self,
        environment_token: str,
        api_endpoint: str = DEFAULT_API_ENDPOINT,
        logger: Optional[Logger] = None,
        enable_usage_reporting: bool = True,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = api_endpoint.rstrip("/")
        self.rules_cache_key = rules_cache_key(api_endpoint, environment_token)
        self.enable_usage_reporting = enable_usage_reporting
        self.logger = logger
        # Reading the certificates takes most of the time to make a client, so clients share them.
        self._certificates = None if client else httpx.create_ssl_context()
        self.client = client or self._make_client()
        self._own_client = None if client else self.client
        # The client of each event loop. The first loop gets the one that was made here.
        self._unused_clients = [self.client]
        self._clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}

        # Tasks and the semaphore belong to one event loop, so they are made on first use.
        self._usage_loop: Optional[asyncio.AbstractEventLoop] = None
        self._usage_slots: Optional[asyncio.Semaphore] = None
        self._usage_tasks: set[asyncio.Task[None]] = set()

        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-ZEN-API-KEY": environment_token,
            "X-ZEN-CLIENT-AGENT": f"{CLIENT_AGENT}/{SDK_VERSION}",
        }

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, verify=self._certificates or True)

    def _client_for_this_loop(self) -> httpx.AsyncClient:
        """The HTTP client of the event loop that runs this.

        Each has its own, because a connection only works on the event loop it was opened on. A
        client that the SDK didn't make, or that was closed, serves all of them.
        """
        if self.client is not self._own_client or self.client.is_closed:
            return self.client
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None:
            # Those of loops that have ended can't be closed any more, only let go of.
            for other in list(self._clients):
                if other.is_closed():
                    self._clients.pop(other, None)
            try:
                client = self._unused_clients.pop()
            except IndexError:
                client = self._make_client()
            self._clients[loop] = client
        return client

    async def get_rules(self) -> RulesResponse:
        last_error: Optional[Exception] = None

        for attempt in range(MAX_RETRIES):
            try:
                if attempt > 0:
                    delay = RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
                    self._debug(
                        "Retrying rules request",
                        extra={"attempt": attempt + 1, "delay": delay},
                    )
                    await asyncio.sleep(delay)

                cdn_url = await self._get_cdn_rules_url()
                response = await self._client_for_this_loop().get(
                    cdn_url,
                    headers={"Accept": "application/json"},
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
                httpx.HTTPError,
                ValueError,
                FetchRulesError,
                InvalidRulesError,
            ) as error:
                last_error = error
                self._warning(
                    "Failed to fetch rules",
                    extra={"attempt": attempt + 1, "error": str(error)},
                )
                if isinstance(error, FetchRulesError) and error.status_code in REJECTION_STATUSES:
                    raise

        status_code = last_error.status_code if isinstance(last_error, FetchRulesError) else None
        raise FetchRulesError(
            f"Failed to fetch rules after {MAX_RETRIES} attempts: {last_error}", status_code
        )

    async def report_usage(
        self,
        key: str,
        context: Optional[Context] = None,
        default_value: Optional[FlagValue] = None,
    ) -> None:
        """Start a usage report. It is sent in the background and never raises."""
        self.start_usage_report(key, context, default_value, asyncio.get_running_loop())

    def start_usage_report(
        self,
        key: str,
        context: Optional[Context],
        default_value: Optional[FlagValue],
        home_loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Start a usage report from code that can't await, such as the read of a flag's value.

        It is sent on ``home_loop``, also when the read is on a thread of its own or on another
        event loop, so ``flush_usage()`` there waits for it. When that loop has ended, the report
        goes out on the loop of the read, and without one it is dropped.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not home_loop and home_loop.is_running():
            home_loop.call_soon_threadsafe(
                self.start_usage_report, key, context, default_value, home_loop
            )
            return
        if loop is None:
            self._debug("Usage report dropped", extra={"key": key})
            return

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

        if loop is not self._usage_loop or self._usage_slots is None:
            self._usage_loop = loop
            self._usage_slots = asyncio.Semaphore(MAX_CONCURRENT_USAGE_REPORTS)
            self._usage_tasks = set()

        # A stalled API must not grow this without limit.
        if len(self._usage_tasks) >= MAX_PENDING_USAGE_REPORTS:
            self._debug("Usage report dropped", extra={"key": key})
            return

        # The headers are built above, so a context changed after this call can't change the report.
        task = loop.create_task(self._send_usage(key, url, headers, self._usage_slots))
        self._usage_tasks.add(task)
        task.add_done_callback(self._usage_tasks.discard)

    async def flush_usage(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> bool:
        """Wait for the reports started so far. False means ``timeout`` seconds passed first."""
        # Reports that other threads handed to this loop become tasks first.
        await asyncio.sleep(0)
        if asyncio.get_running_loop() is not self._usage_loop or not self._usage_tasks:
            return True
        _, unfinished = await asyncio.wait(set(self._usage_tasks), timeout=timeout)
        return not unfinished

    async def _send_usage(
        self, key: str, url: str, headers: dict[str, str], slots: asyncio.Semaphore
    ) -> None:
        # The limit leaves connections in the pool for rules requests.
        async with slots:
            try:
                client = self._client_for_this_loop()
                await client.post(url, headers=headers, timeout=USAGE_TIMEOUT_SECONDS)
            except Exception as error:
                self._debug("Failed to report usage", extra={"key": key, "error": str(error)})

    async def _get_cdn_rules_url(self) -> str:
        url = f"{self.base_url}{RULES_PATH}"
        response = await self._client_for_this_loop().get(url, headers=self.headers)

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

    async def aclose(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> None:
        await self.flush_usage(timeout)
        # What is left ran out of time, or was started while this waited.
        if asyncio.get_running_loop() is self._usage_loop:
            unfinished = set(self._usage_tasks)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        # From here on every event loop gets this one, which is closed.
        self.client = self._client_for_this_loop()
        self._clients.clear()
        await self.client.aclose()

    def _is_valid_metadata_response(self, data: Any) -> bool:
        if not isinstance(data, dict):
            return False

        payload = data.get("data")
        if not isinstance(payload, dict):
            return False

        return "cdn" in payload and "path" in payload

    def _is_valid_rules_response(self, data: Any) -> bool:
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
