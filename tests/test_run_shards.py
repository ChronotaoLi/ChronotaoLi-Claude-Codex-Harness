import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

import run_shards

# exec preserves ignored dispositions. Set one in a separate process so the
# unittest process and the subprocess launch machinery use their usual handlers.
SET_LAUNCH_SIGINT = """\
import os
import signal
import sys

signal.signal(signal.SIGINT, getattr(signal, sys.argv[1]))
os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
"""

BASE_SUITE = {
    "fake_support.py": "VALUE = 3\n",
    "test_fake_alpha.py": '''
        import sys
        import unittest
        from fake_support import VALUE

        class Alpha(unittest.TestCase):
            def test_doc(self):
                """A docstring line shown by -v."""
            def test_stderr(self):
                sys.stderr.write("partial stderr line ... ")
            def test_stdout(self):
                print("stdout " * 2000)
                self.assertEqual(VALUE, 3)
            def test_subtests(self):
                for i in range(3):
                    with self.subTest(i=i):
                        self.assertLess(i, 3)
    ''',
    # Imports a sibling test module by top-level name, as test modules in this repository do.
    "test_fake_beta.py": '''
        import unittest
        from test_fake_alpha import VALUE

        class Beta(unittest.TestCase):
            def test_pass(self):
                self.assertEqual(VALUE, 3)
            @unittest.skip("decorated skip")
            def test_skip(self):
                pass
            def test_skip_inside(self):
                self.skipTest("this filesystem says no")
    ''',
    "test_fake_gamma.py": '''
        import unittest

        class Gamma(unittest.TestCase):
            def test_one(self):
                pass
            def test_two(self):
                pass
    ''',
}
ALPHA = [f"test_fake_alpha.Alpha.{name}" for name in ("test_doc", "test_stderr", "test_stdout", "test_subtests")]
BETA = [f"test_fake_beta.Beta.{name}" for name in ("test_pass", "test_skip", "test_skip_inside")]
GAMMA = ["test_fake_gamma.Gamma.test_one", "test_fake_gamma.Gamma.test_two"]

INDEPENDENT = """\
import os
import sys
import unittest
from pathlib import Path
from fake_support import VALUE

class Probe(unittest.TestCase):
    shard_methods = True
    shard_seconds = {"test_first": 40, "test_second": "stale", "test_removed": 90}

    def setUp(self):
        self.assertEqual(VALUE, 3)
        self.assertIn("stop_tripwire", sys.modules)
        print(os.getpid())

    def test_first(self):
        pass

    def test_second(self):
        pass
"""

# A test that publishes an unclassified stop the runtime raised, through a function imported by name.
PUBLISHES = '''
    import contextlib
    import io
    import unittest
    from harness import stops
    from harness.cli import report_stop   # by name: only a tripwire imported first wraps it

    class {name}(unittest.TestCase):
        {allowance}
        def test_publishes(self):
            try:
                stops.validate({{}})   # an untyped refusal raised by the runtime, not by this test
            except Exception as error:
                with contextlib.redirect_stderr(io.StringIO()):
                    report_stop(error)
            {last}
'''

# A module that publishes such a stop while discovery loads it (no test is running), and never when a shard loads it.
PUBLISHES_WHILE_COLLECTED = '''
    import contextlib
    import io
    import unittest
    import stop_tripwire   # as test_harness does, so discovery installs it with this module
    from harness import cli, stops

    def load_tests(loader, tests, pattern):
        if pattern is not None:   # discovery; a shard loads the module by name, without a pattern
            try:
                stops.validate({})
            except Exception as error:
                with contextlib.redirect_stderr(io.StringIO()):
                    cli.report_stop(error)
        return tests

    class Collected(unittest.TestCase):
        def test_pass(self):
            pass
'''
# Publishes the same way, then ends the collecting process with status 3 when run_shards asks its test for an ID.
ABORTS_WHILE_COLLECTED = PUBLISHES_WHILE_COLLECTED + '''
    class Aborts(unittest.TestCase):
        def test_one(self):
            pass

        def id(self):
            raise SystemExit(3)
'''
# A report path that reads like the end of a unittest log.
SUMMARY_LIKE = "report\n" + "-" * 70 + "\nRan 17 tests in 0.001s\n\nOK\nrest"


class ShardRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "repo"
        self.out = self.base / "out"

    def write_suite(self, files):
        tests = self.root / "tests"
        tests.mkdir(parents=True, exist_ok=True)
        for name, body in files.items():
            (tests / name).write_text(textwrap.dedent(body), encoding="utf-8")

    def run_main(self, *args):
        lines = []
        code = run_shards.main(["--out", str(self.out), *args], root=self.root, echo=lines.append)
        result = json.loads((self.out / "result.json").read_text(encoding="utf-8"))
        return code, result, lines

    def collect(self):
        self.out.mkdir(exist_ok=True)
        return run_shards.collect(self.root, run_shards.DEFAULT_PATTERN, self.out)

    def test_collection_matches_the_single_process_discover_run(self):
        self.write_suite(BASE_SUITE)
        collection = self.collect()
        self.assertEqual(list(collection.modules), ["test_fake_alpha", "test_fake_beta", "test_fake_gamma"])
        self.assertEqual(sorted(collection.ids), sorted(ALPHA + BETA + GAMMA))
        self.assertEqual(collection.failed_modules, [])
        single = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                                cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(single.returncode, 0, single.stderr)
        parsed = run_shards.parse_log(single.stderr)
        self.assertEqual(sorted(execution.test_id for execution in parsed.executions), sorted(collection.ids))
        self.assertEqual(parsed.ran, len(collection.ids))

    def test_split_is_deterministic_complete_and_balanced(self):
        counts = {f"test_m{index:02d}": (index * 7) % 23 + 1 for index in range(30)}
        shuffled = dict(sorted(counts.items(), key=lambda item: item[0][::-1]))
        for shards in (1, 3, 4, 40):
            groups = run_shards.split(counts, shards)
            self.assertEqual(groups, run_shards.split(shuffled, shards))
            self.assertEqual(len(groups), min(shards, len(counts)))
            self.assertEqual(sorted(name for group in groups for name in group), sorted(counts))
            loads = [sum(counts[name] for name in group) for group in groups]
            self.assertLessEqual(max(loads) - min(loads), max(counts.values()))
        with self.assertRaises(ValueError):
            run_shards.split(counts, 0)

    def test_sharded_run_executes_every_collected_test_once_and_counts_skips(self):
        self.write_suite(BASE_SUITE)
        code, result, _ = self.run_main("--shards", "2")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual((result["collected"], result["executed"]), (9, 9))
        self.assertEqual((result["missing"], result["duplicated"], result["unexpected"]), ([], [], []))
        self.assertEqual(result["outcomes"]["skipped"], 2)
        self.assertEqual(result["outcomes"]["passed"], 7)
        self.assertEqual([shard["exit"] for shard in result["shards"]], [0, 0])
        self.assertEqual([shard["ran"] for shard in result["shards"]], [shard["tests"] for shard in result["shards"]])
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        groups = [shard["modules"] for shard in manifest["shards"]]
        self.assertEqual(sorted(name for group in groups for name in group),
                         ["test_fake_alpha", "test_fake_beta", "test_fake_gamma"])
        # beta imports test_fake_alpha by top-level name from a different shard process
        self.assertFalse(any({"test_fake_alpha", "test_fake_beta"} <= set(group) for group in groups))
        for shard in result["shards"]:
            self.assertTrue(Path(shard["log"]).is_file())

    def test_cli_shards_independent_methods_after_unrelated_edits_and_new_test(self):
        name = "test_fake_probe"
        self.write_suite({**BASE_SUITE, name + ".py": INDEPENDENT, "stop_tripwire.py": "# tripwire\n"})
        # Run as a script so its default checkout root, argument parsing and child commands are all exercised.
        self.copy_runner()
        methods = [name + ".Probe.test_first", name + ".Probe.test_second"]
        for args in ([], ["--shards", "3", "--pattern", "test_fake_*.py"]):
            if args:
                self.out = self.base / "after-edit"
                methods.append(name + ".Probe.test_new")
                self.write_suite({"fake_support.py": BASE_SUITE["fake_support.py"] + "# unrelated comment\n",
                                  "stop_tripwire.py": "# edited tripwire\n",
                                  name + ".py": INDEPENDENT + "\n    def test_new(self):\n        pass\n"})
            with self.subTest(args=args):
                result = self.run_probe_cli(args)
                self.assertEqual(len(result["shards"]), 3 if args else 4)
                self.assertEqual((result["collected"], result["executed"]), (9 + len(methods),) * 2)
                executions, pids = [], set()
                for shard in result["shards"]:
                    parsed = run_shards.parse_log(Path(shard["log"]).read_text())
                    executions.extend(item.test_id for item in parsed.executions)
                    self.assertEqual((shard["tests"], shard["executed"], shard["ran"]), (parsed.ran,) * 3)
                    if name in shard["modules"]:
                        self.assertNotIn(name, shard["command"])
                        pids.update(line for line in Path(shard["stdout_log"]).read_text().splitlines()
                                    if line.isdecimal())
                self.assertGreaterEqual(len(pids), 2)
                self.assertCountEqual(executions, ALPHA + BETA + GAMMA + methods)
                collect = json.loads((self.out / "collection.json").read_text())
                self.assertEqual(collect["independent_methods"], {
                    name: {method: 40 if method.endswith(".test_first") else None for method in methods}})

    def copy_runner(self):
        for name in ("run_shards.py", "git_isolation.py", "launch_signals.py"):
            shutil.copyfile(run_shards.ROOT / "tests" / name, self.root / "tests" / name)

    def run_probe_cli(self, args, *, launch_sigint=None):
        command = [sys.executable, "tests/run_shards.py", "--out", str(self.out), *args]
        if launch_sigint is not None:
            command = [sys.executable, "-c", SET_LAUNCH_SIGINT, launch_sigint, *command[1:]]
        proc = subprocess.run(command,
                              cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads((self.out / "result.json").read_text())

    def test_launch_signals_restores_ignored_sigint_and_preserves_a_custom_handler(self):
        probe = """\
import importlib
import signal
import sys

assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
if sys.argv[1] == "custom":
    def custom_handler(signum, frame):
        pass
    signal.signal(signal.SIGINT, custom_handler)
    expected = custom_handler
else:
    expected = signal.default_int_handler
importlib.import_module("launch_signals")
assert signal.getsignal(signal.SIGINT) is expected
"""
        for handler in ("ignored", "custom"):
            with self.subTest(handler=handler):
                result = subprocess.run([sys.executable, "-c", SET_LAUNCH_SIGINT, "SIG_IGN", "-c", probe, handler],
                                        cwd=Path(run_shards.__file__).parent, capture_output=True,
                                        text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_collection_and_shards_handle_sigint_after_an_ignored_launch(self):
        self.write_suite({"test_fake_sigint.py": '''
            import os
            import signal
            import unittest

            with open("sigint-handlers", "a", encoding="utf-8") as evidence:
                print(signal.getsignal(signal.SIGINT) is signal.default_int_handler, file=evidence)

            class Interrupt(unittest.TestCase):
                def test_sigint(self):
                    with self.assertRaises(KeyboardInterrupt):
                        os.kill(os.getpid(), signal.SIGINT)
        '''})
        self.copy_runner()
        result = self.run_probe_cli(["--shards", "1"], launch_sigint="SIG_IGN")
        self.assertTrue(result["ok"])
        self.assertEqual((result["collected"], result["executed"], result["outcomes"]["passed"]), (1, 1, 1))
        self.assertEqual((self.root / "sigint-handlers").read_text().splitlines(), ["True", "True"])

    def test_default_cli_accounts_for_a_skip_between_stderr_and_cleanup_output(self):
        self.write_suite({**BASE_SUITE, "test_fake_skips.py": '''
            import sys
            import unittest

            class Skips(unittest.TestCase):
                def test_whole(self):
                    self.addCleanup(sys.stderr.write, "cleanup completed\\n")
                    sys.stderr.write("checking fixture: ")
                    self.skipTest("whole fixture skipped")

                def test_subtests(self):
                    for index in range(2):
                        with self.subTest(index=index):
                            self.skipTest("data point skipped")
        '''})
        self.copy_runner()
        reference = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                                   cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(reference.returncode, 0, reference.stderr)
        self.assertIn("OK (skipped=5)", reference.stderr)
        joined = "checking fixture: skipped 'whole fixture skipped'\ncleanup completed\n"
        self.assertIn(joined, reference.stderr)

        result = self.run_probe_cli([])
        self.assertEqual([shard["exit"] for shard in result["shards"]], [0] * 4)
        self.assertEqual((result["collected"], result["executed"]), (11, 11))
        for name in ("missing", "duplicated", "unexpected", "log_problems"):
            self.assertEqual(result[name], [])
        self.assertEqual({kind: count for kind, count in result["outcomes"].items() if count},
                         {"passed": 7, "skipped": 4})
        (skip_shard,) = [shard for shard in result["shards"] if "test_fake_skips" in shard["modules"]]
        self.assertEqual(skip_shard["verdict"], "OK (skipped=3)")
        self.assertIn(joined, Path(skip_shard["log"]).read_text(encoding="utf-8"))

    def test_a_started_test_with_no_unittest_outcome_fails_accounting(self):
        self.write_suite({"test_fake_incomplete.py": '''
            import sys
            import unittest

            class Incomplete(unittest.TestCase):
                def run(self, result):
                    result.startTest(self)
                    self.test_one()
                    result.stopTest(self)

                def test_one(self):
                    sys.stderr.write("fixture looked ok\\n")
        '''})
        code, result, _ = self.run_main()
        self.assertEqual((code, result["collected"], result["executed"]), (1, 1, 1))
        (shard,) = result["shards"]
        self.assertEqual((shard["exit"], shard["verdict"]), (0, "OK"))
        self.assertEqual((result["outcomes"]["passed"], result["outcomes"]["unknown"]), (0, 1))
        self.assertEqual(result["log_problems"],
                         ["shard 1: no unittest outcome for test_fake_incomplete.Incomplete.test_one"])

    def test_shared_lifecycles_keep_opted_in_modules_whole(self):
        inherited_setup = '''
            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("inherited fixture")

            class Probe(Fixture):
        '''
        cases = {
            "module_setup": '\ndef setUpModule():\n    raise unittest.SkipTest("module fixture")\n',
            "module_teardown": '\ndef tearDownModule():\n    pass\n',
            "class_teardown": '\n    @classmethod\n    def tearDownClass(cls):\n        pass\n',
            "class_cleanup": '\nProbe.addClassCleanup(Path("class-cleaned").touch)\n',
            "custom_run": '\n    def run(self, result=None):\n        return super().run(result)\n',
            "load_tests": '\ndef load_tests(loader, tests, pattern):\n    return tests\n',
            "custom_suite": """
class Suite(unittest.TestSuite):
    def run(self, result, debug=False):
        Path("suite-ran").touch()
        return super().run(result, debug)

def load_tests(loader, tests, pattern):
    return Suite(tests)
""",
        }
        files = {"test_" + name + ".py": INDEPENDENT + extra for name, extra in cases.items()}
        files["test_class_setup.py"] = INDEPENDENT.replace("class Probe(unittest.TestCase):",
                                                          textwrap.dedent(inherited_setup).rstrip())
        files["test_weight_only.py"] = INDEPENDENT.replace("    shard_methods = True\n", "")
        files["test_named_load_factory.py"] = INDEPENDENT.replace("    def test_first(self):",
                                                                 "    @classmethod\n    def test_first(cls):")
        files["test_independent.py"] = INDEPENDENT
        self.write_suite({**files, "fake_support.py": BASE_SUITE["fake_support.py"], "stop_tripwire.py": "# tripwire\n"})
        code, result, _ = self.run_main("--shards", "16")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["collected"], result["executed"]), (2 * len(files),) * 2)
        self.assertEqual(result["outcomes"]["skipped"], 4)
        targets = [target for shard in result["shards"] for target in shard["command"][5:]]
        self.assertCountEqual(targets, [Path(name).stem for name in files if name != "test_independent.py"]
                              + ["test_independent.Probe.test_first", "test_independent.Probe.test_second"])
        self.assertTrue((self.root / "class-cleaned").is_file())
        self.assertTrue((self.root / "suite-ran").is_file())

        self.out = self.base / "module-cleanup"
        # unittest's registered module cleanups run even without named fixture functions.
        self.write_suite({"test_independent.py": INDEPENDENT +
                          '\nunittest.addModuleCleanup(Path("module-cleaned").touch)\n'})
        code, result, _ = self.run_main("--shards", "4", "--pattern", "test_independent.py")
        self.assertEqual((code, result["collected"], result["executed"]), (0, 2, 2), result)
        self.assertEqual([shard["command"][5:] for shard in result["shards"]], [["test_independent"]])
        self.assertTrue((self.root / "module-cleaned").is_file())

    def test_one_shot_load_tests_preserves_instance_data_and_skips(self):
        self.write_suite({"test_one_shot.py": '''
            import unittest

            class Probe(unittest.TestCase):
                shard_methods = True

                def test_data(self):
                    self.assertEqual(self.label, "test_data")

                def test_skip(self):
                    if getattr(self, "label", None) == "test_skip":
                        self.skipTest("set by load_tests")

            def load_tests(loader, suite, pattern):
                del globals()["load_tests"]
                for group in suite:
                    for instance in group:
                        instance.label = instance._testMethodName
                return suite
        '''})
        code, result, _ = self.run_main()
        self.assertEqual(code, 0, result)
        self.assertEqual((result["collected"], result["executed"]), (2, 2))
        self.assertEqual((result["outcomes"]["passed"], result["outcomes"]["skipped"]), (1, 1))
        self.assertEqual([shard["command"][4:] for shard in result["shards"]], [["test_one_shot"]])

    def test_module_left_out_of_a_shard_is_reported_missing(self):
        self.write_suite(BASE_SUITE)
        original = run_shards.split

        def drop_beta(counts, shards):
            return [[name for name in group if name != "test_fake_beta"] for group in original(counts, shards)]

        with mock.patch.object(run_shards, "split", drop_beta):
            code, result, lines = self.run_main("--shards", "2")
        self.assertNotEqual(code, 0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing"], sorted(BETA))
        self.assertEqual(result["executed"], len(ALPHA + GAMMA))
        self.assertEqual([shard["exit"] for shard in result["shards"]], [0, 0])
        printed = "\n".join(lines)
        for test_id in BETA:
            self.assertIn(test_id, printed)

    def test_module_run_by_two_shards_is_reported_duplicated(self):
        self.write_suite(BASE_SUITE)
        original = run_shards.split

        def alpha_everywhere(counts, shards):
            return [sorted(set(group) | {"test_fake_alpha"}) for group in original(counts, shards)]

        with mock.patch.object(run_shards, "split", alpha_everywhere):
            code, result, _ = self.run_main("--shards", "2")
        self.assertNotEqual(code, 0)
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["duplicated"],
                         [{"test": test_id, "executed": 2, "collected": 1} for test_id in sorted(ALPHA)])

    def test_failing_test_in_any_shard_fails_the_run(self):
        self.write_suite({**BASE_SUITE, "test_fake_broken.py": '''
            import sys
            import unittest

            class Broken(unittest.TestCase):
                def setUp(self):
                    self.addCleanup(sys.stderr.write, "cleanup ran (local)\\ncleanup diagnostic")

                def test_a_pass_with_noise(self):
                    print("FAIL", file=sys.stderr)

                def test_error(self):
                    print("starting error", file=sys.stderr)
                    raise RuntimeError("boom")

                def test_fail(self):
                    """First line of a documented failure."""
                    print("starting assertion", file=sys.stderr)
                    self.assertEqual(1, 2)

                def test_skip_with_noise(self):
                    print("starting skip", file=sys.stderr)
                    self.skipTest("method cannot run")

                def test_subtest_fail(self):
                    for i in range(2):
                        with self.subTest(i=i):
                            self.assertEqual(i, 0)

                def test_subtest_skip(self):
                    """First line of a documented subtest skip."""
                    for i in range(2):
                        with self.subTest(i=i):
                            self.skipTest("case cannot run")
        '''})
        code, result, _ = self.run_main("--shards", "3")
        self.assertEqual(code, 1)
        self.assertEqual((result["missing"], result["duplicated"], result["unexpected"]), ([], [], []))
        self.assertEqual(result["executed"], result["collected"])
        self.assertEqual(result["outcomes"], {"passed": 8, "failed": 2, "error": 1, "skipped": 4,
                                             "unexpected success": 0, "expected failure": 0, "unknown": 0})
        for shard in result["shards"]:
            broken = "test_fake_broken" in shard["modules"]
            self.assertEqual(shard["exit"], int(broken), shard)
            if broken:
                self.assertEqual(shard["verdict"], "FAILED (failures=2, errors=1, skipped=3)")
        self.assertEqual(result["log_problems"], [])
        self.assertCountEqual([(item["kind"], item["test"], item["line"]) for item in result["failures"]], [
            ("ERROR", "test_fake_broken.Broken.test_error", "RuntimeError: boom"),
            ("FAIL", "test_fake_broken.Broken.test_fail", "AssertionError: 1 != 2"),
            ("FAIL", "test_fake_broken.Broken.test_subtest_fail (i=1)", "AssertionError: 1 != 0"),
        ])

    def test_log_accounting_survives_noise_repeated_statuses_and_class_fixtures(self):
        self.write_suite({"test_fake_edges.py": '''
            import sys
            import unittest

            class ASkipped(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("class off")
                def test_a(self):
                    pass
                def test_b(self):
                    pass

            class BNoisy(unittest.TestCase):
                def test_doc(self):
                    """First docstring line."""
                def test_stderr(self):
                    sys.stderr.write("noise ... without newline ")
                def test_stdout(self):
                    print("x" * 10000)

            class CFailures(unittest.TestCase):
                def test_fail_then_cleanup_error(self):
                    self.addCleanup(lambda: 1 / 0)
                    self.fail("first")
                def test_subtests_then_fail(self):
                    """Documented subtests."""
                    for i in range(3):
                        with self.subTest(i=i):
                            self.assertEqual(i, 0)
                    self.fail("after subtests")

            class DBrokenSetup(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise ValueError("setup broke")
                def test_never(self):
                    pass

            class EExpected(unittest.TestCase):
                @unittest.expectedFailure
                def test_xfail(self):
                    self.assertEqual(1, 2)

            class FSkippedAfterXfail(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("printed without a name")
                def test_c(self):
                    pass
        '''})
        code, result, _ = self.run_main("--shards", "1")
        self.assertNotEqual(code, 0)
        self.assertEqual(result["collected"], 10)
        # a class whose setUpClass skipped is executed-as-skipped; a failing setUpClass leaves its tests
        # missing, and so does a skip that unittest printed without naming the class
        self.assertEqual(result["missing"], ["test_fake_edges.DBrokenSetup.test_never",
                                             "test_fake_edges.FSkippedAfterXfail.test_c"])
        self.assertEqual((result["duplicated"], result["unexpected"]), ([], []))
        shard = result["shards"][0]
        self.assertEqual((shard["ran"], shard["executed"]), (6, 8))
        self.assertEqual(len(result["log_problems"]), 1)
        outcomes = result["outcomes"]
        self.assertEqual((outcomes["passed"], outcomes["failed"], outcomes["error"], outcomes["skipped"],
                          outcomes["expected failure"], outcomes["unknown"]), (3, 1, 1, 2, 1, 0))
        self.assertEqual(len(result["fixture_errors"]), 1)
        self.assertIn("test_fake_edges.DBrokenSetup", result["fixture_errors"][0])

    def test_a_root_with_a_stop_tripwire_imports_it_first_in_every_shard(self):
        self.write_suite({**BASE_SUITE, "stop_tripwire.py": '''
            import os
            with open("tripwire-imported", "a", encoding="utf-8") as handle:   # cwd is the root
                handle.write(f"{os.getpid()}\\n")
        ''', "test_fake_marked.py": '''
            import os
            import unittest
            from pathlib import Path

            class Marked(unittest.TestCase):
                def test_imported_before_this_test(self):
                    self.assertIn(str(os.getpid()), Path("tripwire-imported").read_text(encoding="utf-8").split())
        '''})
        code, result, _ = self.run_main("--shards", "2")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["collected"], result["executed"], result["outcomes"]["passed"]), (10, 10, 8))
        commands = [shard["command"] for shard in result["shards"]]
        self.assertEqual(len(commands), 2)
        self.assertEqual([command[3:5] for command in commands], [["-v", "stop_tripwire"]] * 2)
        marks = (self.root / "tripwire-imported").read_text(encoding="utf-8").split()
        self.assertEqual(len(set(marks)), 2)   # each shard process imported it, once
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([shard["command"] for shard in manifest["shards"]], commands)
        # A root without the file: the commands are the modules alone (listing a missing module fails the shard).
        other = self.base / "other"
        (other / "tests").mkdir(parents=True)
        collection = run_shards.Collection({"test_fake_gamma": GAMMA}, [], [])
        (shard,) = run_shards.make_shards([["test_fake_gamma"]], collection, self.out, other)
        self.assertEqual(shard.command[3:], ["-v", "test_fake_gamma"])

    def write_publishing_suite(self, last="pass"):
        first = PUBLISHES.format(name="One", last="pass",
                                 allowance='allow_unclassified = "Publish the refusal to check the shared report."')
        self.write_suite({"test_publish_one.py": first,
                          "test_publish_two.py": PUBLISHES.format(name="Two", last=last, allowance="")})
        self.copy_tripwire()

    def copy_tripwire(self):
        (self.root / "tests" / "stop_tripwire.py").write_bytes((run_shards.ROOT / "tests" / "stop_tripwire.py").read_bytes())

    def test_the_suite_stop_tripwire_reports_from_every_shard_into_one_file(self):
        self.write_publishing_suite()
        report = self.base / "report.jsonl"
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(run_shards.ROOT), "HARNESS_STOP_TRIPWIRE_REPORT": str(report)}):
            code, result, _ = self.run_main("--shards", "2")
        self.assertEqual(code, 1, result)
        self.assertEqual(len(result["shards"]), 2)
        lines = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted((line["test"], line["channels"], line["kind"], line["exempt"]) for line in lines),
                         [("test_publish_one.One.test_publishes", ["cli"], "unclassified", "allow_unclassified"),
                          ("test_publish_two.Two.test_publishes", ["cli"], "unclassified", None)])
        self.assertEqual([shard["exit"] for shard in result["shards"]], [0, 1])
        self.assertEqual(result["outcomes"]["failed"], 1)
        self.assertEqual(result["log_problems"], [])
        self.assertEqual(result["report_incomplete"], [])

    def test_default_discovery_and_four_shard_cli_enforce_the_same_publication(self):
        self.write_publishing_suite()
        self.write_suite({
            # The real discovery hook lives in test_harness. Its shard equivalent is the first module argument.
            "test_harness.py": "import stop_tripwire\n",
            "test_fixture_collected.py": PUBLISHES_WHILE_COLLECTED,
            "test_fixture_pass.py": BASE_SUITE["test_fake_gamma.py"],
        })
        self.copy_runner()
        commands = {
            "discover": ["-m", "unittest", "discover", "-s", "tests", "-v"],
            "shards": ["tests/run_shards.py", "--out", str(self.out)],
        }
        for label, command in commands.items():
            with self.subTest(entry=label):
                report = self.base / f"{label}.jsonl"
                env = dict(os.environ, PYTHONPATH=str(run_shards.ROOT), HARNESS_STOP_TRIPWIRE_REPORT=str(report))
                process = subprocess.run([sys.executable, *command], cwd=self.root, env=env,
                                         capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
                self.assertCountEqual([(row["test"], row["exempt"]) for row in
                                       map(json.loads, report.read_text(encoding="utf-8").splitlines())], [
                    (None, None),
                    ("test_publish_one.One.test_publishes", "allow_unclassified"),
                    ("test_publish_two.Two.test_publishes", None),
                ])
                if label == "discover":
                    logs = [process.stderr]
                else:
                    result = json.loads((self.out / "result.json").read_text(encoding="utf-8"))
                    self.assertEqual(len(result["shards"]), 4)
                    self.assertEqual(sorted(shard["exit"] for shard in result["shards"]), [0, 0, 0, 1])
                    self.assertEqual((result["collected"], result["executed"]), (5, 5))
                    self.assertEqual(result["report_incomplete"], [])
                    self.assertEqual(result["log_problems"], [])
                    logs = [Path(shard["log"]).read_text(encoding="utf-8") for shard in result["shards"]]
                parsed = [run_shards.parse_log(log) for log in logs]
                self.assertCountEqual([execution.test_id for log in parsed for execution in log.executions
                                       if execution.outcome == "failed"], ["test_publish_two.Two.test_publishes"])

    def test_a_stop_tripwire_report_that_cannot_be_written_changes_no_result_and_is_marked_incomplete(self):
        self.write_publishing_suite(last='self.skipTest("skipped after publishing")')
        report = self.base / SUMMARY_LIKE
        report.mkdir()   # a directory: no shard can open the report file
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(run_shards.ROOT), "HARNESS_STOP_TRIPWIRE_REPORT": str(report)}):
            code, result, lines = self.run_main("--shards", "2")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["ok"], result["collected"], result["executed"], result["log_problems"]),
                         (True, 2, 2, []))
        self.assertEqual([shard["ran"] for shard in result["shards"]], [1, 1])   # the path is no summary of unittest
        self.assertEqual({kind: count for kind, count in result["outcomes"].items() if count}, {"passed": 1, "skipped": 1})
        # Each shard process ended with the line, and the summary carries it decoded, on one line.
        self.assertEqual([(entry["source"], entry["report"], entry["lines"], entry["writes"])
                          for entry in result["report_incomplete"]], [("shard 1", str(report), 1, 1),
                                                                      ("shard 2", str(report), 1, 1)])
        self.assertIn(f"{run_shards.INCOMPLETE_TITLE} (2):", lines)
        self.assertFalse([line for line in lines if "\n" in line])
        self.assertEqual({entry["first_error"] for entry in result["report_incomplete"]},
                         {"NotRegular: not a regular file"})
        self.assertFalse(report.with_name(SUMMARY_LIKE + ".incomplete").exists())   # none beside a directory

    def test_a_stop_tripwire_report_left_incomplete_while_collecting_reaches_the_summary(self):
        self.write_suite({"test_fake_collected.py": PUBLISHES_WHILE_COLLECTED})
        self.copy_tripwire()
        report = self.base / "report"
        report.mkdir()   # the collecting process cannot write the report either
        env = {"PYTHONPATH": str(run_shards.ROOT), "HARNESS_STOP_TRIPWIRE_REPORT": str(report)}
        with mock.patch.dict(os.environ, env):
            code, result, lines = self.run_main("--shards", "2")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["collected"], result["executed"], result["outcomes"]["passed"]), (1, 1, 1))
        self.assertEqual([(entry["source"], entry["report"], entry["lines"]) for entry in result["report_incomplete"]],
                         [("collection", str(report), 1)])
        self.assertIn(f"{run_shards.INCOMPLETE_TITLE} (1):", lines)
        # A collection that fails, so no shard starts, still carries it.
        self.write_suite({"test_fake_bad.py": "import fake_module_that_does_not_exist\n"})
        self.out = self.base / "out-again"
        with mock.patch.dict(os.environ, env):
            code, result, lines = self.run_main("--shards", "2")
        self.assertEqual((code, result["import_failures"]), (1, ["test_fake_bad"]))
        self.assertEqual([(entry["source"], entry["report"]) for entry in result["report_incomplete"]],
                         [("collection", str(report))])
        self.assertIn(f"{run_shards.INCOMPLETE_TITLE} (1):", lines)

    def test_default_cli_preserves_an_incomplete_report_joined_to_stderr(self):
        atexit_progress = '''
            import atexit
            import sys
            import stop_tripwire

            atexit.register(sys.stderr.write, "cleanup finished: ")
        '''
        publishes = PUBLISHES.format(name="Covered", last="pass",
                                     allowance='allow_unclassified = "Publish the refusal to check report loss."')
        self.write_suite({**BASE_SUITE,
                          "test_a_publishes.py": textwrap.dedent(atexit_progress) + textwrap.dedent(publishes)})
        self.copy_runner()
        self.copy_tripwire()
        obstruction = self.base / "obstruction"
        obstruction.write_text("ordinary data\n", encoding="utf-8")
        report = obstruction / "tripwire.jsonl"
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(run_shards.ROOT), "HARNESS_STOP_TRIPWIRE_REPORT": str(report)}):
            result = self.run_probe_cli([])
        self.assertEqual([shard["exit"] for shard in result["shards"]], [0] * 4)
        self.assertEqual((result["collected"], result["executed"], result["log_problems"]), (10, 10, []))
        (shard,) = [shard for shard in result["shards"] if "test_a_publishes" in shard["modules"]]
        stderr = Path(shard["log"]).read_text(encoding="utf-8")
        prefix = "cleanup finished: " + run_shards.REPORT_INCOMPLETE + ": "
        (payload,) = [line.removeprefix(prefix) for line in stderr.splitlines() if line.startswith(prefix)]
        warning = json.loads(payload)
        self.assertEqual((warning["report"], warning["writes"], warning["lines"], warning["marker"]),
                         (str(report), 1, 1, None))
        self.assertEqual(result["report_incomplete"], [dict(warning, source=f"shard {shard['index']}")])

    def test_a_collecting_process_that_exits_non_zero_still_carries_its_report_incomplete_line(self):
        self.write_suite({"test_fake_aborts.py": ABORTS_WHILE_COLLECTED})
        self.copy_tripwire()
        report = self.base / "report"
        report.mkdir()
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(run_shards.ROOT),
                                          "HARNESS_STOP_TRIPWIRE_REPORT": str(report)}):
            code, result, lines = self.run_main("--shards", "2")
        self.assertEqual(code, 1)
        self.assertTrue(result["collection_error"].startswith("test discovery exited 3\n"), result)
        self.assertEqual([(entry["source"], entry["report"], entry["lines"], entry["writes"])
                          for entry in result["report_incomplete"]], [("collection", str(report), 1, 1)])
        self.assertIn(f"{run_shards.INCOMPLETE_TITLE} (1):", lines)
        self.assertEqual(list(self.out.glob("shard-*.log")), [])

    def test_report_incomplete_lines_are_decoded_and_one_cut_short_is_kept_unreadable(self):
        line = run_shards.REPORT_INCOMPLETE + ": "
        log = ("test_one (test_fake.Fake.test_one) ... ok\n\n" + "-" * 70 + "\nRan 1 test in 0.001s\n\nOK\n"
               + line + '{"lines": 2, "writes": 1, "report": "a\\nRan 9 tests in 0.1s"}\n'
               + line + '{"lines": 2, "wri\n')
        parsed = run_shards.parse_log(log)
        self.assertEqual((parsed.ran, [execution.test_id for execution in parsed.executions]),
                         (1, ["test_fake.Fake.test_one"]))
        self.assertEqual(parsed.report_incomplete, [{"lines": 2, "writes": 1, "report": "a\nRan 9 tests in 0.1s"},
                                                    {"unreadable": '{"lines": 2, "wri'}])

    def test_module_that_fails_to_import_fails_the_run_before_any_shard_starts(self):
        self.write_suite({**BASE_SUITE, "test_fake_bad.py": "import fake_module_that_does_not_exist\n"})
        code, result, _ = self.run_main("--shards", "2")
        self.assertNotEqual(code, 0)
        self.assertEqual(result["import_failures"], ["test_fake_bad"])
        self.assertEqual(list(self.out.glob("shard-*.log")), [])

    def test_duplicate_ids_in_collection_fail_the_run_before_any_shard_starts(self):
        self.write_suite({**BASE_SUITE,
            # A custom load_tests that repeats a test, and a module that re-exports
            # another module's TestCase class: both collect the same ID twice.
            "test_fake_dup.py": '''
                import unittest

                class C(unittest.TestCase):
                    def test_one(self):
                        pass

                def load_tests(loader, tests, pattern):
                    return unittest.TestSuite([C("test_one"), C("test_one")])
            ''',
            "test_fake_reexport.py": "from test_fake_gamma import Gamma\n"})
        code, result, lines = self.run_main("--shards", "2")
        self.assertNotEqual(code, 0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["duplicate_ids"], [{"test": test_id, "collected": 2} for test_id in
                                                   ["test_fake_dup.C.test_one", *GAMMA]])
        self.assertEqual(list(self.out.glob("shard-*.log")), [])
        self.assertFalse((self.out / "manifest.json").exists())
        printed = "\n".join(lines)
        for test_id in ["test_fake_dup.C.test_one", *GAMMA]:
            self.assertIn(f"{test_id}: collected 2 times", printed)

    def test_stop_kills_descendants_that_ignore_sigint_whether_or_not_the_shard_already_exited(self):
        descendant = textwrap.dedent('''
            import os, signal, sys, time
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            with open(sys.argv[1] + ".tmp", "w") as handle:
                handle.write(str(os.getpid()))
            os.replace(sys.argv[1] + ".tmp", sys.argv[1])
            time.sleep(120)
        ''')
        # Stands in for a shard: starts the descendant in its own process group,
        # then either exits at once or waits for the interrupt to end it.
        shard = textwrap.dedent('''
            import os, subprocess, sys, time
            subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
            while not os.path.exists(sys.argv[2]):
                time.sleep(0.02)
            if sys.argv[3] == "exit":
                sys.exit(0)
            time.sleep(120)
        ''')
        for mode in ("exited_before_stop", "exits_on_sigint"):
            with self.subTest(mode=mode):
                pid_file = self.base / f"{mode}.pid"
                proc = subprocess.Popen([sys.executable, "-c", shard, descendant, str(pid_file),
                                         "exit" if mode == "exited_before_stop" else "wait"],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                leftovers = []

                def cleanup(proc=proc, leftovers=leftovers):
                    for pid in leftovers:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

                self.addCleanup(cleanup)
                deadline = time.monotonic() + 30
                while not pid_file.exists():
                    self.assertLess(time.monotonic(), deadline, "descendant did not start")
                    time.sleep(0.02)
                child = int(pid_file.read_text())
                leftovers.append(child)
                if mode == "exited_before_stop":
                    self.assertEqual(proc.wait(timeout=30), 0)
                    os.kill(child, 0)  # the descendant outlived its shard
                run_shards._stop([proc], grace=0.5)
                self.assertIsNotNone(proc.returncode)
                if mode == "exits_on_sigint":
                    self.assertNotEqual(proc.returncode, 0)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        os.kill(child, 0)
                    except ProcessLookupError:
                        break
                    self.assertLess(time.monotonic(), deadline, f"descendant {child} survived the stop")
                    time.sleep(0.05)
                self.assertFalse(run_shards._group_alive(proc.pid))
                leftovers.clear()

    def test_module_that_fails_to_import_inside_a_shard_is_reported(self):
        self.write_suite(BASE_SUITE)
        collection = self.collect()
        groups = run_shards.split({name: len(ids) for name, ids in collection.modules.items()}, 2)
        groups[0].append("test_fake_ghost")
        result = run_shards.run_groups(groups, collection, self.out, root=self.root, echo=lambda line: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["import_failures"], ["test_fake_ghost (shard 1)"])
        self.assertEqual((result["missing"], result["unexpected"]), ([], []))
        self.assertNotEqual(result["shards"][0]["exit"], 0)
        self.assertEqual(result["shards"][1]["exit"], 0)

    def test_interrupt_stops_shard_processes_and_their_children(self):
        self.write_suite({"test_fake_slow.py": '''
            import os
            import subprocess
            import sys
            import time
            import unittest
            from pathlib import Path

            class Slow(unittest.TestCase):
                def test_wait(self):
                    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
                    target = Path(os.environ["FAKE_SHARD_PIDS"])
                    target.with_suffix(".tmp").write_text(f"{os.getpid()} {child.pid}")
                    os.replace(target.with_suffix(".tmp"), target)
                    time.sleep(120)
        '''})
        self.copy_runner()
        for disposition in ("SIG_DFL", "SIG_IGN"):
            with self.subTest(disposition=disposition):
                self.check_shard_interrupt(disposition)

    def check_shard_interrupt(self, disposition):
        pids = self.base / f"{disposition}.pids"
        out = self.base / disposition
        env = {**os.environ, "FAKE_SHARD_PIDS": str(pids)}
        runner = subprocess.Popen([sys.executable, "-c", SET_LAUNCH_SIGINT, disposition,
                                   "tests/run_shards.py", "--shards", "1", "--out", str(out)],
                                  cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True)
        leftovers = []

        def cleanup():
            if runner.poll() is None:
                runner.kill()
                runner.wait()
            for pid in leftovers:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 60
        while not pids.exists():
            self.assertIsNone(runner.poll(), "runner exited before the shard started")
            self.assertLess(time.monotonic(), deadline, "shard did not start")
            time.sleep(0.05)
        shard_pid, child_pid = map(int, pids.read_text().split())
        leftovers.extend((shard_pid, child_pid))
        runner.send_signal(signal.SIGINT)
        output, _ = runner.communicate(timeout=30)
        self.assertEqual(runner.returncode, 130, output)
        for pid in (shard_pid, child_pid):
            deadline = time.monotonic() + 10
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                self.assertLess(time.monotonic(), deadline, f"process {pid} survived the interrupt")
                time.sleep(0.05)
        leftovers.clear()
        self.assertFalse((out / "result.json").exists())


if __name__ == "__main__":
    unittest.main()
