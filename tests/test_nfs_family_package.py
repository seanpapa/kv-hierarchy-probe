# SPDX-License-Identifier: Apache-2.0
"""Family source package: layout, refusals, and G4/G5 preparation from it.

Synthetic only: a synthetic family contract and model directory, a fixed
clock domain and no GPU check; no engine, mount, NFS or device is used. The
G4 and G5 prepare steps run in a child interpreter with only the package's
own tools and SDK on the path, as on a host, and the prepared G4 campaign's
source snapshot must be recognized by the ``public_v1`` capture and tool
profiles.
"""

# Standard
from hashlib import sha256
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FAMILY = ROOT / "scripts/nfs_family"
sys.path.insert(0, str(FAMILY))

# First Party
from kvprobe.nfs_capacity_capture_profile import (  # noqa: E402
    capture_profile,
    snapshot_profile_digests,
    tool_profile_recognized,
)
from kvprobe.nfs_capacity_store_binding import PROFILE  # noqa: E402

# Third Party
from package import PackageError, build_package  # noqa: E402

# Local
import nfs_role_fixtures  # noqa: E402

DOMAIN = {
    "boot_id": "00000000-0000-0000-0000-000000000001",
    "time_namespace": "time:[200]",
}
#: Synthetic model configuration with the tiny family geometry.
CONFIG = {
    "architectures": ["LlamaForCausalLM"],
    "model_type": "llama",
    "dtype": "bfloat16",
    "head_dim": 64,
    "hidden_size": 256,
    "intermediate_size": 512,
    "max_position_embeddings": 128,
    "num_attention_heads": 4,
    "num_hidden_layers": 1,
    "num_key_value_heads": 1,
    "vocab_size": 128,
    "rms_norm_eps": 1e-6,
    "tie_word_embeddings": False,
}
PREPARE_G4 = """
import json, sys
from pathlib import Path
from unittest.mock import patch
a = json.loads(sys.argv[1])
import g4q_prepare, run_sweep
with patch.object(run_sweep, "clock_domain", return_value=a["domain"]):
    print(json.dumps(g4q_prepare.prepare_g4q(
        Path(a["ready"]), Path(a["launch"]), Path(a["server"]),
        Path(a["contract"]), Path(a["record"]), Path(a["root"]))))
"""
PREPARE_G5 = """
import json, sys
from pathlib import Path
from unittest.mock import patch
a = json.loads(sys.argv[1])
sys.path[:0] = [a["root"] + "/tools", a["root"] + "/sdk"]
import g5f_prepare, run_sweep, sweep_campaign
with patch.object(run_sweep, "ensure_gpu_idle", return_value=None), \\
        patch.object(run_sweep, "clock_domain", return_value=a["domain"]), \\
        patch.object(sweep_campaign, "clock_domain", return_value=a["domain"]):
    r = g5f_prepare.prepare_g5f(
        Path(a["root"]), Path(a["ready"]), Path(a["contract"]),
        Path(a["settings"]), {"sdk_commit": "synthetic", "analysis_commit": "synthetic"})
print(json.dumps({k: v for k, v in r.items() if k != "source_inventory"}))
"""


