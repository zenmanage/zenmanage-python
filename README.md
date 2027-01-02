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

`aclose()` also finishes the [usage reports](#usage-reporting) still being sent, and ends a load of the rules that is in progress.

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

Calling `all()` doesn't report usage. Each flag it returns reports usage the first time you read its value, with `is_enabled()`, `get_value()` or one of the `as_` methods, so only the flags your app reads count as used. Reading the same flag again sends nothing more. The key, name, type and `to_dict()` never report. The loop above reads every value, so it marks every flag as used.

## Loading the rules

The first evaluation loads the rules, and the first one after the cache TTL loads them again. The TTL is an hour unless you set it with `with_cache_ttl()`. Rules that come from the cache are used for the rest of their TTL. With a TTL of 0 the rules never expire, and only `refresh_rules()` replaces them.

The call that loads the rules waits for them. During a reload, all other calls use the old rules and don't wait. There is never more than one load at a time.

A manager and every copy made from it with `with_context()` or `with_defaults()` share the rules, so one load or refresh serves them all. Making a copy for each request costs no request to the API.

`refresh_rules()` always asks the API, with a request made after you called it:

```python
zenmanage.flags().refresh_rules()        # sync client
await zenmanage.flags().refresh_rules()  # async client
```

### When the API can't be reached

- Flags keep the values they had. If there are no rules yet, `single()` serves your default and `all()` returns the entries of your defaults collection, or an empty list without one. Neither raises because a load failed. Only `single()` for a flag with no default raises `EvaluationError`, as it does for any missing flag, and the message gives the reason of the failed load.
- After a failed load, no evaluation asks the API again for 30 seconds, or for the cache TTL if that is shorter. `refresh_rules()` doesn't wait. If it fails it raises, your flags keep the rules they had, and the 30 seconds start again.
- Each failed load logs one warning to your logger that gives the reason, and says if the old rules or your defaults are served. Each of its tries also logs `Failed to fetch rules`.
- An app that restarts uses the rules it last saved, also if they are older than the cache TTL. The API is still asked first. This needs a cache that survives a restart, such as the `filesystem` cache or [Redis](#redis).
- The call that tries again waits for the result. If the API accepts connections but never answers, that takes about 30 seconds: three tries of 10 seconds.

### Time limits and forks

In the sync client, a load runs on the thread of the call that needs it. If a worker's time limit or Ctrl+C interrupts that call, the exception goes to it as usual. That isn't a failed load: nothing is logged, there is no wait, and the next call loads the rules.

A server can load the rules before it forks, as gunicorn does with `--preload`. Each worker starts with those rules and then loads its own.

### Cancellation and event loops

In the async client, a load runs as a task of its own. When a call to `single()`, `all()` or `refresh_rules()` is canceled, it stops at once and the load goes on for the others. A canceled call never counts as a failed load.

You can make the client outside of an event loop, and use it from one `asyncio.run()` after another. It keeps the rules in between. A load that is still running when its loop ends is lost, and the next call starts another. Event loops that run at the same time in several threads share the rules too, but they can't wait for each other's loads. Until there are rules, each can load them.

## Usage reporting

Each `single()` call, and the first read of a flag from `all()`, reports the flag key, your context and your default, so Zenmanage can show which flags are in use. Reports are sent in the background, with a 5-second timeout, and never delay or fail an evaluation.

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
- [Redis](#redis): shared by processes and servers

Custom cache objects are supported with `with_cache(...)` as long as they implement `get`, `set`, `has`, `delete`, and `clear`, as in the `Cache` protocol. The async client also takes a cache whose methods are `async`, as in the `AsyncCache` protocol, and awaits them. It calls synchronous ones on the event loop, so those must not block for long.

The cache keeps the rules for 30 days past the TTL, for a restart while the API can't be reached. A custom cache gets that longer time as the `ttl_seconds` of `set`. It doesn't have to check how old the rules are, because the entry says when the API was asked for them, in the field `zenmanage_asked_at`. An entry without that field, such as a file you put there yourself, counts as new. With a TTL of 0, `set` gets 30 days, and a restart asks the API first and uses the saved rules only when that fails.

Rules are stored under the key `zenmanage_python_rules_v1_<hash>` in every cache. The hash is the first 16 characters of the SHA-256 of `<endpoint>|<server key>`, in lowercase hex, with no slash at the end of the endpoint. So each environment has an entry of its own, and the server key can't be read from it. Versions 2.3.0 and older used `zenmanage_rules_v3`, `zenmanage_rules_v2` and `zenmanage_rules`. The SDK doesn't read or delete those, so the first load after upgrading asks the API. If a custom cache or a pre-warmed cache file names an old key, use the new one.

### Redis

With a Redis, processes on several servers share the rules: one of them asks the API, and the others read what it saved. Install the extra:

```bash
pip install "zenmanage[redis]"
```

```python
from zenmanage import ConfigBuilder, RedisCache, Zenmanage

zenmanage = Zenmanage(
    ConfigBuilder.from_environment()
    .with_cache(RedisCache("redis://localhost:6379/0"))
    .build()
)
```

The async client has a cache of its own, which never blocks the event loop:

```python
from zenmanage import AsyncRedisCache, AsyncZenmanage, ConfigBuilder

cache = AsyncRedisCache("redis://localhost:6379/0")
zenmanage = AsyncZenmanage(ConfigBuilder.from_environment().with_cache(cache).build())

# On shutdown
await zenmanage.aclose()
await cache.aclose()
```

Instead of a URL you can pass a client your app already has: a `redis.Redis` to `RedisCache`, or a `redis.asyncio.Redis` to `AsyncRedisCache`. Your app then closes it. The SDK can't limit how long a `redis.Redis` client waits, so set that on the client, and turn off its retries, because each one waits again:

```python
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

client = redis.Redis.from_url(
    "redis://localhost:6379/0",
    socket_timeout=2,
    socket_connect_timeout=2,
    retry=Retry(NoBackoff(), 0),
)
cache = RedisCache(client)
```

Both caches take these options:

| Option | What it does |
| --- | --- |
| `prefix` | Text in front of the key. None by default. |
| `timeout_seconds` | How long a call to Redis can take. 2 seconds by default. `RedisCache` takes it only with a URL, and applies it to connecting and to each answer. A `socket_timeout` or `socket_connect_timeout` in the URL wins over it. |

- If Redis is down or doesn't answer in time, flags still work: the SDK logs a warning and asks the API. After a call that took too long, that load doesn't use the cache again.
- Several environments can share one Redis, because each has its own entry.
- `clear()` deletes only the entries that cache object has read or written. It never empties your Redis.
- A process keeps its rules in memory until its TTL is over, so a refresh in one process reaches the others when their TTL ends, not at once. For changes to arrive sooner, set a shorter TTL: most loads then only read Redis.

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
