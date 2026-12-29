# SPDX-License-Identifier: Apache-2.0
"""Build the source package a family Gate is prepared and run from (experimental).

The host programs expect one flat tool directory next to an SDK copy, the
layout their prepare steps snapshot into every campaign's ``source/``::

    <root>/tools/*.py              # scripts/nfs_family/session + host, flat
    <root>/sdk/kvprobe/*.py        # the SDK modules of this checkout
    <root>/launch.template.json    # optional: the operator's launch values

The record (``package.json``, written **outside** ``<root>``) lists the
SHA-256 of every file under ``<root>``; the G4 prepare step refuses a root
that differs from it. Everything comes from this checkout and the operator's
launch file; nothing is downloaded and no host value is built in.

Usage::

    python scripts/nfs_family/package.py --root work/G4/package \\
        --record work/G4/package.json [--launch-template ready/launch.json]
"""

# Standard
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import json
import shutil
import sys

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[1]
#: Version of the package record.
PACKAGE_VERSION = "0.1.0-experimental"


class PackageError(ValueError):
    """The package cannot be built without guessing or overwriting."""


def build_package(
    root: Path,
    record_path: Path,
    launch_template: dict[str, Any] | None = None,
    sources: tuple[Path, ...] = (HERE / "session", HERE / "host"),
    sdk: Path = CHECKOUT,
) -> dict[str, Any]:
    """Write ``<root>`` and its record from this checkout.

    Args:
        root: New package directory.
        record_path: New ``package.json`` path outside ``root``.
        launch_template: Operator launch values to write as
            ``launch.template.json``; None writes none (G4 reads its launch
            from a separate file).
        sources: Tool directories copied flat into ``tools/``.
        sdk: Checkout whose ``kvprobe/*.py`` is copied into ``sdk/kvprobe``.

    Returns:
        The record: version, ``source_sha256`` (every file under ``root``),
        tool names and whether a launch template was written.

    Raises:
        PackageError: ``root`` or ``record_path`` exists, the record would be
            inside ``root``, a tool name occurs twice, or a directory is
            missing.
    """
    root = Path(root)
    record_path = Path(record_path)
    if root.exists() or record_path.exists():
        raise PackageError("package root and record must be new")
    if root.resolve() in record_path.resolve().parents:
        raise PackageError("the record must be outside the package root")
    tools: dict[str, Path] = {}
    for folder in sources:
        if not folder.is_dir():
            raise PackageError("missing tool directory " + folder.name)
        for path in sorted(folder.glob("*.py")):
            if path.name in tools:
                raise PackageError("tool name occurs twice: " + path.name)
            tools[path.name] = path
    modules = sorted((Path(sdk) / "kvprobe").glob("*.py"))
    if not modules:
        raise PackageError("SDK checkout has no kvprobe modules")
    (root / "tools").mkdir(parents=True)
    (root / "sdk/kvprobe").mkdir(parents=True)
    for name, path in sorted(tools.items()):
        shutil.copyfile(path, root / "tools" / name)
    for path in modules:
        shutil.copyfile(path, root / "sdk/kvprobe" / path.name)
    if launch_template is not None:
        (root / "launch.template.json").write_text(
            json.dumps(launch_template, indent=2, sort_keys=True) + "\n"
        )
    record = {
        "nfs_family_package_version": PACKAGE_VERSION,
        "source_sha256": {
            p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        },
        "tools": sorted(tools),
        "launch_template": launch_template is not None,
    }
    with record_path.open("x") as stream:
        stream.write(json.dumps(record, indent=2) + "\n")
    return record


def main(argv: list[str] | None = None) -> int:
    """Build one package; exit 0 written, 2 refused."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--launch-template", type=Path)
    args = parser.parse_args(argv)
    try:
        template = (
            json.loads(args.launch_template.read_bytes())
            if args.launch_template
            else None
        )
        record = build_package(args.root, args.record, template)
    except (PackageError, OSError, json.JSONDecodeError) as exc:
        print("refused: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"files": len(record["source_sha256"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
