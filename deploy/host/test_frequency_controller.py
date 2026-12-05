"""Offline sysfs fixtures. This module never contacts or changes a host."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("frequency_controller", Path(__file__).with_name("frequency_controller.py"))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = deepcopy(MODULE.DEFAULT_CONFIG)
        self.state = self.root / "var/lib/zoj-judge-frequency-amd"
        self.base = self.root / "sys/devices/system/cpu"
        self.put(self.root / "etc/hostname", "pve01")
        self.put(self.root / "proc/cpuinfo", "model name : AMD EPYC 7452 32-Core Processor\n")
        self.put(self.base / "online", "0-127")
        self.put(self.base / "cpufreq/boost", "1")
        for cpu in range(128):
            pair = sorted({cpu, (cpu + 64) % 128})
            policy = self.base / f"cpufreq/policy{cpu}"
            values = {"boost": "1", "scaling_driver": "acpi-cpufreq",
                      "related_cpus": str(cpu), "freqdomain_cpus": " ".join(map(str, pair)),
                      "scaling_governor": "performance", "scaling_min_freq": "1500000",
                      "scaling_max_freq": "2350000", "cpuinfo_min_freq": "1500000",
                      "cpuinfo_max_freq": "3364355",
                      "scaling_available_frequencies": "2350000 2000000 1500000"}
            for key, value in values.items():
                self.put(policy / key, value)
            topology = self.base / f"cpu{cpu}/topology"
            self.put(topology / "thread_siblings_list", ",".join(map(str, pair)))
            self.put(topology / "physical_package_id", str((cpu % 64) // 32))
            self.put(topology / "core_id", str(cpu % 32))
            (topology.parent / "cpufreq").symlink_to(f"../cpufreq/policy{cpu}")

    @staticmethod
    def put(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def controller(self, vmids=None, frequency=2350000):
        c = MODULE.Controller(self.root, self.config, self.state, vmids)
        c.validate(frequency)
        return c

    def test_whole_fleet_fixes_both_siblings_and_preserves_unrelated(self):
        c = self.controller()
        before = c.snapshot()
        result = c.apply(2350000)
        self.assertEqual(result["judge_threads"], 48)
        self.assertTrue(c.verify(2350000, before)["verified"])
        current = c.snapshot()
        self.assertEqual(current["global_boost"], "1")
        for cpu in {5, 6, 69, 70}:
            self.assertEqual(current["policies"][f"policy{cpu}"]["boost"], "0")
        self.assertEqual(current["policies"]["policy0"], before["policies"]["policy0"])
        self.assertEqual((self.state / "original.json").stat().st_mode & 0o777, 0o600)

    def test_profile_and_hook_share_balanced_fixed_frequency_map(self):
        import ast
        profile = json.loads(Path(__file__).with_name('profiles').joinpath('pve01-epyc7452.json').read_text())
        tree = ast.parse(Path(__file__).with_name('pve_hook.py').read_text())
        hook_map = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                        and any(isinstance(target, ast.Name) and target.id == 'FIRST_CORE' for target in node.targets))
        self.assertEqual(hook_map, MODULE.FIRST_CORES)
        self.assertEqual(profile['vm_first_cores'], {str(k):v for k,v in hook_map.items()})
        self.assertEqual(profile['frequency_khz'], 2000000)
        self.assertEqual(MODULE.DEFAULT_CONFIG['frequency_khz'], 2000000)
        self.assertEqual([sum(first//32 == node for first in hook_map.values()) for node in (0,1)], [6,6])

    def test_moved_vm_preserves_old_released_policies(self):
        c = self.controller([132,133,134], frequency=2000000)
        self.assertEqual(c.targets, {39,40,41,42,43,44,103,104,105,106,107,108})
        before = c.snapshot()
        c.apply(2000000)
        after = c.snapshot()
        for number in {7,8,12,13,17,18,71,72,76,77,81,82}:
            self.assertEqual(after['policies'][f'policy{number}'], before['policies'][f'policy{number}'])

    def test_reapply_performs_no_sysfs_writes_when_already_fixed(self):
        c = self.controller([116])
        c.apply(2000000)

        def unexpected_write(*_args):
            raise AssertionError("An already fixed policy must not be rewritten")

        c.write = unexpected_write
        result = c.apply(2000000)
        self.assertTrue(result["verified"])

    def test_partial_trial_changes_only_one_vm_and_preserves_original(self):
        c = self.controller([116])
        before = c.snapshot()
        result = c.apply(2350000)
        self.assertEqual(result["judge_threads"], 4)
        self.assertEqual(c.targets, {35, 36, 99, 100})
        original = (self.state / "original.json").read_bytes()
        c.apply(2000000)
        c.verify(2000000, before)
        self.assertEqual((self.state / "original.json").read_bytes(), original)
        other = self.controller([111])
        other.apply(1500000)
        self.assertEqual((self.state / "original.json").read_bytes(), original)
        self.assertEqual(other.snapshot()["policies"]["policy35"]["scaling_max_freq"], "2000000")
        other.restore()
        c.restore()
        self.assertEqual(c.snapshot(), before)

    def test_unsupported_frequency_does_not_write(self):
        before = self.controller().snapshot()
        with self.assertRaisesRegex(ValueError, "Unsupported frequency"):
            self.controller(frequency=2200000)
        self.assertEqual(self.controller().snapshot(), before)
        self.assertFalse(self.state.exists())

    def test_sibling_escape_is_rejected(self):
        self.put(self.base / "cpu5/topology/thread_siblings_list", "5,45")
        with self.assertRaisesRegex(ValueError, "SMT topology"):
            self.controller()

    def test_shared_non_target_frequency_domain_is_rejected(self):
        self.put(self.base / "cpufreq/policy5/freqdomain_cpus", "5 69 0")
        with self.assertRaisesRegex(ValueError, "overlaps non-judge"):
            self.controller()

    def test_shared_with_another_vm_is_rejected_for_partial_apply(self):
        self.put(self.base / "cpufreq/policy35/freqdomain_cpus", "35 99 5 69")
        with self.assertRaisesRegex(ValueError, "overlaps non-judge"):
            self.controller([116])

    def test_write_failure_rolls_back_all_target_bounds_and_boost(self):
        c = self.controller([116])
        before = c.snapshot()
        actual_write = c.write
        failed = False

        def fail_once(policy, key, value):
            nonlocal failed
            if key == "scaling_max_freq" and policy.name == "policy36" and not failed:
                failed = True
                raise OSError("simulated kernel write failure")
            actual_write(policy, key, value)

        c.write = fail_once
        with self.assertRaisesRegex(OSError, "simulated"):
            c.apply(2000000)
        self.assertEqual(c.snapshot(), before)

    def test_verify_detects_other_policy_change_without_overwriting_it(self):
        c = self.controller([116])
        actual_write = c.write
        changed = False

        def change_unrelated(policy, key, value):
            nonlocal changed
            actual_write(policy, key, value)
            if key == "scaling_max_freq" and not changed:
                changed = True
                self.put(self.base / "cpufreq/policy0/scaling_max_freq", "2000000")

        c.write = change_unrelated
        with self.assertRaisesRegex(RuntimeError, "Unrelated policy"):
            c.apply(2000000)
        # It restores only our target policies; unrelated external writes remain.
        self.assertEqual(c.snapshot()["policies"]["policy0"]["scaling_max_freq"], "2000000")
        self.assertEqual(c.snapshot()["policies"]["policy35"]["boost"], "1")

    def test_backup_identity_mismatch_stops_before_writes(self):
        c = self.controller([116])
        c.apply(2350000)
        saved = json.loads((self.state / "original.json").read_text())
        saved["identity"]["hostname"] = "different-host"
        (self.state / "original.json").write_text(json.dumps(saved))
        before = c.snapshot()
        with self.assertRaisesRegex(RuntimeError, "different host"):
            c.apply(2000000)
        self.assertEqual(c.snapshot(), before)

    def test_concurrent_change_before_first_write_aborts_without_our_changes(self):
        c = self.controller([116])
        real_snapshot = c.snapshot
        count = 0

        def concurrent_snapshot():
            nonlocal count
            count += 1
            if count == 2:
                self.put(self.base / "cpufreq/policy0/scaling_max_freq", "2000000")
            return real_snapshot()

        c.snapshot = concurrent_snapshot
        with self.assertRaisesRegex(RuntimeError, "concurrently before the first write"):
            c.apply(2000000)
        self.assertEqual(real_snapshot()["policies"]["policy35"]["boost"], "1")
        self.assertEqual(real_snapshot()["policies"]["policy35"]["scaling_min_freq"], "1500000")

    def test_restore_failure_rolls_back_to_the_previous_fixed_policy(self):
        c = self.controller([116])
        c.apply(2000000)
        before = c.snapshot()
        actual_write = c.write
        failed = False

        def fail_once(policy, key, value):
            nonlocal failed
            if key == "scaling_max_freq" and policy.name == "policy36" and not failed:
                failed = True
                raise OSError("simulated restore failure")
            actual_write(policy, key, value)

        c.write = fail_once
        with self.assertRaisesRegex(OSError, "simulated restore failure"):
            c.restore()
        self.assertEqual(c.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
