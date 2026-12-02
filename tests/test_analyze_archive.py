"""Standalone archive-reader regressions; no LAS application imports or services.

Run: python3 -m unittest discover -s tests -p 'test_analyze_archive.py' -v
"""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze_archive.py"
SPEC = importlib.util.spec_from_file_location("analyze_archive", SCRIPT)
analyzer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analyzer)


def current_entries():
    return [
        {"iteration": 0, "tool_call": {"name": "read_file", "args": {"path": "a"}}},
        {"iteration": 1, "tool_call": {"name": "read_file", "args": {"path": "b"}}},
        {"iteration": 1, "tool_call": {"name": "move_file", "args": {"source": "b"}}},
    ]


def archive_data(state):
    return {"manifest.json": {"run_id": "synthetic", "routing_history": []},
            "final_state.json": state}


def capture(command, *args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        command(*args)
    return output.getvalue()


def write_archive(path, data):
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in data.items():
            content = ("\n".join(json.dumps(row) for row in value)
                       if name.endswith(".jsonl") else json.dumps(value))
            archive.writestr(name, content)
    return path


class TraceExtractionTests(unittest.TestCase):
    def test_current_trace(self):
        entries = current_entries()
        self.assertEqual(analyzer._get_trace_entries({"scratchpad": {"react_trace": entries}}),
                         {"react_trace": entries})

    def test_legacy_resume_and_all_indexed_traces_are_preserved(self):
        traces = {"resume_trace": current_entries(),
                  "research_trace_0": [{"tool": "read_file", "args": {}, "iteration": 0}],
                  "research_trace_12345": current_entries()}
        self.assertEqual(analyzer._get_trace_entries({"artifacts": traces}), traces)

    def test_absent_current_trace_uses_legacy(self):
        traces = {"resume_trace": current_entries()}
        self.assertEqual(analyzer._get_trace_entries({"scratchpad": {}, "artifacts": traces}), traces)

    def test_no_traces(self):
        self.assertEqual(analyzer._get_trace_entries({}), {})
        self.assertEqual(analyzer._get_trace_entries({"scratchpad": {}, "artifacts": {}}), {})

    def test_current_wins_over_legacy_even_when_empty(self):
        for entries in ([], current_entries()):
            with self.subTest(entries=entries):
                state = {"scratchpad": {"react_trace": entries},
                         "artifacts": {"resume_trace": current_entries(),
                                       "research_trace_999": current_entries()}}
                self.assertEqual(analyzer._get_trace_entries(state), {"react_trace": entries})

    def test_invalid_current_shape_never_uses_legacy(self):
        for invalid in (None, {}, "not a trace", 42, [None], ["entry"], [current_entries()[0], 2]):
            with self.subTest(invalid=invalid):
                state = {"scratchpad": {"react_trace": invalid},
                         "artifacts": {"resume_trace": current_entries()}}
                with self.assertRaisesRegex(ValueError, "Invalid final_state.scratchpad.react_trace: expected a list of objects"):
                    analyzer._get_trace_entries(state)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="analyze-archive-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def assert_counts(self, data, total, read_count, move_count, trace_label):
        summary = capture(analyzer.cmd_summary, data)
        tools = capture(analyzer.cmd_tools, data)
        for output in (summary, tools):
            self.assertIn(f"  read_file: {read_count}\n", output)
            self.assertIn(f"  move_file: {move_count}\n", output)
        self.assertIn(f"Total: {total} tool calls", tools)
        concurrency = capture(analyzer.cmd_concurrency, data)
        self.assertIn(trace_label, concurrency)
        self.assertIn("iter  0: read_file\n", concurrency)
        self.assertIn("iter  1: read_file, move_file  <-- CONCURRENT (2)", concurrency)
        self.assertIn("2 iterations: 1 concurrent, 1 sequential (max batch: 2)", concurrency)
        other = write_archive(self.directory / "other.zip", data)
        compare = capture(analyzer.cmd_compare, data, str(other))
        rows = [line.split() for line in compare.splitlines()]
        self.assertIn(["read_file", str(read_count), str(read_count), "0"], rows)
        self.assertIn(["move_file", str(move_count), str(move_count), "0"], rows)
        self.assertIn(["TOTAL", str(total), str(total)], rows)

    def test_current_counts_consistent_across_four_commands(self):
        self.assert_counts(archive_data({"scratchpad": {"react_trace": current_entries()}}),
                           3, 2, 1, "=== react_trace (3 tool calls) ===")

    def test_mixed_counts_current_only_across_four_commands(self):
        self.assert_counts(archive_data({"scratchpad": {"react_trace": current_entries()},
                                        "artifacts": {"resume_trace": current_entries(),
                                                      "research_trace_10": current_entries()}}),
                           3, 2, 1, "=== react_trace (3 tool calls) ===")

    def test_multiple_legacy_traces_keep_counts_and_separate_iterations(self):
        data = archive_data({"artifacts": {
            "resume_trace": current_entries(),
            "research_trace_12345": [
                {"iteration": e["iteration"], "tool": e["tool_call"]["name"],
                 "args": e["tool_call"]["args"]} for e in current_entries()]}})
        self.assert_counts(data, 6, 4, 2, "=== resume_trace (3 tool calls) ===")
        output = capture(analyzer.cmd_concurrency, data)
        self.assertIn("=== research_trace_12345 (3 tool calls) ===", output)
        self.assertIn("4 total iterations across 2 traces", output)
        self.assertIn("2 concurrent batches", output)

    def test_absent_and_empty_traces_report_no_tools(self):
        for state in ({}, {"scratchpad": {"react_trace": []},
                           "artifacts": {"resume_trace": current_entries()}}):
            with self.subTest(state=state):
                data = archive_data(state)
                self.assertNotIn("Tool calls:", capture(analyzer.cmd_summary, data))
                self.assertIn("Total: 0 tool calls", capture(analyzer.cmd_tools, data))
                self.assertEqual(capture(analyzer.cmd_concurrency, data),
                                 "No tool trace entries found in final_state.\n")
                other = write_archive(self.directory / "empty.zip", data)
                rows = [line.split() for line in capture(analyzer.cmd_compare, data, str(other)).splitlines()]
                self.assertIn(["TOTAL", "0", "0"], rows)

    def test_invalid_current_rejected_by_all_four_commands_and_both_compare_sides(self):
        invalid = archive_data({"scratchpad": {"react_trace": None},
                                "artifacts": {"resume_trace": current_entries()}})
        valid = archive_data({"scratchpad": {"react_trace": []}})
        valid_path = write_archive(self.directory / "valid.zip", valid)
        invalid_path = write_archive(self.directory / "invalid.zip", invalid)
        calls = [(analyzer.cmd_summary, (invalid,)), (analyzer.cmd_tools, (invalid,)),
                 (analyzer.cmd_concurrency, (invalid,)),
                 (analyzer.cmd_compare, (invalid, str(valid_path))),
                 (analyzer.cmd_compare, (valid, str(invalid_path)))]
        for command, args in calls:
            with self.subTest(command=command.__name__, args=args):
                with self.assertRaisesRegex(ValueError, "Invalid final_state.scratchpad.react_trace"):
                    capture(command, *args)

    def test_traces_preserves_pong_generator_attribution(self):
        data = archive_data({"scratchpad": {"react_trace": None}})
        data["llm_traces.jsonl"] = [
            {"specialist": "triage_architect", "model_id": "synthetic", "latency_ms": 1,
             "response_text": '{"reasoning": "PONG"}'},
            {"specialist": "facilitator_specialist", "model_id": "no_llm_call"},
            {"specialist": "router_specialist", "model_id": "synthetic"},
            {"specialist": "default_responder_specialist", "model_id": "nvidia/nemotron-3-nano",
             "latency_ms": 2429, "response_text": "PONG"}]
        expected = (
            '\n[0] triage_architect (synthetic) - 1ms\n    Response: {"reasoning": "PONG"}...\n'
            '\n[1] facilitator_specialist (no_llm_call) - 0ms\n'
            '\n[2] router_specialist (synthetic) - 0ms\n'
            '\n[3] default_responder_specialist (nvidia/nemotron-3-nano) - 2429ms\n'
            '    Response: PONG...\n')
        self.assertEqual(capture(analyzer.cmd_traces, data), expected)
        path = write_archive(self.directory / "pong.zip", data)
        result = self.cli(path, "traces")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected)

    def cli(self, path, *args):
        return subprocess.run([sys.executable, str(SCRIPT), str(path), *args],
                              capture_output=True, text=True, check=False)

    def test_cli_current_archive_all_count_commands(self):
        path = write_archive(self.directory / "current.zip",
                             archive_data({"scratchpad": {"react_trace": current_entries()}}))
        checks = [("summary", (), "  read_file: 2\n"),
                  ("tools", (), "Total: 3 tool calls"),
                  ("concurrency", (), "1 concurrent, 1 sequential (max batch: 2)"),
                  ("compare", (str(path),), f"{'TOTAL':<20} {3:>10} {3:>10}")]
        for command, args, expected in checks:
            with self.subTest(command=command):
                result = self.cli(path, command, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)

    def test_cli_invalid_current_is_nonzero_not_zero_tools(self):
        path = write_archive(self.directory / "invalid.zip",
                             archive_data({"scratchpad": {"react_trace": "invalid"}}))
        for command in ("summary", "tools", "concurrency", "compare"):
            with self.subTest(command=command):
                args = (str(path),) if command == "compare" else ()
                result = self.cli(path, command, *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid final_state.scratchpad.react_trace: expected a list of objects", result.stderr)
                self.assertNotIn("Total: 0", result.stdout)
                self.assertNotIn("No tool trace entries", result.stdout)


if __name__ == "__main__":
    unittest.main()
