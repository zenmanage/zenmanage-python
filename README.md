# Zenmanage Python SDK

[![CI](https://github.com/zenmanage/zenmanage-python/actions/workflows/ci.yml/badge.svg)](https://github.com/zenmanage/zenmanage-python/actions/workflows/ci.yml) [![Version](https://img.shields.io/pypi/v/zenmanage)](https://pypi.org/project/zenmanage/) [![License](https://img.shields.io/github/license/zenmanage/zenmanage-python)](LICENSE) [![Codacy Badge](https://app.codacy.com/project/badge/Grade/66861c5e33c04e208f9a779efedfce14)](https://app.codacy.com/gh/zenmanage/zenmanage-python/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade) [![Coverage](https://img.shields.io/badge/coverage-90%25%2B-brightgreen)](https://github.com/zenmanage/zenmanage-python/actions/workflows/ci.yml)

Add feature flags to your Python application in minutes. Control feature rollouts, A/B test, and manage configurations without deploying code.

## Why Zenmanage?

- Fast: rules cached locally for low-latency evaluation
- Targeted: roll out by user, organization, or custom attributes
- Safe: graceful defaults and typed accessors
- Insightful: optional usage reporting
- Testable: deterministic rollout logic and isolated rule engine

## Installation

```bash
pip install zenmanage
```

Requirements: Python 3.9+

## Key Compatibility

- Supported in Python SDK: case-sensitive server keys prefixed with `srv_`
- Not supported in Python SDK: client keys (`cli_`) and mobile keys (`mob_`) (initialization fails fast)

## Get Started in 60 Seconds

1. Get your server key (`srv_...`) from [zenmanage.com](https://zenmanage.com)
2. Initialize the SDK:

```python
from zenmanage import ConfigBuilder, Zenmanage

zenmanage = Zenmanage(
    ConfigBuilder.create()
    .with_environment_token("srv_your_server_key_here")
    .build()
)
```

3. Check a feature flag:

```python
flag = zenmanage.flags().single("new-dashboard", False)

if flag.is_enabled():
    show_new_dashboard()
else:
    show_old_dashboard()
```

## Common Use Cases

### Async Frameworks (FastAPI, Starlette, etc.)

```python
from zenmanage import AsyncZenmanage, ConfigBuilder, Context

zenmanage = AsyncZenmanage(
    ConfigBuilder.from_environment().build()
)

async def is_enabled_for_user(user_id: str) -> bool:
    context = Context.single("user", user_id)
    flag = await zenmanage.flags().with_context(context).single("new-dashboard", False)
    return flag.is_enabled()
```

Remember to close the async client on shutdown:

```python
await zenmanage.aclose()
```

`aclose()` also finishes the [usage reports](#usage-reporting) still being sent.

### Roll Out a New Feature Gradually

```python
from zenmanage import Context

context = Context.single("user", user_id, user_name)

beta_access = (
    zenmanage.flags()
    .with_context(context)
    .single("beta-program", False)
    .is_enabled()
)

if beta_access:
    enable_beta_features()
```

### A/B Testing

```python
from zenmanage import Attribute, Context

context = Context.single("user", user.id, user.name)
context.add_attribute(Attribute.from_strings("country", [user.country]))
context.add_attribute(Attribute.from_strings("plan", [user.subscription_plan]))

variant = (
    zenmanage.flags()
    .with_context(context)
    .single("checkout-flow", "multi-page")
    .as_string()
)

if variant == "one-page":
    render_one_page_checkout()
else:
    render_multi_page_checkout()
```

### JSON Configuration

```python
# Structured configuration values (both JSON objects and arrays decode to Python dict/list)
theme = zenmanage.flags().single("theme-config", {"mode": "light", "accent": "#4f46e5"}).as_json()

rollout_plan = zenmanage.flags().single("rollout-plan", []).as_json()
```

### Percentage Rollouts

```python
from zenmanage import Context

context = Context.single("user", user_id)

flag = (
    zenmanage.flags()
    .with_context(context)
    .single("new-checkout-flow", False)
)

if flag.is_enabled():
    render_new_checkout()
else:
    render_classic_checkout()
```

How it works:

- Configure rollout percentage (0-100) and salt in Zenmanage
- SDK computes CRC32B bucket from `salt:contextIdentifier`
- Same user always lands in same bucket
- Increasing percentage only adds users, never removes included users
- A percentage below 0 includes nobody, and one above 100 includes everyone with an identifier

A flag the SDK can't read from the rules file, such as one with no `type` or no `target`, is treated
as missing: `single()` serves your default, `all()` leaves it out, and every other flag still
evaluates.

### Use Defaults Across Many Flags

```python
from zenmanage import DefaultsCollection

defaults = DefaultsCollection.from_dict(
    {
        "new-ui": True,
        "api-version": "v2",
        "max-items": 100,
    }
)

flag_manager = zenmanage.flags().with_defaults(defaults)
new_ui = flag_manager.single("new-ui").as_bool()
```

### Fetch All Flags

```python
for flag in zenmanage.flags().all():
    print(flag.key, flag.get_value())
```

## Usage reporting

Each `single()` call reports the flag key, your context and your default, so Zenmanage can show which flags are in use. Reports are sent in the background, with a 5-second timeout, and never delay or fail an evaluation.

The sync client sends them on background threads, and a program that exits normally waits up to 5 seconds for the ones still unsent. The async client sends them as tasks on your event loop, so close it before the loop ends, or the last reports are lost:

```python
await zenmanage.aclose()  # async client
zenmanage.close()         # sync client
```

To wait for the reports and keep using the client, call `flush_usage()`. Do this in a `multiprocessing` worker, or any process that ends without running its exit handlers:

```python
zenmanage.flags().flush_usage()        # sync client
await zenmanage.flags().flush_usage()  # async client
```

Both wait up to 10 seconds by default and return `False` if reports are still unsent. While the API is slow, up to 10,000 reports wait their turn and any beyond that are dropped. Turn reporting off with `with_usage_reporting(False)`.

## Value Types and Coercion

A flag's type is `boolean`, `string`, `number`, or `json`. Each type has a matching accessor: `as_bool()`, `as_string()`, `as_number()`, and `as_json()`. `is_enabled()` is for boolean flags.

Calling the wrong accessor never raises and never converts the value. `as_string()`, `as_number()`, and `as_json()` return their zero values, and `as_bool()` returns `True` for non-boolean flags. This is the same table every Zenmanage SDK follows.

| Flag type | `as_bool()` | `as_string()` | `as_number()` | `as_json()` |
| --- | --- | --- | --- | --- |
| `boolean` | the bool | `""` | `0` | `{}` |
| `string` | `True` | the string | `0` | `{}` |
| `number` | `True` | `""` | the number | `{}` |
| `json` | `True` | `""` | `0` | the dict or list |

`as_bool()` returns `True` for every non-boolean flag, even a number set to `0` or a string set to `""`. Use `is_enabled()` when you mean "is this boolean flag on". It returns `False` for any non-boolean flag.

So a `number` flag set to `42` gives `""` from `as_string()`, and a `string` flag set to `"42"` gives `0` from `as_number()`. Use the accessor that matches the flag's type.

## Configuration

```python
import logging

config = (
    ConfigBuilder.create()
    .with_environment_token("srv_your_server_key_here")
    .with_cache_ttl(3600)
    .with_cache_backend("memory")  # memory | filesystem | null
    .with_cache_directory(".cache/zenmanage")  # required for filesystem
    .with_usage_reporting(True)
    .with_api_endpoint("https://api.zenmanage.com")
    .with_logger(logging.getLogger("my-app"))
    .build()
)
```

You can also load from environment variables:

- `ZENMANAGE_ENVIRONMENT_TOKEN`
- `ZENMANAGE_CACHE_TTL`
- `ZENMANAGE_CACHE_BACKEND`
- `ZENMANAGE_CACHE_DIR`
- `ZENMANAGE_ENABLE_USAGE_REPORTING`
- `ZENMANAGE_API_ENDPOINT`

```python
config = ConfigBuilder.from_environment().build()
```

## Cache Backends

- `memory`: default, fastest, process-local
- `filesystem`: durable between process restarts
- `null`: disables caching

Custom cache objects are supported with `with_cache(...)` as long as they implement `get`, `set`, `has`, `delete`, and `clear`.

Rules are stored under the key `zenmanage_rules_v2`. Version 2.2.0 moved them from `zenmanage_rules`, so that a release that can't read hashed identifiers never reads rules that hold them. The first load after upgrading fetches the rules again. If a custom cache or a pre-warmed cache file names the old key, use the new one.

## Hashed identifiers

The rules file can list the identifiers of `context` and `segment` rules as SHA-256 digests instead of the identifiers themselves, so nobody holding a key can read the list of targeted users. The SDK handles this for you: it hashes the identifier of the context you evaluate with and compares digests, and nothing changes in how you call it. The salt is in the file, so hashing keeps the list from being read but doesn't stop anyone confirming an identifier they already have. Rollout percentages still use the identifier as you give it.

## Examples

See [examples/README.md](examples/README.md) for runnable examples:

- simple-flags
- ab-testing
- caching
- context-based-flags
- defaults
- percentage-rollouts
- django-integration
- flask-integration
- fastapi-async

Framework integrations: [docs/FRAMEWORK_INTEGRATIONS.md](docs/FRAMEWORK_INTEGRATIONS.md)

## License

MIT
