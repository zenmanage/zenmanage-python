"""The marker of a rules file that lists digests, and the digest itself."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from zenmanage.identifier_hash import IdentifierHash

# The shared vectors of the parity suite (ZEN-2243), so every SDK hashes the same bytes.
VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "hashed-identifier-vectors.json").read_text("utf-8")
)["vectors"]
SALT = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("vector", VECTORS, ids=[vector["note"] for vector in VECTORS])
def test_digest_matches_the_shared_vectors(vector: dict) -> None:
    marker = IdentifierHash("sha256", vector["salt"])

    assert marker.digest(vector["identifier"]) == vector["digest"]


def test_digest_is_sha256_of_the_salt_a_colon_and_the_identifier() -> None:
    expected = hashlib.sha256(f"{SALT}:user-123".encode()).hexdigest()

    assert IdentifierHash("sha256", SALT).digest("user-123") == expected
    assert expected == "713c00343f48e46d8df004d15f113adefc282f0ee4f911978ac1e5eee565dd63"


def test_the_salt_is_text_and_never_decoded() -> None:
    # A salt that is valid hex or base64 is still hashed as the characters it arrives as.
    assert (
        IdentifierHash("sha256", "deadbeef").digest("x")
        == hashlib.sha256(b"deadbeef:x").hexdigest()
    )


def test_an_identifier_is_not_normalized() -> None:
    marker = IdentifierHash("sha256", SALT)

    digests = {
        marker.digest(identifier)
        for identifier in (
            "Alice@example.com",
            "alice@example.com",
            " alice@example.com",
            "alice@example.com ",
        )
    }
    assert len(digests) == 4
    # ü as one character, and as u with a combining diaeresis.
    assert marker.digest("j\u00fcrgen") != marker.digest("ju\u0308rgen")


def test_a_surrogate_pair_is_hashed_as_the_character_it_spells() -> None:
    marker = IdentifierHash("sha256", SALT)

    # As JavaScript and Dart read it: a high and a low surrogate together are one character.
    assert marker.digest("j\u00fcrgen-\ud83d\ude00") == marker.digest("j\u00fcrgen-\U0001f600")
    assert marker.digest("a\ud83d\ude00\ud800") == marker.digest("a\U0001f600\ufffd")
    # Reversed, they are two lone surrogates.
    assert marker.digest("\ude00\ud83d") == marker.digest("\ufffd\ufffd")


def test_a_lone_surrogate_is_hashed_as_the_replacement_character() -> None:
    marker = IdentifierHash("sha256", SALT)

    assert marker.digest("a\ud800b") == marker.digest("a\ufffdb")
    assert marker.digest("a\udfffb") == marker.digest("a\ufffdb")


@pytest.mark.parametrize(
    ("marker", "algorithm", "salt", "usable"),
    [
        ({"algorithm": "sha256", "salt": SALT}, "sha256", SALT, True),
        # Unknown fields are ignored.
        ({"algorithm": "sha256", "salt": SALT, "rounds": 3}, "sha256", SALT, True),
        # The salt is opaque text: its length and alphabet are not checked.
        ({"algorithm": "sha256", "salt": "x"}, "sha256", "x", True),
        ({"algorithm": "sha512", "salt": SALT}, "sha512", SALT, False),
        ({"algorithm": "SHA256", "salt": SALT}, "SHA256", SALT, False),
        ({"salt": SALT}, "", SALT, False),
        ({"algorithm": 256, "salt": SALT}, "", SALT, False),
        ({"algorithm": "sha256"}, "sha256", "", False),
        ({"algorithm": "sha256", "salt": ""}, "sha256", "", False),
        ({"algorithm": "sha256", "salt": 1234}, "sha256", "", False),
        ({"algorithm": "sha256", "salt": None}, "sha256", "", False),
        ({"algorithm": "sha256", "salt": [SALT]}, "sha256", "", False),
        ({}, "", "", False),
        # A marker that isn't an object is still a marker.
        ("sha256", "", "", False),
        ([], "", "", False),
        (True, "", "", False),
        (0, "", "", False),
    ],
    ids=repr,
)
def test_reading_a_marker(marker: Any, algorithm: str, salt: str, usable: bool) -> None:
    read = IdentifierHash.from_marker(marker)

    assert read is not None
    assert (read.algorithm, read.salt, read.is_usable) == (algorithm, salt, usable)


def test_no_marker_means_identifiers_are_not_hashed() -> None:
    assert IdentifierHash.from_marker(None) is None
