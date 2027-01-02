"""The key the rules are saved under, which is the same for every cache (ZEN-2328)."""

from __future__ import annotations

import asyncio
import json

import pytest

from zenmanage import AsyncZenmanage, ConfigBuilder, InMemoryCache, Zenmanage
from zenmanage.rules_cache_key import rules_cache_key

ENDPOINT = "https://api.zenmanage.com"


@pytest.mark.parametrize("endpoint", [ENDPOINT, ENDPOINT + "/", ENDPOINT + "//"])
@pytest.mark.parametrize(
    ("token", "digest"),
    [("srv_test_token", "941a0698b77d0343"), ("cli_test_token", "66b06730c1ffcb45")],
)
def test_the_key(endpoint: str, token: str, digest: str) -> None:
    """Every SDK has these two."""
    assert rules_cache_key(endpoint, token) == f"zenmanage_python_rules_v1_{digest}"


def test_the_key_goes_by_the_configured_endpoint_and_token() -> None:
    cache = InMemoryCache()
    config = (
        ConfigBuilder.create()
        .with_environment_token("srv_one")
        .with_api_endpoint("https://flags.example.com/")
        .with_usage_reporting(False)
        .with_cache(cache)
        .build()
    )
    flag = {
        "version": "fla_1",
        "type": "string",
        "key": "color",
        "name": "color",
        "target": {"value": {"value": {"string": "red"}}},
        "rules": [],
    }
    key = rules_cache_key("https://flags.example.com", "srv_one")
    cache.set(key, json.dumps({"version": "1", "flags": [flag]}), 60)

    assert Zenmanage(config).flags().single("color").as_string() == "red"
    client = AsyncZenmanage(config)
    assert asyncio.run(client.flags().single("color")).as_string() == "red"
