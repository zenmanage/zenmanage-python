"""Main feature flag manager for loading, caching, and evaluating flags."""

from __future__ import annotations

from typing import Optional

from .api_client import FLUSH_TIMEOUT_SECONDS, ApiClient
from .cache import Cache
from .context import Context
from .flag import Flag
from .flag_manager_base import BaseFlagManager
from .rule_engine import RuleEngine
from .rule_store import RuleStore
from .types import FlagValue, Logger


class FlagManager(BaseFlagManager):
    def __init__(
        self,
        api_client: ApiClient,
        cache: Cache,
        rule_engine: RuleEngine,
        cache_ttl: int,
        logger: Optional[Logger] = None,
    ) -> None:
        super().__init__(rule_engine, logger)
        self._api_client = api_client
        # Every copy has the same store, so they share the rules and each load of them.
        self._rules = RuleStore(api_client, cache, cache_ttl, logger)

    def all(self) -> list[Flag]:
        """Evaluate every flag.

        When the rules can't be loaded and there are none from before, these are the defaults of
        ``with_defaults()``, or an empty list without any.

        The call itself reports no usage. Each flag reports it the first time its value is read.
        """
        return self._reporting_when_read(
            self._served_flags(self._rules.current()), self.report_usage
        )

    def single(self, key: str, default_value: Optional[FlagValue] = None) -> Flag:
        """Evaluate one flag.

        A flag that is missing is served ``default_value``, or else the default for it from
        ``with_defaults()``. Without either, this raises ``EvaluationError``.
        """
        effective_default = self._resolve_effective_default(key, default_value)
        state = self._rules.current()

        flag = self._served_flag(state, key)
        if flag is None:
            if effective_default is None:
                raise self._not_found(state, key)
            flag = self._create_flag_from_default(key, effective_default)

        self.report_usage(key, self._usage_context(), effective_default)
        return flag

    def report_usage(
        self,
        key: str,
        context: Optional[Context] = None,
        default_value: Optional[FlagValue] = None,
    ) -> None:
        self._api_client.report_usage(key, context, default_value)

    def flush_usage(self, timeout: Optional[float] = FLUSH_TIMEOUT_SECONDS) -> bool:
        """Wait for unsent usage reports. False means ``timeout`` seconds passed first.

        Reports go out in the background, so call this (or ``Zenmanage.close()``) before a
        process ends without running its exit handlers, such as a ``multiprocessing`` worker.
        """
        return self._api_client.flush_usage(timeout)

    def refresh_rules(self) -> None:
        """Load the rules from the API now, for this manager and every copy of it.

        The request is made after this was called, so a load that is in progress is waited for
        first. If it fails this raises, and evaluations go on with the rules they had.
        """
        self._rules.refresh()
