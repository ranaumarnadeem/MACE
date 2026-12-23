"""Tier-0 tests for mace.workloads.

Run:
    pytest mace/test/test_workloads.py -q
"""

from __future__ import annotations

import ast
import dataclasses
import fnmatch
import hashlib
import re
from pathlib import Path

import pytest

from chia_openpiton.state_def import PitonConfig
from mace import workloads
from mace.spec import MaceSpec


def _write(tmp_path, name, content):
    (tmp_path / name).write_text(content)


class TestComputeChecksums:
    def test_matches_hashlib_directly(self, tmp_path):
        _write(tmp_path, "a.c", "int main() { return 0; }\n")
        got = workloads.compute_checksums(tmp_path)
        want = hashlib.sha256(b"int main() { return 0; }\n").hexdigest()
        assert got == {"a.c": want}

    def test_only_c_and_assembly_files_are_included(self, tmp_path):
        _write(tmp_path, "a.c", "x")
        _write(tmp_path, "b.S", "x")
        _write(tmp_path, "CHECKSUMS", "irrelevant")
        _write(tmp_path, "notes.txt", "irrelevant")
        assert list(workloads.compute_checksums(tmp_path)) == ["a.c", "b.S"]

    def test_empty_dir_is_empty(self, tmp_path):
        assert workloads.compute_checksums(tmp_path) == {}


class TestReadChecksums:
    def test_text_mode_two_space_separator(self, tmp_path):
        f = tmp_path / "CHECKSUMS"
        f.write_text("deadbeef  a.c\n")
        assert workloads.read_checksums(f) == {"a.c": "deadbeef"}

    def test_binary_mode_asterisk_separator(self, tmp_path):
        """The format sha256sum's own output uses (as produced on this repo)."""
        f = tmp_path / "CHECKSUMS"
        f.write_text("deadbeef *a.c\n")
        assert workloads.read_checksums(f) == {"a.c": "deadbeef"}

    def test_blank_lines_and_comments_are_skipped(self, tmp_path):
        f = tmp_path / "CHECKSUMS"
        f.write_text("# header comment\n\ndeadbeef  a.c\n\n")
        assert workloads.read_checksums(f) == {"a.c": "deadbeef"}

    def test_multiple_entries(self, tmp_path):
        f = tmp_path / "CHECKSUMS"
        f.write_text("aaaa  a.c\nbbbb  b.c\n")
        assert workloads.read_checksums(f) == {"a.c": "aaaa", "b.c": "bbbb"}


class TestVerifyChecksums:
    def _setup(self, tmp_path, content="int main() { return 0; }\n"):
        _write(tmp_path, "a.c", content)
        digest = hashlib.sha256(content.encode()).hexdigest()
        (tmp_path / "CHECKSUMS").write_text(f"{digest}  a.c\n")
        return tmp_path / "CHECKSUMS"

    def test_matching_files_pass_silently(self, tmp_path):
        checksums = self._setup(tmp_path)
        workloads.verify_checksums(tmp_path, checksums)  # must not raise

    def test_tampered_file_raises(self, tmp_path):
        checksums = self._setup(tmp_path)
        _write(tmp_path, "a.c", "int main() { return 1; }  // tampered\n")
        with pytest.raises(ValueError, match="checksum mismatch"):
            workloads.verify_checksums(tmp_path, checksums)

    def test_untracked_new_file_raises(self, tmp_path):
        checksums = self._setup(tmp_path)
        _write(tmp_path, "b.c", "int main() { return 0; }\n")
        with pytest.raises(ValueError, match="disagree"):
            workloads.verify_checksums(tmp_path, checksums)

    def test_missing_file_raises(self, tmp_path):
        checksums = self._setup(tmp_path)
        (tmp_path / "a.c").unlink()
        with pytest.raises(ValueError, match="disagree"):
            workloads.verify_checksums(tmp_path, checksums)


class TestRealWorkloads:
    """The committed mace/workloads/ directory itself, not a fixture."""

    def test_real_checksums_file_matches_real_workload_files(self):
        workloads.verify_checksums()  # must not raise

    def test_expected_gate_workloads_are_present(self):
        names = set(workloads.compute_checksums())
        assert names == {
            "barrier_atomic.c", "matmul.c", "matmul_scaled.c", "producer_consumer.c", "scatter_gather.c",
            "stale_lines.c", "pico_tile_stores.S", "pico_tile_amo.S",
        }

    def test_mace_s_own_programs_are_in_the_directory(self):
        assert set(workloads.MACE_PROGRAMS) <= set(workloads.compute_checksums())


