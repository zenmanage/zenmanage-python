"""The key the rules are stored under in a cache."""

from __future__ import annotations

import hashlib

# The version of what this SDK stores. Raise it when an older release must not read what a newer one
# saves. Releases before this format have keys of their own (zenmanage_rules, zenmanage_rules_v2 and
# zenmanage_rules_v3), which this one doesn't read, so the first load after an upgrade asks the API.
_PREFIX = "zenmanage_python_rules_v1_"


def rules_cache_key(api_endpoint: str, environment_token: str) -> str:
    """A key for the rules of one environment, so that environments can share a cache.

    The token is a secret, so the key only has a part of a digest of it.
    """
    source = f"{api_endpoint.rstrip('/')}|{environment_token}"
    return _PREFIX + hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
