# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import json
import math
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import cast

# Local


class QualificationInputError(ValueError):
    """An input, binding or retained original is malformed or contradictory."""


def object_value(value: object, label: str) -> dict[str, object]:
    """Require a JSON object with string keys.

    Args:
        value: Parsed value to inspect.
        label: Context included in validation failures.

    Returns:
        The object with its JSON key type narrowed.

    Raises:
        QualificationInputError: The value is not a string-keyed object.
    """
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise QualificationInputError(label + " must be an object")
    return cast(dict[str, object], value)


def read_object(path: Path) -> dict[str, object]:
    """Read a bounded JSON object with strict duplicate/nonfinite rejection.

    Args:
        path: Regular, non-symlink JSON file (maximum 8 MiB).

    Returns:
        Parsed JSON object; no saved verdict is trusted.

    Raises:
        OSError: The file is unavailable.
        QualificationInputError: Size, shape, duplicate keys or numbers are invalid.
    """

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        """Refuse duplicate keys at every JSON nesting level."""
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise QualificationInputError("duplicate JSON key: " + key)
            result[key] = value
        return result

    def number(value: str) -> float:
        """Refuse nonfinite literals and floating-point overflow."""
        parsed = float(value)
        if not math.isfinite(parsed):
            raise QualificationInputError("nonfinite JSON number")
        return parsed

    if path.is_symlink() or not path.is_file():
        if not path.exists():
            raise FileNotFoundError(path)
        raise QualificationInputError("JSON original must be a regular file")
    if path.stat().st_size > 8 * 1024 * 1024:
        raise QualificationInputError("JSON original exceeds the 8 MiB limit")
    try:
        value: object = json.loads(
            path.read_bytes(),
            object_pairs_hook=pairs,
            parse_float=number,
            parse_constant=number,
        )
    except (UnicodeError, json.JSONDecodeError, OverflowError) as exc:
        raise QualificationInputError("invalid JSON original") from exc
    return object_value(value, str(path))


def file_digest(path: Path) -> str:
    """Hash a regular original in bounded blocks.

    Args:
        path: File to hash; symbolic links are refused.

    Returns:
        Lowercase SHA-256 of the bytes as retained.

    Raises:
        OSError: The file is unavailable.
        QualificationInputError: The original is aliased or not regular.
    """
    if path.is_symlink():
        raise QualificationInputError("aliased original")
    if not path.exists():
        raise FileNotFoundError(path)
    if not path.is_file():
        raise QualificationInputError("original must be a regular file")
    result = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def digest_value(value: object) -> str:
    """Validate a declared SHA-256 identity.

    Args:
        value: JSON digest declaration to inspect.

    Returns:
        The unchanged lowercase 64-digit hexadecimal digest.

    Raises:
        QualificationInputError: Type or digest syntax is invalid.
    """
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise QualificationInputError("expected lowercase SHA-256")
    return value


@dataclass(frozen=True)
class ArtifactRef:
    """A relative sidecar original and its declared digest, not a qualification."""

    path: str
    sha256: str

    def locate(self, root: Path) -> Path:
        """Resolve beneath the sidecar directory, refusing aliases/escapes.

        Args:
            root: Directory containing the qualification-input JSON.

        Returns:
            Safe lexical path. Existence and digest are checked by the reader.

        Raises:
            QualificationInputError: Any component is a symlink or escapes root.
        """
        current = root.resolve(strict=True)
        for part in PurePosixPath(self.path).parts:
            current = current / part
            if current.is_symlink():
                raise QualificationInputError("aliased supplement path")
        if not current.resolve().is_relative_to(root.resolve()):
            raise QualificationInputError("supplement path escapes its root")
        return current


def parse_reference(value: object) -> ArtifactRef:
    """Parse a canonical relative JSON reference without opening its target.

    Args:
        value: Object containing exactly path and sha256 fields.

    Returns:
        Typed reference with a canonical relative JSON path and valid digest.

    Raises:
        QualificationInputError: Unknown fields, escapes, controls or bad hashes.
    """
    record = object_value(value, "artifact reference")
    if set(record) != {"path", "sha256"}:
        raise QualificationInputError("unexpected artifact reference fields")
    name = record["path"]
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 256
        or "\\" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or not name.endswith(".json")
        or PurePosixPath(name).is_absolute()
        or ".." in PurePosixPath(name).parts
        or PurePosixPath(name).as_posix() != name
    ):
        raise QualificationInputError("expected canonical relative JSON path")
    return ArtifactRef(name, digest_value(record["sha256"]))


def check_integrity(root: Path, expected_seal: str | None) -> dict[str, object]:
    """Verify a supplied external seal and all local members without importing code.

    Args:
        root: Extracted campaign directory.
        expected_seal: Input-bound external seal digest, or explicit absence.

    Returns:
        Integrity availability only. A seal does not authenticate its author.

    Raises:
        QualificationInputError: Aliases, extra/missing/changed sealed files or a
            contradictory seal binding are found.
        OSError: Existing files cannot be read.
    """
    if any(
        path.is_symlink() or not (path.is_file() or path.is_dir())
        for path in root.rglob("*")
    ):
        raise QualificationInputError("campaign contains an alias or nonregular member")
    path = root / "seal.json"
    if not path.exists():
        return {"status": "unsealed", "member_count": None}
    if expected_seal is None or file_digest(path) != expected_seal:
        raise QualificationInputError("campaign seal binding mismatch")
    seal = read_object(path)
    actual = {
        p.relative_to(root).as_posix(): file_digest(p)
        for p in root.rglob("*")
        if p.is_file()
        and p.relative_to(root).as_posix() not in {"seal.json", "controller.log"}
    }
    if seal.get("status") != "sealed" or seal.get("inventory") != actual:
        raise QualificationInputError(
            "sealed inventory differs from retained originals"
        )
    return {"status": "checked", "member_count": len(actual)}
