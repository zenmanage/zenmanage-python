"""The marker of a rules file whose context and segment identifiers are digests."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Optional

# The one algorithm this release can match. Its name covers the whole function: SHA-256 of the
# UTF-8 bytes of ``salt + ":" + identifier``, written as 64 lowercase hex characters.
ALGORITHM_SHA256 = "sha256"


@dataclass(frozen=True)
class IdentifierHash:
    """What a rules file says about the digests it lists in place of identifiers.

    The salt is public: it is in every payload of the environment. Hashing keeps the list of
    targeted identifiers from being read, but doesn't stop anyone confirming an identifier they
    already have.
    """

    # The name the file gave, or "" when it gave none or not a string.
    algorithm: str
    # The salt as text, or "" when the file gave none or not a string.
    salt: str

    @classmethod
    def from_marker(cls, marker: object) -> Optional["IdentifierHash"]:
        """Read the ``identifier_hash`` field of a rules file.

        ``None`` means the identifiers are not hashed (no marker). Never raises: a marker this
        release can't use is still a marker, and its context and segment rules then match
        nothing, while the file's attribute rules, rollouts and flag values keep working.
        """
        if marker is None:
            return None
        if not isinstance(marker, dict):
            return cls("", "")

        algorithm = marker.get("algorithm")
        salt = marker.get("salt")
        return cls(
            algorithm if isinstance(algorithm, str) else "",
            salt if isinstance(salt, str) else "",
        )

    @property
    def is_usable(self) -> bool:
        """Whether this release can hash an identifier the way the file did: not for an
        algorithm it doesn't know, or a salt that is missing, not a string or empty."""
        return self.algorithm == ALGORITHM_SHA256 and self.salt != ""

    def digest(self, identifier: str) -> str:
        """Lowercase hex of SHA-256(salt + ":" + identifier).

        The identifier is hashed as the caller gave it: no trimming, case folding or Unicode
        normalization.
        """
        text = f"{self.salt}:{identifier}"
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:
            # Surrogates can't be written as UTF-8. JavaScript and Dart read text as UTF-16, where
            # a high and a low surrogate side by side are one character and a lone one becomes
            # U+FFFD. Read it that way here, so every SDK hashes the same bytes.
            repaired = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
            data = repaired.encode("utf-8")
        return hashlib.sha256(data).hexdigest()
