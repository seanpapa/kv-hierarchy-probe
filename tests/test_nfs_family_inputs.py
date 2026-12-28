# SPDX-License-Identifier: Apache-2.0
"""Family run inputs: contract draft, G1-G3 prompts and plans, launch values.

Synthetic model inventory only; no model is created and nothing runs.
"""

# Standard
from contextlib import redirect_stderr
from pathlib import Path
import io
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FAMILY = ROOT / "scripts/nfs_family"
for _path in (FAMILY / "host", FAMILY / "session", FAMILY):
    sys.path.insert(0, str(_path))

# First Party
from kvprobe.nfs_family_contract import (  # noqa: E402
    family_contract_sha256,
    write_family_contract,
)
from kvprobe.nfs_role_plan import write_role_plan  # noqa: E402

# Third Party
from g123_prepare import LAUNCH_FIELDS  # noqa: E402
from sweep_common import validate_launch  # noqa: E402
import family_inputs  # noqa: E402
import tiny_model  # noqa: E402

INVENTORY = {
    "config.json": {"bytes": 2, "sha256": "1" * 64},
    "model.safetensors": {"bytes": 9, "sha256": "2" * 64},
}
OPERATOR = {
    "python": "/opt/venv/bin/python",
    "model": "/opt/models/tiny",
    "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
    "offload_cleanup": "installed",
}


class ContractTests(unittest.TestCase):
    """The draft freezes into a valid contract bound to the given model."""

    def test_contract_from_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            spec = family_inputs.contract_specification(INVENTORY)
            contract = write_family_contract(Path(name) / "c.json", spec)
        self.assertEqual(contract["common"]["model_files"], INVENTORY)
        self.assertEqual(contract["common"]["measurement"]["quiet_min_ns"], 10**9)
        self.assertEqual(contract["common"]["transport"]["mount_proto"], "rdma")
        self.assertIsNone(family_inputs.CONTRACT_TEMPLATE["common"]["model_files"])

    def test_empty_inventory_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            family_inputs.contract_specification({})


class RolePlanTests(unittest.TestCase):
    """Prompts are distinct full chunks; plans freeze with derived attempts."""

    def test_prompts(self) -> None:
        prefixes = set()
        for gate, count in family_inputs.ROLE_ENTRIES.items():
            inputs = family_inputs.role_inputs(gate)
            self.assertEqual(len(inputs), count)
            for prompt in inputs.values():
                tokens = prompt["prompt_token_ids"]
                self.assertEqual(len(tokens), 33)
                self.assertNotEqual(tokens[:31], family_inputs.WARMUP_TOKEN_IDS)
                prefixes.add(tuple(tokens[:32]))
        self.assertEqual(len(prefixes), sum(family_inputs.ROLE_ENTRIES.values()))
        with self.assertRaises(ValueError):
            family_inputs.role_inputs("G4")

    def test_role_plans_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            contract = write_family_contract(
                directory / "c.json", family_inputs.contract_specification(INVENTORY)
            )
            digest = family_contract_sha256(contract)
            for gate, attempts in (("G1", 3), ("G2", 9), ("G3", 18)):
                spec = family_inputs.role_plan_specification(
                    gate, digest, family_inputs.role_inputs(gate)
                )
                plan = write_role_plan(directory / (gate + ".json"), spec, contract)
                self.assertEqual(len(plan["attempts"]), attempts)


class LaunchTests(unittest.TestCase):
    """Launch values carry only operator values and fixed reference values."""

    def test_role_launch_has_exactly_the_prepare_fields(self) -> None:
        launch = family_inputs.launch_values(OPERATOR, "/r/nfsmount")
        self.assertEqual(set(launch), LAUNCH_FIELDS)
        self.assertEqual(launch["mountpoint"], "/r/nfsmount")

    def test_sweep_template_is_a_valid_sweep_launch(self) -> None:
        template = family_inputs.sweep_launch_template(OPERATOR)
        validate_launch(template)
        self.assertEqual(template["offload_cleanup"], "installed")


class TinyModelTests(unittest.TestCase):
    """The generator refuses wrong usage and an existing directory."""

    def test_refusals(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(tiny_model.main([]), 2)
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaises(FileExistsError):
                tiny_model.write_model(Path(name))
            with redirect_stderr(io.StringIO()):
                self.assertEqual(tiny_model.main([name]), 2)


if __name__ == "__main__":
    unittest.main()
