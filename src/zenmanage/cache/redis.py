"""Redis cache backends, for processes and servers that share the rules.

They need the ``redis`` package: ``pip install "zenmanage[redis]"``. It is imported when a cache is
made, so the rest of the SDK works without it.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Iterator
from typing import TYPE_CHECKING, Any, Optional, TypeVar, Union

from ..errors import ConfigurationError

if TYPE_CHECKING:
    from redis import Redis
    from redis.asyncio import Redis as AsyncRedis

# How long a call to Redis can take, unless the app says otherwise.
DEFAULT_TIMEOUT_SECONDS = 2.0

T = TypeVar("T")


class _RedisCache:
    """What the sync and the async cache share: the names of the entries and how they are read."""

    def __init__(self, prefix: str) -> None:
        _require_redis(type(self).__name__)
        self._prefix = prefix
        # The entries that this cache has read or written, which are the ones it may clear.
        self._names: set[str] = set()

    def _name(self, key: str) -> str:
        name = self._prefix + key
        self._names.add(name)
        return name


class RedisCache(_RedisCache):
    """A cache in Redis for the sync client.

    ``redis`` is a URL or a ``redis.Redis`` client of the app. A call to a URL gives up after
    ``timeout_seconds``, which is 2 by default, unless the URL has a ``socket_timeout`` of its own.
    A client keeps the time limits it was made with.

    Errors are raised. The SDK catches them, logs a warning and asks the API.
    """

    def __init__(
        self,
        redis: Union[str, Redis],
        *,
        prefix: str = "",
        timeout_seconds: Optional[float] = None,
    ) -> None:
        super().__init__(prefix)
        self._url: Optional[str] = None
        self._timeout = DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        self._client: Any = redis
        if isinstance(redis, str):
            self._url = _checked(redis)
            self._client = self._connect(redis)
        elif _is_async_client(redis):
            raise ConfigurationError("RedisCache needs a redis.Redis client, not an asyncio one")
        elif timeout_seconds is not None:
            raise ConfigurationError(
                "timeout_seconds only works with a URL. Set socket_timeout and "
                "socket_connect_timeout on the Redis client instead"
            )

    def _connect(self, url: str) -> Any:
        from redis import Redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        # It tries once, since each retry would have the full time limit again.
        return Redis.from_url(
            url,
            retry=Retry(NoBackoff(), 0),
            socket_timeout=self._timeout,
            socket_connect_timeout=self._timeout,
        )

    def get(self, key: str) -> Optional[str]:
        with _timeouts():
            return _text(self._client.get(self._name(key)))

    def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None:
        with _timeouts():
            self._client.set(self._name(key), value, ex=ttl_seconds)

    def has(self, key: str) -> bool:
        with _timeouts():
            return bool(self._client.exists(self._name(key)))

    def delete(self, key: str) -> None:
        with _timeouts():
            self._client.delete(self._name(key))

    def clear(self) -> None:
        """Delete the entries that this cache has read or written, and nothing else."""
        for name in list(self._names):
            with _timeouts():
                self._client.delete(name)
            self._names.discard(name)

    def close(self) -> None:
        """Close the connections to a URL. A client of the app stays open."""
        if self._url is not None:
            self._client.close()

    def __getstate__(self) -> dict[str, Any]:
        """For ``multiprocessing``. Connections stay behind, and the other process opens its own."""
        if self._url is None:
            return self.__dict__
        return {**self.__dict__, "_client": None}

    def __setstate__(self, attributes: dict[str, Any]) -> None:
        self.__dict__.update(attributes)
        if self._url is not None:
            self._client = self._connect(self._url)


class AsyncRedisCache(_RedisCache):
    """A cache in Redis for the async client, which never blocks the event loop.

    ``redis`` is a URL or a ``redis.asyncio.Redis`` client of the app. Each call gives up after
    ``timeout_seconds``, with either of them.

    Errors are raised. The SDK catches them, logs a warning and asks the API.
    """

    def __init__(
        self,
        redis: Union[str, AsyncRedis],
        *,
        prefix: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(prefix)
        self._timeout = timeout_seconds
        self._url: Optional[str] = None
        self._client: Any = None
        # With a URL, each event loop has a client of its own, because a connection only works on
        # the event loop it was opened on.
        self._clients: dict[asyncio.AbstractEventLoop, Any] = {}
        if isinstance(redis, str):
            self._url = _checked(redis)
        elif _is_async_client(redis):
            self._client = redis
        else:
            raise ConfigurationError("AsyncRedisCache needs a redis.asyncio.Redis client")

    def _connect(self, url: str) -> Any:
        from redis.asyncio import Redis
        from redis.asyncio.retry import Retry
        from redis.backoff import NoBackoff

        return Redis.from_url(url, retry=Retry(NoBackoff(), 0))

    def _client_for_this_loop(self) -> Any:
        if self._url is None:
            return self._client
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None:
            # Those of loops that have ended can't be closed any more, only let go of.
            for other in list(self._clients):
                if other.is_closed():
                    self._clients.pop(other, None)
            client = self._clients[loop] = self._connect(self._url)
        return client

    async def _within_limit(self, call: Awaitable[T]) -> T:
        # It covers connecting too. asyncio has a TimeoutError of its own before Python 3.11.
        try:
            with _timeouts():
                return await asyncio.wait_for(call, self._timeout)
        except asyncio.TimeoutError as error:
            raise TimeoutError(str(error) or _TIMED_OUT) from error

    async def get(self, key: str) -> Optional[str]:
        client = self._client_for_this_loop()
        return _text(await self._within_limit(client.get(self._name(key))))

    async def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None:
        client = self._client_for_this_loop()
        await self._within_limit(client.set(self._name(key), value, ex=ttl_seconds))

    async def has(self, key: str) -> bool:
        client = self._client_for_this_loop()
        return bool(await self._within_limit(client.exists(self._name(key))))

    async def delete(self, key: str) -> None:
        client = self._client_for_this_loop()
        await self._within_limit(client.delete(self._name(key)))

    async def clear(self) -> None:
        """Delete the entries that this cache has read or written, and nothing else."""
        client = self._client_for_this_loop()
        for name in list(self._names):
            await self._within_limit(client.delete(name))
            self._names.discard(name)

    async def aclose(self) -> None:
        """Close the connections to a URL on this event loop. A client of the app stays open."""
        client = self._clients.pop(asyncio.get_running_loop(), None)
        if client is not None:
            await client.aclose()

    def __getstate__(self) -> dict[str, Any]:
        """For ``multiprocessing``. Connections stay behind, and the other process opens its own."""
        return {**self.__dict__, "_clients": {}}


_TIMED_OUT = "Redis didn't answer in time"


def _require_redis(name: str) -> None:
    try:
        import redis  # noqa: F401
    except ImportError as error:
        raise ConfigurationError(
            f"{name} needs the redis package. Install it with: pip install \"zenmanage[redis]\""
        ) from error


def _is_async_client(client: object) -> bool:
    return inspect.iscoroutinefunction(getattr(client, "aclose", None))


def _checked(url: str) -> str:
    """The URL, if it is one that redis-py can read."""
    from redis.connection import parse_url

    try:
        parse_url(url)
    except ValueError:
        # Its text can hold a part of the URL, and that can be the password.
        raise ConfigurationError(
            "The Redis URL can't be read. It starts with redis://, rediss:// or unix://, and "
            "special characters in the password are percent-encoded"
        ) from None
    return url


@contextlib.contextmanager
def _timeouts() -> Iterator[None]:
    """Raise the timeouts of redis-py as ``TimeoutError``, which the SDK knows."""
    from redis.exceptions import TimeoutError as RedisTimeoutError

    try:
        yield
    except RedisTimeoutError as error:
        raise TimeoutError(str(error) or _TIMED_OUT) from error


def _text(value: Union[str, bytes, None]) -> Optional[str]:
    """What is stored, from a client that decodes answers or one that doesn't."""
    return value.decode("utf-8") if isinstance(value, bytes) else value
