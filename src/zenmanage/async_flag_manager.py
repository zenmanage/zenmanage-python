"""Async feature flag manager for loading, caching, and evaluating flags."""

from __future__ import annotations

import asyncio
from typing import Optional, Union

from .async_api_client import FLUSH_TIMEOUT_SECONDS, AsyncApiClient
from .cache import AsyncCache, Cache
from .context import Context
from .flag import Flag
from .flag_manager_base import BaseFlagManager
from .rule_engine import RuleEngine
from .rule_store import AsyncRuleStore
from .types import FlagValue, Logger


class AsyncFlagManager(BaseFlagManager):
    def __init__(
        self,
        api_client: AsyncApiClient,
        cache: Union[Cache, AsyncCache],
        rule_engine: RuleEngine,
        cache_ttl: int,
        logger: Optional[Logger] = None,
    ) -> None:
        super().__init__(rule_engine, logger)
        self._api_client = api_client
        # Every copy has the same store, so they share the rules and each load of them.
        self._rules = AsyncRuleStore(api_client, cache, cache_ttl, logger)

    async def all(self) -> list[Flag]:
        """Evaluate every flag.

        When the rules can't be loaded and there are none from before, these are the defaults of
        ``with_defaults()``, or an empty list without any.

        The call itself reports no usage. Each flag reports it the first time its value is read.
        """
        flags = self._served_flags(await self._rules.current())
        loop = asyncio.get_running_loop()

        def report(
            key: str, context: Optional[Context], default_value: Optional[FlagValue]
        ) -> None:
            self._api_client.start_usage_report(key, context, default_value, loop)

        return self._reporting_when_read(flags, report)

    async def single(self, key: str, default_value: Optional[FlagValue] = None) -> Flag:
        """Evaluate one flag.

        A flag that is missing is served ``default_value``, or else the default for it from
        ``with_defaults()``. Without either, this raises ``EvaluationError``.
        """
        effective_default = self._resolve_effective_default(key, default_value)
        state = await self._rules.current()

        flag = self._served_flag(state, key)
        if flag is None:
            if effective_default is None:
                raise self._not_found(state, key)
            flag = self._create_flag_from_default(key, effective_default)

        await self.report_usage(key, self._usage_context(), effective_default)
        return flag

    async def report_usage(
        self,
        key: str,
        context: Optional[Context] = None,
        default_value: Optional[FlagValue] = None,
    ) -> None:
        await self._api_client.report_usage(key, context, default_value)

    async def flush_usage(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> bool:
        """Wait for unsent usage reports. False means ``timeout`` seconds passed first.

        Reports go out as background tasks, so call this (or ``AsyncZenmanage.aclose()``) before
        the event loop ends.
        """
        return await self._api_client.flush_usage(timeout)

    async def refresh_rules(self) -> None:
        """Load the rules from the API now, for this manager and every copy of it.

        The request is made after this was called, so a load that is in progress is waited for
        first. If it fails this raises, and evaluations go on with the rules they had.
        """
        await self._rules.refresh()
