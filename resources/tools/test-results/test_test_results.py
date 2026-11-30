import base64
import csv
import gzip
import io
import json
import tempfile
import unittest
import zlib
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

import test_results as app


TAGS = ("NIC_Intel-E810CQ", "DRV_VFIO_PCI", "128KB", "2C", "4T2C", "IP4BASE", "ethip4-ip4base")
MRR = "Maximum Receive Rate trial results in packets per second: "
BASE = "https://example.invalid/run"


def embedded_report(tests, version=None, split=True):
    """Build the same indexed strings and arrays as Robot's generated report."""
    strings = ["*"]

    def insert(value, compressed=False):
        strings.append(base64.b64encode(zlib.compress(value.encode())).decode() if compressed else "*" + value)
        return len(strings) - 1

    records = []
    for name, tags, passed, message in tests:
        records.append([insert(name), 0, 0, [insert(tag) for tag in tags],
                        [int(passed), 0, 100, insert(message, compressed=True)], []])
    metadata = [insert("DUT version"), insert(version)] if version else []
    suite = [0, 0, 0, 0, metadata, [1, 0, 100], [], records]
    if split:
        declarations = f"window.sPart0 = {json.dumps(records)};\n"
        tree = json.dumps(suite[:7])[:-1] + ",window.sPart0]"
    else:
        declarations = ""
        tree = json.dumps(suite)
    midpoint = len(strings) // 2
    return (
        declarations + f'window.output["suite"] = {tree};\n'
        + 'window.output["strings"] = [];\n'
        + "".join(f'window.output["strings"] = window.output["strings"].concat({json.dumps(chunk)});\n'
                  for chunk in (strings[:midpoint], strings[midpoint:]))
    )


def run_row(**changes):
    return {
        "DUT": "vpp", "Node": "node", "Testbed": "bed", "Job type": "iterative",
        "Test type": "mrr", "Log": BASE, **changes,
    }


class RobotReportTests(unittest.TestCase):
    def test_split_tree_and_compressed_message_with_status_tags_and_version(self):
        report = embedded_report([
            ("128KB-2c-ethip4-ip4base-mrr", TAGS, True, MRR + "[1, 3]"),
            ("failed", (), False, MRR + "[999]"),
        ], version="26.10-test")
        first, failed = app.parse_report(report)
        self.assertEqual(first, app.RobotTest("128KB-2c-ethip4-ip4base-mrr", TAGS, True, MRR + "[1, 3]", "26.10-test"))
        self.assertFalse(failed.passed)
        self.assertEqual(failed.message, "")
        identity = dict(zip(app.IDENTITY_COLUMNS, app.test_identity(run_row(), first, "mrr")))
        for name, expected in {"NIC": "Intel-E810CQ", "Driver": "VFIO_PCI", "Framesize": "128KB",
                               "Number of cores": "2c", "Test area": "ethip4-ip4base"}.items():
            self.assertEqual(identity[name], expected)

    def test_absent_version_and_unknown_fields_remain_blank(self):
        record, = app.parse_report(embedded_report([("unlabeled", (), True, "no measurements")], split=False))
        identity = app.test_identity(run_row(), record, "mrr")
        self.assertIsNone(record.version)
        self.assertEqual(identity[5:10], (None,) * 5)

    def test_non_robot_html_fails_with_context(self):
        with self.assertRaisesRegex(app.ReportError, "Robot suite data not found"):
            app.parse_report("<html>no report</html>")


class MeasurementTests(unittest.TestCase):
    def test_trial_families_use_population_deviation(self):
        out = app.parse_measurements("mrr", MRR + "[1, 3]")
        self.assertEqual(out, [("mrr", app.Measurement("pps", 2, 1))])
        out = app.parse_measurements("gso", "iPerf3 trial results in Gbits per second: ['10', '14']")
        self.assertEqual(out, [("gso", app.Measurement("Gbs", 12, 2))])

    def test_ndrpdr_reads_pps_and_ignores_bandwidth(self):
        out = app.parse_measurements("ndrpdr", "NDR: 5e5 pps, 3 Gbps\nPDR: 6e5 pps, 4 Gbps\nLatency at 90%")
        self.assertEqual(out, [("ndr", app.Measurement("pps", 500000)), ("pdr", app.Measurement("pps", 600000))])

    def test_parses_cps_trials_and_search_results(self):
        message = "Maximum Receive Rate trial results in estimated connections per second: [10, 14]"
        self.assertEqual(app.parse_measurements("mrr", message), [("mrr", app.Measurement("cps", 12, 2))])
        message = "NDR: 42 CPS\nPDR: 43 cps"
        self.assertEqual(app.parse_measurements("ndrpdr", message),
                         [("ndr", app.Measurement("cps", 42)), ("pdr", app.Measurement("cps", 43))])

    def test_hoststack_selects_metric_from_each_variant(self):
        cases = (
            ("Transfer Rate: 600 [Kbytes/sec]\nConnection cps rate: 100.5 per sec", "cps", 100.5),
            ("Connection rps rate: 210.75 per sec\nCompleted requests: 100000", "rps", 210.75),
            ('{"CLIENT RESULTS":"Streamed", "tx bytes":"127 (0x7f)", "client tx bytes":"122"}'
             '{"SERVER RESULTS":"Streamed", "tx bytes":"128", "rx bytes":"130"}', "bps", 127),
            ('{"bytes":123,"bits_per_second":456.78,"sender":true}', "bps", 456.78),
            ('{"role":"client","rx_bits_per_second":10,"tx_bits_per_second":400}'
             '{"role":"server","rx_bits_per_second":500.5,"tx_bits_per_second":25}', "bps", 500.5),
        )
        for message, unit, value in cases:
            with self.subTest(unit=unit, value=value):
                self.assertEqual(app.parse_measurements("hoststack", message),
                                 [("hoststack", app.Measurement(unit, value))])

    def test_soak_reads_only_lower_bound_for_pps_or_cps(self):
        for unit in ("pps", "CPS"):
            message = f"PLRsearch lower bound: 1.25e3 {unit}, 2 Gbps\nPLRsearch upper bound: 1.5e3 {unit}"
            self.assertEqual(app.parse_measurements("soak", message),
                             [("soak", app.Measurement(unit.lower(), 1250))])

    def test_invalid_trial_values_produce_no_measurement(self):
        for payload in ("[]", "[1, 'nan']", "[2, 'no value']"):
            self.assertEqual(app.parse_measurements("mrr", MRR + payload), [])


