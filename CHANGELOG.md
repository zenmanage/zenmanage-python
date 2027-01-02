# Changelog

All notable changes to this project are documented in this file.

## Unreleased

- Added Redis caches, for processes and servers that share the rules: `RedisCache` for the sync client and `AsyncRedisCache` for the async one. Each takes a URL or a client of your app, and a `prefix` for its key. A call gives up after 2 seconds, or the `timeout_seconds` you set. With a client of your own, `RedisCache` uses the time limits of that client. Install them with `pip install "zenmanage[redis]"`. The default install doesn't include Redis. (ZEN-1062)
- Added the `AsyncCache` protocol. The async client takes a custom cache whose methods are `async`, and awaits them. Synchronous caches work as before. (ZEN-1062)
- Changed the key the SDK stores its rules under, from `zenmanage_rules_v3` to `zenmanage_python_rules_v1_<hash>`, in every cache. The hash is made from the API endpoint and the server key, so environments that share a cache no longer read each other's rules. **The first load after upgrading asks the API, and rules saved by an older version aren't used in an outage.** The old entry is left alone. A custom cache needs no change unless it names the old key. (ZEN-1062)
- Changed a load whose cache raises `TimeoutError` to leave the cache alone until the next load. Before, it could wait for the time limit of the cache three times in a row. (ZEN-1062)
- Changed `all()`: **a flag it returns now reports usage the first time its value is read.** Before, flags read through `all()` were never reported, so an app that loads every flag at start looked as if it used none. The report is the one `single()` sends, with the context and defaults the manager had when you called `all()`. It is sent once per returned flag, in the background, and only if usage reporting is on. Calling `all()`, reading a flag's key, name or type, `to_dict()`, `==` and `repr()` report nothing. Code that reads the value of every flag now marks every flag as used. (ZEN-1076)
- Fixed a slow load putting older rules back over newer ones that another process saved in the same cache. The SDK reads the cache once more before it saves, and uses the newer rules. (ZEN-2785)
- Fixed old saved rules replacing newer ones in memory when the clock was set back and saving the rules failed. (ZEN-2792)
- Fixed saved rules with a time more than 30 seconds ahead, which a clock that was set back leaves behind, counting as new until that time comes. They are used only when the API can't be reached. (ZEN-2792)

## 2.3.0 - 2026-12-28

- Changed when the rules are loaded: they are loaded again after the cache TTL, which is an hour unless you set it. Before, a manager that had loaded its rules kept them until you called `refresh_rules()` or restarted the app. The first call after the TTL waits for the new rules, and other calls use the old ones in the meantime. Rules read from the cache are used for the rest of their TTL. With a TTL of 0 the rules still never expire. (ZEN-1762)
- Changed copies to share the rules. A manager and every copy made from it with `with_context()` or `with_defaults()` now have one set of rules, so a refresh or reload by one of them reaches all of them, also copies made before. Before, a copy kept the rules it was made with, and a copy made before the first load loaded its own. (ZEN-1762)
- Changed `all()` to no longer raise when the rules can't be loaded. It returns the entries of your defaults collection, typed as `single()` serves them, or an empty list if you have none. If you relied on that error to notice an outage, call `refresh_rules()`, which still raises it. When there are rules, `all()` never adds defaults to them. (ZEN-1762)
- Changed how long the cache keeps the rules: 30 days past the cache TTL. A custom cache now gets that longer time as the `ttl_seconds` of `set`. (ZEN-1762)
- Changed the key the SDK stores its rules under, from `zenmanage_rules_v2` to `zenmanage_rules_v3`. The first load after upgrading fetches the rules once. An app that goes back to 2.2.0 doesn't read the new key, so it never gets rules that were kept past the TTL, which that release would use without loading them again. A custom cache needs no change unless it names the old key. (ZEN-1762)
- Changed what happens when a call to the async client is canceled during a load. Only that call stops. The load goes on, and its rules are used when it works. (ZEN-1762)
- Fixed an app that restarts while the API is down getting your defaults when the rules it had saved were older than the cache TTL. It now uses them. The API is still asked first, and the saved rules are used only when that fails. This needs a cache that survives a restart, such as the `filesystem` cache. (ZEN-1762)
- Fixed every call to `single()` in an outage asking the API again, up to three times, and waiting for it. After a failed load, evaluations now wait 30 seconds before they ask again, or the cache TTL if that is shorter. Until then they use the old rules, or your defaults if there are none. (ZEN-1762)
- Fixed the sync client loading the rules once for each thread that needed the first ones. Callers that need them at the same time now share one load, on either client. A refresh waits for a load in progress before it makes its own request. (ZEN-1762)
- Fixed a failed load logging a warning for every call it served. It now logs one, which says why the load failed and if the old rules or your defaults are served. Each of its tries still logs `Failed to fetch rules`. (ZEN-1762)
- Fixed a custom cache that raises taking the evaluation down with it. The SDK logs a warning and goes on without the cache. (ZEN-1762)
- Fixed the async client failing to load the rules or to send usage reports when it is used from one `asyncio.run()` after another. It reused an open connection of an event loop that had ended. Each event loop now has its own. (ZEN-1762)
- Fixed a forked process using the open connections of its parent, for example a gunicorn worker with `--preload`. It now opens its own. (ZEN-1762)
- Fixed the error of a rules request that can't connect or times out showing the full address of the rules file. Whoever has that address can read the file, and the error can end up in your logs or, through `single()`, in front of your users. It now names only the host. (ZEN-1762)

