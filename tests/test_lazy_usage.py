"""A flag from ``all()`` reports usage once, when its value is first read."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator
from unittest.mock import patch

import httpx
import pytest

from zenmanage import (
    AsyncZenmanage,
    ConfigBuilder,
    Attribute,
    Context,
    DefaultsCollection,
    Flag,
    InMemoryCache,
    Zenmanage,
)
from zenmanage.api_client import ApiClient
from zenmanage.errors import FetchRulesError
from zenmanage.flag_manager import FlagManager
from zenmanage.rule_store import CACHE_KEY


def _flag(key: str, **value: Any) -> dict[str, Any]:
    return {
        "version": "1",
        "type": next(iter(value)),
        "key": key,
        "name": key,
        "target": {"value": {"value": value}},
        "rules": [],
    }


RULES = {"version": "1", "flags": [_flag("text", string="hello"), _flag("switch", boolean=True)]}

READS: dict[str, Callable[[Flag], object]] = {
    "is_enabled": Flag.is_enabled,
    "as_bool": Flag.as_bool,
    "as_string": Flag.as_string,
    "as_number": Flag.as_number,
    "as_json": Flag.as_json,
    "get_value": Flag.get_value,
}


def _builder(usage_reporting: bool = True) -> ConfigBuilder:
    cache = InMemoryCache()
    cache.set(CACHE_KEY, json.dumps(RULES), 60)
    return (
        ConfigBuilder.create()
        .with_environment_token("srv_test")
        .with_cache(cache)
        .with_usage_reporting(usage_reporting)
    )


@pytest.fixture
def sent() -> Iterator[list[dict[str, Any]]]:
    """The requests for usage the clients send."""
    requests: list[dict[str, Any]] = []

    def post(_self: object, url: str, headers: dict[str, str], timeout: float) -> None:
        requests.append({"url": url, "headers": headers})

    async def async_post(_self: object, url: str, headers: dict[str, str], timeout: float) -> None:
        requests.append({"url": url, "headers": headers})

    with (
        patch("requests.Session.post", post),
        patch.object(httpx.AsyncClient, "post", async_post),
    ):
        yield requests


def _text(flags: list[Flag]) -> Flag:
    return next(flag for flag in flags if flag.key == "text")


def _paths(sent: list[dict[str, Any]]) -> list[str]:
    return [request["url"].split("/v1/flags/")[1] for request in sent]


@pytest.mark.parametrize("name", READS)
def test_each_way_to_read_the_value_reports(name: str, sent: list[dict[str, Any]]) -> None:
    manager = Zenmanage(_builder().build()).flags()

    READS[name](_text(manager.all()))

    assert manager.flush_usage()
    assert _paths(sent) == ["text/usage"]


def test_nothing_else_reports(sent: list[dict[str, Any]]) -> None:
    manager = Zenmanage(_builder().build()).flags()

    first, second = _text(manager.all()), _text(manager.all())

    assert first == second
    assert repr(first) == repr(second)
    assert dataclasses.asdict(first)["key"] == "text"
    assert first.to_dict() == second.to_dict()
    assert (first.key, first.name, first.type, first.version) == ("text", "text", "string", "1")
    assert first.target and first.has_readable_value()
    assert manager.flush_usage()
    assert sent == []


def test_a_flag_reports_once_on_any_thread_and_each_all_starts_over(
    sent: list[dict[str, Any]],
) -> None:
    manager = Zenmanage(_builder().build()).flags()
    flag = _text(manager.all())

    with ThreadPoolExecutor(16) as pool:
        assert set(pool.map(lambda _: flag.as_string(), range(200))) == {"hello"}
    assert manager.flush_usage()
    assert _paths(sent) == ["text/usage"]

    _text(manager.all()).as_string()
    assert manager.flush_usage()
    assert _paths(sent) == ["text/usage"] * 2


def test_copies_share_the_report_and_a_pickled_flag_sends_none(sent: list[dict[str, Any]]) -> None:
    manager = Zenmanage(_builder().build()).flags()
    flag = _text(manager.all())

    # What the report is replaced with when the flag is pickled: nothing to send elsewhere.
    assert flag._unreported_usage is not None
    rebuild, arguments = flag._unreported_usage.__reduce__()
    assert rebuild(*arguments) is None

    for copied in (copy.deepcopy(flag), copy.copy(flag), flag):
        assert copied.as_string() == "hello"
    assert manager.flush_usage()
    assert _paths(sent) == ["text/usage"]


def test_the_report_is_the_one_single_sends(sent: list[dict[str, Any]]) -> None:
    fallback = {"limit": 1}
    defaults = DefaultsCollection.from_dict({"text": fallback})
    context = Context("user", identifier="u-1")
    manager = (
        Zenmanage(_builder().build())
        .flags()
        .with_context(context)
        .with_defaults(defaults)
    )
    flag = _text(manager.all())
    manager.single("text").as_string()
    defaults.set("text", "changed later")
    fallback["limit"] = 2
    context.add_attribute(Attribute.from_strings("plan", ["pro"]))

    flag.as_string()

    assert manager.flush_usage()
    assert len(sent) == 2
    assert sent[0] == sent[1]
    assert json.loads(sent[1]["headers"]["X-ZEN-DEFAULT-VALUE"]) == {"text": {"limit": 1}}


def test_flags_from_the_defaults_report(sent: list[dict[str, Any]]) -> None:
    client = Zenmanage(_builder().with_cache(InMemoryCache()).build())
    defaults = DefaultsCollection.from_dict({"limit": 5})
    with patch.object(ApiClient, "get_rules", side_effect=FetchRulesError("down")):
        (flag,) = client.flags().with_defaults(defaults).all()

    assert flag.as_number() == 5

    assert client.flags().flush_usage()
    assert _paths(sent) == ["limit/usage"]


def test_nothing_is_sent_when_usage_reporting_is_off(sent: list[dict[str, Any]]) -> None:
    manager = Zenmanage(_builder(usage_reporting=False).build()).flags()

    assert _text(manager.all()).as_string() == "hello"
    assert manager.flush_usage()
    assert sent == []


def test_a_report_that_raises_does_not_fail_the_read(caplog: pytest.LogCaptureFixture) -> None:
    client = Zenmanage(_builder().with_logger(logging.getLogger("lazy")).build())
    with (
        caplog.at_level(logging.DEBUG, "lazy"),
        patch.object(FlagManager, "report_usage", side_effect=RuntimeError("no threads")) as report,
    ):
        flag = _text(client.flags().all())
        assert [flag.as_string(), flag.as_string()] == ["hello", "hello"]

    assert report.call_count == 1
    assert "no threads" in caplog.text


@pytest.mark.asyncio
async def test_async_flags_report_when_read(sent: list[dict[str, Any]]) -> None:
    client = AsyncZenmanage(_builder().build())
    manager = client.flags().with_context(Context("user", identifier="u-1"))
    flag = _text(await manager.all())
    assert await manager.flush_usage()
    assert sent == []

    assert [flag.as_string(), flag.as_string()] == ["hello", "hello"]

    assert await manager.flush_usage()
    assert _paths(sent) == ["text/usage"]
    await manager.single("text")
    assert await manager.flush_usage()
    assert sent[0] == sent[1]
    await client.aclose()


@pytest.mark.asyncio
async def test_an_async_flag_read_on_another_thread_reports(sent: list[dict[str, Any]]) -> None:
    client = AsyncZenmanage(_builder().build())
    flag = _text(await client.flags().all())

    assert await asyncio.to_thread(flag.as_string) == "hello"

    assert await client.flags().flush_usage()
    assert _paths(sent) == ["text/usage"]
    await client.aclose()


@pytest.mark.asyncio
async def test_an_async_flag_read_on_another_loop_reports_on_its_own(
    sent: list[dict[str, Any]],
) -> None:
    client = AsyncZenmanage(_builder().build())
    flag = _text(await client.flags().all())

    async def read() -> str:
        return flag.as_string()

    assert await asyncio.to_thread(asyncio.run, read()) == "hello"

    assert await client.flags().flush_usage()
    assert _paths(sent) == ["text/usage"]
    await client.aclose()


def test_an_async_flag_read_after_its_loop_ended_still_has_its_value(
    sent: list[dict[str, Any]],
) -> None:
    client = AsyncZenmanage(_builder().build())
    flag = _text(asyncio.run(client.flags().all()))

    assert flag.as_string() == "hello"
    assert sent == []


@pytest.mark.asyncio
async def test_async_sends_nothing_when_usage_reporting_is_off(sent: list[dict[str, Any]]) -> None:
    client = AsyncZenmanage(_builder(usage_reporting=False).build())

    assert _text(await client.flags().all()).as_string() == "hello"
    assert await client.flags().flush_usage()
    assert sent == []
    await client.aclose()