class ReportingTests(unittest.TestCase):
    def test_iterative_statistics_are_separate_for_each_unit(self):
        cases = (
            ("mrr",
             lambda scale: f"{MRR}[{10 * scale}]\n"
                           f"Maximum Receive Rate trial results in estimated connections per second: [{100 * scale}]",
             {("mrr", "pps"): (2, 20, 10), ("mrr", "cps"): (2, 200, 100)}),
            ("ndrpdr",
             lambda scale: f"NDR: {10 * scale} pps\nPDR: {20 * scale} pps\n"
                           f"NDR: {100 * scale} CPS\nPDR: {200 * scale} CPS",
             {("ndr", "pps"): (2, 20, 10), ("ndr", "cps"): (2, 200, 100),
              ("pdr", "pps"): (2, 40, 20), ("pdr", "cps"): (2, 400, 200)}),
        )
        for family, message, expected in cases:
            with self.subTest(family=family), tempfile.TemporaryDirectory() as directory:
                reports = [
                    ([app.RobotTest(f"128KB-2c-ethip4-ip4base-{family}", TAGS, True, message(scale))], "cache")
                    for scale in (1, 3)
                ]
                runs = [run_row(**{"Test type": family, "Log": f"{BASE}/{i}"}) for i in (1, 2)]
                with patch.object(app, "_read_one", side_effect=reports), redirect_stdout(io.StringIO()):
                    rows = app.process_runs(runs, Path(directory), refresh=False, workers=1)
                self.assertEqual(
                    {(family, unit): (count, value, deviation)
                     for *_, family, count, unit, value, deviation, _, _, _ in rows},
                    expected,
                )

    def test_outlier_filter_and_one_run_rules(self):
        row = app.summarize((), "pps", [1.0, 1.0, 1.0, 1.0, 21.0])
        self.assertEqual(row, (5, "pps", 5.0, 8.0, 1.0, 0.0, "21.0"))
        self.assertEqual(app.summarize((), "pps", [21.0]), (1, "pps", 21.0, None, 21.0, None, None))
        self.assertEqual(app.summarize((), None, []), (0, None, None, None, None, None, None))

    def test_cli_downloads_one_report_per_run_uses_cache_and_writes_outputs(self):
        name = "128KB-2c-ethip4-ip4base-mrr"
        rows = [run_row(Log=f"{BASE}/{number}") for number in (1, 2, 3)] + [run_row(Log="")]
        rows[2]["Job type"] = "coverage"
        reports = {
            f"{row['Log']}/report.html.gz": gzip.compress(embedded_report([
                (name, TAGS, True, MRR + str(trials)),
                (name, TAGS, False, MRR + "[1000000]"),
            ]).encode())
            for row, trials in zip(rows, ([1, 3], [4, 6, 8, 10], [20, 24]))
        }

        def fetch(request, timeout):
            return io.BytesIO(reports[request.full_url])

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "runs.csv"
            with source.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
            initial = source.read_bytes()
            args = ["--input", str(source), "--cache-dir", str(folder / "cache"),
                    "--output-dir", str(folder), "--workers", "2"]
            with patch.object(app.urllib.request, "urlopen", side_effect=fetch) as urlopen:
                with redirect_stdout(io.StringIO()) as progress:
                    self.assertEqual(app.main(args), 0)
                    self.assertEqual(app.main(args), 0)
                self.assertIn("download:", progress.getvalue())
                self.assertIn("cache:", progress.getvalue())
                self.assertEqual(Counter(call.args[0].full_url for call in urlopen.call_args_list),
                                 Counter(reports.keys()))
            self.assertEqual(source.read_bytes(), initial)
            with (folder / "test-results.csv").open(newline="") as stream:
                reader = csv.DictReader(stream)
                self.assertEqual(tuple(reader.fieldnames), app.OUTPUT_COLUMNS)
                coverage, iterative = list(reader)
            self.assertEqual((coverage["Number of runs"], coverage["Value"], coverage["Standard deviation"]),
                             ("1", "22.0", ""))
            self.assertEqual((iterative["Number of runs"], iterative["Value"], iterative["Standard deviation"]),
                             ("2", "4.5", "2.5"))
            workbook = load_workbook(folder / "test-results.xlsx")
            try:
                sheet = workbook.active
                self.assertEqual(sheet.tables["TestResults"].ref, "A1:R3")
                self.assertEqual(sheet.freeze_panes, "A2")
                self.assertEqual(sheet["N3"].value, 4.5)
                self.assertIsNone(sheet["O2"].value)
            finally:
                workbook.close()


if __name__ == "__main__":
    unittest.main()