class TestGatePrograms:
    SPEC = MaceSpec(workloads=("a.c", "b.c"), objective="o", target_mesh=(2, 2))
    CHANGED = {"l1d": (4096, 4)}

    def test_changed_ariane_caches_add_the_coherence_program_last(self):
        config = PitonConfig(x_tiles=2, y_tiles=2, caches=self.CHANGED)
        assert workloads.gate_programs(self.SPEC, config) == ("a.c", "b.c", "stale_lines.c")

    @pytest.mark.parametrize("config", [
        PitonConfig(x_tiles=2, y_tiles=2),
        PitonConfig(caches=CHANGED),
    ], ids=["default caches", "one tile"])
    def test_other_designs_keep_the_spec_s_programs(self, config):
        assert workloads.gate_programs(self.SPEC, config) == ("a.c", "b.c")

    def test_another_core_with_changed_caches_gets_no_coherence_program(self):
        spec = dataclasses.replace(self.SPEC, openpiton_tests=False)
        config = PitonConfig(core="pico", x_tiles=2, y_tiles=2, caches=self.CHANGED)
        assert workloads.gate_programs(spec, config) == ("a.c", "b.c")

    def test_a_spec_that_names_it_runs_it_once(self):
        spec = MaceSpec(workloads=("stale_lines.c", "a.c"), objective="o", target_mesh=(2, 2))
        config = PitonConfig(x_tiles=2, y_tiles=2, caches=self.CHANGED)
        assert workloads.gate_programs(spec, config) == ("stale_lines.c", "a.c")


class TestOpenPitonTests:
    SPEC = MaceSpec(core="pico", workloads=("addi.S",), objective="o", target_mesh=(2, 2))
    PICO = PitonConfig(core="pico", x_tiles=2, y_tiles=2)

    def test_a_pico_mesh_runs_them_after_the_gate_workloads_then_the_tile_tests(self):
        expected = tuple(t for t in workloads.OPENPITON_PICO_TESTS if t != "addi.S")
        assert workloads.gate_programs(self.SPEC, self.PICO) == ("addi.S", *expected, *workloads.PICO_TILE_TESTS)

    def test_one_tile_runs_no_tile_tests(self):
        tests = workloads.openpiton_tests(self.SPEC, PitonConfig(core="pico"))
        assert not set(workloads.PICO_TILE_TESTS) & set(tests)

    def test_a_gate_workload_among_them_runs_once(self):
        assert workloads.gate_programs(self.SPEC, self.PICO).count("addi.S") == 1

    def test_one_tile_adds_the_tests_that_store_to_fixed_words(self):
        one_tile = set(workloads.OPENPITON_PICO_ONE_TILE_TESTS)
        assert one_tile <= set(workloads.openpiton_tests(self.SPEC, PitonConfig(core="pico")))
        assert not one_tile & set(workloads.openpiton_tests(self.SPEC, self.PICO))

    @pytest.mark.parametrize("test", ["sb.S", "sh.S", "sw.S", "amoand_w.S", "amominu_w.S"])
    def test_a_mesh_leaves_out_every_test_that_stores_to_fixed_words(self, test):
        # They passed on 2x2 and failed on 4x2 or 4x4 (pico_recheck_README.md).
        assert test not in workloads.openpiton_tests(self.SPEC, PitonConfig(core="pico", x_tiles=4, y_tiles=4))

    def test_the_spec_can_turn_them_off(self):
        spec = dataclasses.replace(self.SPEC, openpiton_tests=False)
        assert workloads.gate_programs(spec, self.PICO) == ("addi.S",)

    def test_other_cores_run_none(self):
        spec = MaceSpec(workloads=("a.c",), objective="o", target_mesh=(2, 2))
        assert workloads.openpiton_tests(spec, PitonConfig(x_tiles=2, y_tiles=2)) == ()

    def test_the_lists_are_distinct_and_leave_out_simple_s(self):
        listed = workloads.OPENPITON_PICO_TESTS + workloads.OPENPITON_PICO_ONE_TILE_TESTS
        assert len(set(listed)) == len(listed) == 53
        assert "simple.S" not in listed


def test_the_wheel_ships_every_workload():
    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text()
    patterns = ast.literal_eval(re.search(r"^mace = (\[.*\])$", text, re.M)[1])
    left_out = [name for name in workloads.compute_checksums()
                if not any(fnmatch.fnmatch(f"workloads/{name}", p) for p in patterns)]
    assert left_out == []