def _child(code: str, args: dict[str, str], path: list[Path]) -> dict[str, object]:
    done = subprocess.run(
        [sys.executable, "-c", code, json.dumps(args)],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(str(p) for p in path),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(done.stderr[-3000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


class PackageLayoutTests(unittest.TestCase):
    """Flat tools, SDK copy, a record outside the root that lists every file."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_layout_and_record(self) -> None:
        record = build_package(self.dir / "pkg", self.dir / "package.json", {"a": 1})
        root = self.dir / "pkg"
        names = {p.name for d in ("session", "host") for p in (FAMILY / d).glob("*.py")}
        self.assertEqual({p.name for p in (root / "tools").iterdir()}, names)
        self.assertEqual(
            {p.name for p in (root / "sdk/kvprobe").iterdir()},
            {p.name for p in (ROOT / "kvprobe").glob("*.py")},
        )
        files = {
            p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(record["source_sha256"], files)
        self.assertIn("launch.template.json", files)
        self.assertEqual(json.loads((self.dir / "package.json").read_text()), record)

    def test_refusals(self) -> None:
        build_package(self.dir / "pkg", self.dir / "package.json")
        with self.assertRaises(PackageError):
            build_package(self.dir / "pkg", self.dir / "other.json")
        with self.assertRaises(PackageError):
            build_package(self.dir / "new", self.dir / "package.json")
        with self.assertRaises(PackageError):
            build_package(self.dir / "in", self.dir / "in/package.json")
        with self.assertRaises(PackageError):
            build_package(
                self.dir / "twice",
                self.dir / "twice.json",
                sources=(FAMILY / "host", FAMILY / "host"),
            )


class PreparationFromPackageTests(unittest.TestCase):
    """The G4 and G5 prepare steps accept a package built from this checkout."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        nfs_role_fixtures.contract(cls.dir, quiet_min_ns=1_000_000_000)
        model = cls.dir / "model"
        model.mkdir()
        (model / "config.json").write_text(json.dumps(CONFIG))
        (model / "generation_config.json").write_text("{}")
        (model / "model.safetensors").write_bytes(b"synthetic")
        cls.launch = {
            "python": sys.executable,
            "model": str(model),
            "mountpoint": "/placeholder",
            "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
            "lmcache_namespace": "inprocess.v1",
            "disk_budget_bytes": 67108864,
            "gpu_memory_utilization": 0.1,
            "warmup_token_ids": nfs_role_fixtures.WARMUP,
            "warmup_count": 1,
            "group_seconds": 600,
            "campaign_seconds": 1800,
            "kill_grace_seconds": 5,
            "observation_seconds": 30,
            "max_steps": 128,
            "ready_seconds": 10,
            "envelope_preparation": "prime_then_public_cpu_clear",
            "recovery_seconds": 60,
            "offload_cleanup": "installed",
        }
        (cls.dir / "launch.json").write_text(json.dumps(cls.launch))
        (cls.dir / "server.txt").write_text("storage.invalid:/export\n")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def g4_args(self, label: str) -> dict[str, str]:
        build_package(self.dir / (label + "-pkg"), self.dir / (label + ".json"))
        return {
            "domain": DOMAIN,  # type: ignore[dict-item]
            "ready": str(self.dir / (label + "-ready")),
            "launch": str(self.dir / "launch.json"),
            "server": str(self.dir / "server.txt"),
            "contract": str(self.dir / "family.json"),
            "record": str(self.dir / (label + ".json")),
            "root": str(self.dir / (label + "-pkg")),
        }

    def test_g4_prepare_and_public_profiles(self) -> None:
        args = self.g4_args("g4")
        root = Path(args["root"])
        result = _child(PREPARE_G4, args, [root / "tools", root / "sdk"])
        self.assertTrue(result["no_workload_started"])
        self.assertEqual(result["entry_counts"], [1, 2, 4])
        bundle = json.loads(
            (Path(args["ready"]) / "campaign/bundle.json").read_bytes()
        )
        sources = bundle["family"]["producer_sources"]
        self.assertEqual(capture_profile(bundle), "public_v1")
        for part in ("capture", "collector"):
            with self.subTest(part=part):
                self.assertNotIn(None, snapshot_profile_digests(bundle, part).values())
        self.assertTrue(tool_profile_recognized(sources, PROFILE))
        self.assertFalse(any(name.startswith("g4_capture/") for name in sources))

    def test_g4_prepare_refuses_a_changed_package(self) -> None:
        args = self.g4_args("changed")
        root = Path(args["root"])
        with (root / "tools/run_sweep.py").open("a") as stream:
            stream.write("\n")
        with self.assertRaises(AssertionError) as caught:
            _child(PREPARE_G4, args, [root / "tools", root / "sdk"])
        self.assertIn("differs from its inventory", str(caught.exception))

    def test_g4_prepare_refuses_other_offload_cleanup(self) -> None:
        args = self.g4_args("cleanup")
        launch = dict(self.launch, offload_cleanup="wakeup_reference")
        Path(args["launch"] + ".other").write_text(json.dumps(launch))
        args["launch"] += ".other"
        root = Path(args["root"])
        with self.assertRaises(AssertionError) as caught:
            _child(PREPARE_G4, args, [root / "tools", root / "sdk"])
        self.assertIn("offload_cleanup must be installed", str(caught.exception))

    def test_g5_prepare_from_a_package_with_launch_template(self) -> None:
        root = self.dir / "g5-pkg"
        build_package(root, self.dir / "g5.json", self.launch)
        settings = self.dir / "settings.json"
        settings.write_text(
            json.dumps({"server": "storage.invalid:/export", "quiet_min_ns": 1_000_000_000})
        )
        args = {
            "domain": DOMAIN,  # type: ignore[dict-item]
            "root": str(root),
            "ready": str(self.dir / "g5-ready"),
            "contract": str(self.dir / "family.json"),
            "settings": str(settings),
        }
        result = _child(PREPARE_G5, args, [])
        self.assertTrue(result["no_workload_started"])
        self.assertEqual(result["path"], "g5_family")
        self.assertTrue((self.dir / "g5-ready/launch_g5f.sh").is_file())


if __name__ == "__main__":
    unittest.main()
