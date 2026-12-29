# SPDX-License-Identifier: Apache-2.0
"""Capture source profiles: which file fills each G4 capture role.

Capture records name their producer by **role** (``scope_capture.py``,
``io_capture.py``, ``baseline_capture.py`` for the capture helpers;
``metadata_collector.py``, ``proc_source.py`` for the scope collector) and
record that file's SHA-256. The reader compares those digests with the
campaign's own source snapshot (``bundle.json`` ``family.producer_sources``).
A profile maps each role to its snapshot path:

* ``maintainer``: the maintainer's reviewed capture package
  (``g4_capture/<role>``, ``scope-collector/<role>``). Campaigns recorded
  with it read exactly as before.
* ``public_v1``: this package's capture modules
  (``kvprobe/nfs_capacity_capture_*.py``, ``kvprobe/nfs_scope_collector.py``,
  ``kvprobe/nfs_proc_source.py``).

A snapshot that holds any maintainer path is read with the maintainer
profile; one that holds only public paths with ``public_v1``; one with
neither gives null digests, which never match a recorded digest.

**Limit.** The comparison shows that recorded digests and the retained
snapshot agree. A modified producer that records its own digests
consistently passes it; the snapshot stays with the campaign so the code can
be compared with published files afterwards. It is not execution
attestation.
"""

# Standard
from hashlib import sha256
from pathlib import Path, PurePosixPath

#: Role -> snapshot path, per profile and part.
PROFILES: dict[str, dict[str, dict[str, str]]] = {
    "maintainer": {
        "capture": {
            "scope_capture.py": "g4_capture/scope_capture.py",
            "io_capture.py": "g4_capture/io_capture.py",
            "baseline_capture.py": "g4_capture/baseline_capture.py",
        },
        "collector": {
            "metadata_collector.py": "scope-collector/metadata_collector.py",
            "proc_source.py": "scope-collector/proc_source.py",
        },
    },
    "public_v1": {
        "capture": {
            "scope_capture.py": "kvprobe/nfs_capacity_capture_scope.py",
            "io_capture.py": "kvprobe/nfs_capacity_capture_io.py",
            "baseline_capture.py": "kvprobe/nfs_capacity_capture_baseline.py",
        },
        "collector": {
            "metadata_collector.py": "kvprobe/nfs_scope_collector.py",
            "proc_source.py": "kvprobe/nfs_proc_source.py",
        },
    },
}


def _snapshot(bundle: dict[str, object]) -> dict[str, object]:
    family = bundle.get("family")
    sources = family.get("producer_sources") if isinstance(family, dict) else None
    return sources if isinstance(sources, dict) else {}


def capture_profile(bundle: dict[str, object]) -> str:
    """Name the capture profile of a campaign from its source snapshot.

    Args:
        bundle: The campaign's ``bundle.json``.

    Returns:
        ``maintainer`` when the snapshot holds any maintainer path or no
        profile path at all; ``public_v1`` when it holds public paths only.
    """
    sources = _snapshot(bundle)
    maintainer = PROFILES["maintainer"]
    if any(p in sources for part in maintainer.values() for p in part.values()):
        return "maintainer"
    public = PROFILES["public_v1"]
    if any(p in sources for part in public.values() for p in part.values()):
        return "public_v1"
    return "maintainer"


def snapshot_profile_digests(
    bundle: dict[str, object], part: str
) -> dict[str, str | None]:
    """Snapshot entry per role of one part, under the campaign's profile.

    Args:
        bundle: The campaign's ``bundle.json``.
        part: ``capture`` or ``collector``.

    Returns:
        Role name to the snapshot entry, None when absent. For ``capture`` a
        non-string entry is None; for ``collector`` the entry is returned as
        recorded, as the reader did before profiles existed.

    Raises:
        KeyError: Unknown part.
    """
    sources = _snapshot(bundle)
    paths = PROFILES[capture_profile(bundle)][part]
    if part == "capture":
        return {
            role: value if isinstance(value := sources.get(path), str) else None
            for role, path in paths.items()
        }
    return {role: sources.get(path) for role, path in paths.items()}  # type: ignore[misc]


def local_sources(part: str) -> dict[str, str]:
    """SHA-256 of this package's files that fill one part's roles.

    A producer using this package's capture modules records these digests;
    its campaign snapshot must hold the same files under the ``public_v1``
    paths.

    Args:
        part: ``capture`` or ``collector``.

    Returns:
        Role name to the digest of the installed SDK file.

    Raises:
        KeyError: Unknown part.
        OSError: An installed source file is unavailable.
    """
    root = Path(__file__).resolve().parent
    return {
        role: sha256((root / PurePosixPath(path).name).read_bytes()).hexdigest()
        for role, path in PROFILES["public_v1"][part].items()
    }


#: Snapshot name -> SHA-256 of the public session and sweep tools
#: (``scripts/nfs_family/session/``) that the store binding and read
#: association recognize as ``public_v1``. A test keeps them equal to the
#: files; any change to those tools must update this table.
PUBLIC_V1_TOOLS: dict[str, str] = {
    "sweep_io.py": ("342328ef00e477bce9a66f32f3631db58f2d7db3e568f1bb2c37fce87715aefa"),
    "sweep_copy.py": (
        "1beaa480180db4af77dce2eea676b4cfeccf528e6a1c55e8bc986b4f57f9924b"
    ),
    "sweep_campaign.py": (
        "223de9e7a600c819a560e7e0c08fde7b75cdb9d8a6ed4a197edb756d7c63da87"
    ),
    "tiny_session.py": (
        "bad29b8020cd0f3ec9d1363a099629c1c63d5cdaa790d225d8a98f90a0b63fc9"
    ),
    "sweep_common.py": (
        "f9a514670454a66c251334a0ee08c9ad737d0c0da07e910e0d4c64b7d9059755"
    ),
}


def tool_profile_recognized(
    sources: dict[str, object], maintainer: dict[str, str]
) -> bool:
    """Whether a snapshot's session and sweep tools form one known profile.

    Args:
        sources: The campaign's ``family.producer_sources``.
        maintainer: The maintainer tool profile pinned by the reader.

    Returns:
        True when every pinned tool of the maintainer profile, or every tool
        of ``PUBLIC_V1_TOOLS``, has exactly its pinned digest. A mix of the
        two, or any other digest, is not recognized.
    """
    return any(
        bool(profile) and all(sources.get(n) == d for n, d in profile.items())
        for profile in (maintainer, PUBLIC_V1_TOOLS)
    )