## 2.2.0 - 2026-12-20

- Added matching of hashed identifiers. The API is starting to list the identifiers of `context` and `segment` rules as SHA-256 digests in the rules file, for every key type, with an `identifier_hash` marker that carries the salt. This release hashes the evaluating context's identifier the same way (SHA-256 of `salt:identifier`, as given, in lowercase hex) and compares digests. A file without the marker behaves exactly as before. Rollouts still bucket on the raw identifier. A context with no identifier, an empty one, or no context at all matches no `context` or `segment` rule, negated ones included. A marker this release can't use (an unknown algorithm, or a salt that is missing, not text or empty) makes every `context` and `segment` rule match nothing and logs one warning; attribute rules, rollouts and flag values still work. The API sends hashed files only to releases that can match them, so older releases keep getting the readable file. (ZEN-2248)
- Changed the key the SDK stores its rules under, from `zenmanage_rules` to `zenmanage_rules_v2`, so an older release never reads rules that hold digests. The first load after upgrading fetches the rules once. A custom cache needs no change unless it names the old key. `RuleEngine.evaluate()` takes an optional third argument, the marker, and `Flag.identifier_hash` carries it.
- Fixed a flag whose value the SDK can't read being served as the first value in it. A string flag whose value is `{"duration": "PT5S"}` made `single()` serve `"PT5S"` instead of your default. Such a flag is now treated as missing: `single()` serves your default and `all()` leaves it out, on the sync and the async client. That also covers a value of another type, a value of the wrong shape, and a json flag whose value is a bare scalar. The value is checked after the rollout and the rules have chosen it, so this holds for the flag's own value, for the value of a rule that matches and for the rollout's value. Only a context that is served such a value is affected: it is not served the rule after it or the flag's own value, and every other context is served as before. A flag with an unreadable own value still serves a readable value from a matching rule or rollout. The flag's key is logged at debug level. (ZEN-2727)
- Fixed a flag with no value of its own and an active rollout being left out of the rules file, so people inside the rollout got your default. That is the state of a flag whose only published value is rolling out, with a `target` of `[]`. A context inside the rollout is now served the rollout value, and `all()` lists the flag. A context outside the rollout gets your default, and `all()` leaves the flag out. A flag with an empty `target` and no readable rollout is still treated as missing. Rules on the flag's own, missing value are not evaluated. (ZEN-2717)
- Fixed a flag with a base value and an active rollout that has no value of its own being left out of the rules file, so everyone got your default. A rollout with no value of its own is now ignored, rules and all, and the base value is served, as in the JavaScript, Java and Kotlin SDKs. A rollout whose value the SDK can't read still makes the flag missing for the people it serves.

## 2.1.2 - 2026-12-14

- Fixed one flag the SDK can't read spoiling the whole rules file, such as a flag with no `type`, no `target` or a `target` of `[]`. Every flag served its default, or `single()` and `all()` raised `TypeError`. That flag is now treated as missing (`single()` serves your default and `all()` leaves it out), every other flag still evaluates, and a cached rules file is kept. The skipped flag's key is logged as a warning. (ZEN-2618)
- Fixed a rollout percentage outside 0 to 100 making `single()` and `all()` raise `ValueError`. Below 0 includes nobody, and above 100 includes everyone with an identifier. `is_in_bucket()` no longer raises for one either. (ZEN-2617)

## 2.1.1 - 2026-12-13

- Fixed rules requests that answer 401, 403 or 404 being retried. The SDK made 3 requests; it now makes one, then uses your defaults. 429, 5xx and network errors still get 3 attempts. (ZEN-2550)
- Fixed `FetchRulesError.status_code` being `None` after the last attempt. It now holds that attempt's HTTP error status. It stays `None` when there was none, such as a network error or an unreadable response.

## 2.1.0 - 2026-12-12

- Fixed usage reports delaying evaluations. `single()` and `report_usage()` waited for the report, up to 10 seconds when the API was slow. Reports are now sent in the background, with a 5-second timeout. (ZEN-2551)
- Added `flush_usage()` on both flag managers, `Zenmanage.close()`, and a `timeout` argument to `AsyncZenmanage.aclose()`, to wait for reports still being sent. The sync client also waits up to 5 seconds for them when the program exits.
- Call `await zenmanage.aclose()` (or `await zenmanage.flags().flush_usage()`) before your event loop ends, or the async client's last reports are lost.

## 2.0.0 - 2026-12-04

- Fixed negated `context` and `segment` rules to be the exact opposite of their positive form whenever there is something to compare. Some flags will evaluate differently after upgrading. (ZEN-2318)
  - `notequal` and `notin` `context` rules now match a context when none of the listed targets applies to its type, for example an organization checked against a list of users. They used to match nothing in that case. A rule whose target list is empty or can't be read still matches nothing.
  - A context whose identifier is `""` is now treated like a context with no identifier: it matches no `context` or `segment` rule. Negated rules used to match it.
- **Breaking:** `Flag.as_string()` and `Flag.as_number()` no longer convert between flag types. Calling the wrong accessor now returns the type's zero value, matching the cross-SDK coercion table and the other Zenmanage SDKs. (ZEN-2294)
  - `as_string()` returns `""` for a `boolean` or `number` flag. It used to return `"True"`, `"False"`, or the number as text (`"42"`).
  - `as_number()` returns `0` for a `boolean` or `string` flag. It used to return `1.0` or `0.0` for a boolean, and the parsed number for a numeric string such as `"42"`.
  - A `json` flag already returned `""` from `as_string()` and now also returns `0` from `as_number()`.
  - Values with no recognized wrapper now follow the PHP SDK. `as_number()` treats a bare bool as `0`, and `as_string()` returns `""` for a dict or list. A bare bool becomes `"1"` or `""`, not `"True"` or `"False"`.
  - To migrate, call the accessor that matches the flag's type, or convert the value yourself, for example `str(flag.get_value())` to keep the old text of a number or boolean, or `float(flag.as_bool())` for a boolean flag as a number.
  - `as_bool()`, `as_json()`, and `is_enabled()` are unchanged.

## 1.2.2 - 2026-11-29

- Fixed `segment` rules so every member of the segment counts. `equal` matched only the first member, and `notequal` matched every other member of the segment. `notequal` and `notin` now also match when the segment is empty or has no member of the context's type. A rule whose member list is missing or can't be read matches nothing. `context` rules are unchanged.

## 1.2.1 - 2026-10-30

- Fixed `Flag.as_string()` to return `""` for a `json`-typed flag instead of stringifying the decoded dict/list, matching the documented cross-SDK coercion contract. (ZEN-1750)
- Fixed `Flag.as_bool()` to return `True` unconditionally for `number`/`string`/`json`-typed flags, per the same contract. It previously returned the raw truthiness of the underlying value (e.g. `False` for a number flag set to `0`, a string flag set to `""`, or an empty json `{}`/`[]`) — a pre-existing gap unrelated to json support specifically. (ZEN-1750)
- Fixed `single()` (sync and async) to fall back to the caller-provided default (inline value or `DefaultsCollection` entry) when the rules fetch fails outright, e.g. an invalid or unreachable environment key — previously the fetch error propagated to the caller instead of falling back, unlike the reference PHP SDK. When no default is available either, the resulting `EvaluationError` now chains the original `FetchRulesError`/`InvalidRulesError` as its cause, so a rules-load failure isn't indistinguishable from a genuinely missing flag key. (ZEN-1751)

## 1.2.0 - 2026-09-24

- Added the `json` flag type: `Flag.as_json()` returns the decoded value (a `dict` or `list`) for a `json`-typed flag. Like `as_bool()`/`as_string()`/`as_number()`, calling it on a flag of a different type returns a safe zero value (`{}`) rather than attempting a lossy conversion. `dict`/`list` default values passed to `single()` or `DefaultsCollection` are now typed as `json` instead of being stringified.

## 1.1.3 - 2026-09-23

- Fixed `single()`/`all()` (sync and async) to gracefully degrade a flag whose `type` this SDK release doesn't recognize (e.g. a future `json` flag type) instead of mis-parsing its value wrapper into garbage. `single()` now falls back to the caller's default (inline value or `DefaultsCollection` entry), matching the existing "flag not found" behavior, and `all()` skips the unrecognized flag while still returning every other flag unaffected. A warning is logged once per flag key via the configured logger. This was already tolerant of unrecognized types at the parsing layer (no exception was ever raised), but `as_string()`/`get_value()`/`as_number()` on an unrecognized-type flag previously returned a stringified/garbage representation of the raw value instead of the caller's default.

## 1.1.2 - 2026-08-16

- Renamed the `X-API-Key`, `X-ZENMANAGE-CONTEXT`, and `X-Default-Value` request headers to `X-ZEN-API-KEY`, `X-ZEN-CONTEXT`, and `X-ZEN-DEFAULT-VALUE`, matching the `X-ZEN-CLIENT-AGENT` header and the JavaScript/PHP SDKs.
- The `X-ZEN-CLIENT-AGENT` header now reports the installed package's actual version instead of a hardcoded constant that had drifted out of date (stuck at `1.0.0`).

## 1.1.1 - 2026-08-05

- Fixed `single()` (sync and async) to report the effective default value (inline parameter, falling back to a `DefaultsCollection` entry) on every usage report, including when the flag is found and evaluated normally — previously the default was only sent on the fallback paths.

## 1.1.0 - 2026-08-05

- `report_usage()` now threads the default value used on a flag-evaluation fallback through to the API, sent as an `X-Default-Value` header, so it can be persisted and shown on the flag detail page.

## 1.0.1 - 2026-05-31

- Updated PyPI classifier from `Development Status :: 4 - Beta` to `5 - Production/Stable`.
- Removed internal development and publishing notes from README.

## 1.0.0 - 2026-05-31

- Initial Python SDK implementation.
- Added ConfigBuilder, flag evaluation, context targeting, and deterministic percentage rollouts.
- Added cache backends: in-memory, filesystem, and null.
- Added comprehensive test suite with 90%+ coverage target.
- Added runnable examples and publishing guide.
