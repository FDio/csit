#!/usr/bin/env python3
"""Summarize CSIT performance tests from the Robot reports listed in a CSV."""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import html
import json
import math
import re
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from ast import literal_eval
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path


IDENTITY_COLUMNS = (
    "DUT", "DUT version", "Node", "Testbed", "Job type", "NIC", "Driver",
    "Framesize", "Number of cores", "Test area", "Test type",
)
OUTPUT_COLUMNS = IDENTITY_COLUMNS + (
    "Number of runs", "Unit", "Value", "Standard deviation",
    "Value excluding outliers", "Standard deviation excluding outliers", "List of outliers",
)
REQUIRED_COLUMNS = {"DUT", "Node", "Testbed", "Job type", "Test type", "Log"}
TEST_TYPES = {"mrr", "ndrpdr", "gso", "hoststack", "soak"}
DEFAULT_CACHE = Path(".cache/test-results")
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?"
REPORT_DATA = re.compile(r'^\s*window\.output\["suite"\]\s*=\s*(.+);\s*$', re.M)
STRING_DATA = re.compile(
    r'^\s*window\.output\["strings"\]\s*=\s*window\.output\["strings"\]\.concat\((.+)\);\s*$',
    re.M,
)
PART_DATA = re.compile(r"^\s*window\.(sPart\d+)\s*=\s*(.+);\s*$", re.M)
PART_REFERENCE = re.compile(r"\bwindow\.(sPart\d+)\b")
VERSION_TAG = re.compile(r"^(?:DUT|VPP)[_ -]VERSION[_ :=-]+(.+)$", re.I)
VERSION_LABEL = re.compile(
    r"^\s*(?:DUT|VPP)[_ ]+version\s*[:=]\s*(\S[^\r\n]*)", re.I | re.M
)


class ReportError(ValueError):
    """A report payload cannot be interpreted as a Robot report."""


@dataclass(frozen=True)
class RobotTest:
    name: str
    tags: tuple[str, ...]
    passed: bool
    message: str
    version: str | None = None


@dataclass(frozen=True)
class Measurement:
    unit: str
    value: float
    trial_stdev: float | None = None


def _robot_tree(text: str) -> list:
    # Tree values are arrays of string IDs and numeric status data. Large reports
    # also refer to named arrays. Substitute reference names before decoding.
    return json.loads(PART_REFERENCE.sub(r'"\1"', text))


def _plain(text: str) -> str:
    text = re.sub(r"</?(?:p|div)\b[^>]*>|<br\s*/?>", "\n", text, flags=re.I)
    return html.unescape(text)


def parse_report(report: str) -> list[RobotTest]:
    """Read the embedded Robot suite tree and its string table as data."""
    root = REPORT_DATA.search(report)
    if not root:
        raise ReportError("Robot suite data not found")
    try:
        parts = {key: _robot_tree(value) for key, value in PART_DATA.findall(report)}
        strings = [entry for chunk in STRING_DATA.findall(report) for entry in json.loads(chunk)]
        decoded: dict[int, str] = {}

        def read_string(index: int | None) -> str:
            if index is None or index == 0:
                return ""
            if index not in decoded:
                value = strings[index]
                if value.startswith("*"):
                    decoded[index] = value[1:]
                else:
                    decoded[index] = zlib.decompress(base64.b64decode(value), 47).decode("utf-8")
            return decoded[index]

        def resolve(value: list | str) -> list:
            return parts[value] if isinstance(value, str) else value

        version_match = VERSION_LABEL.search(_plain(report)) if "version" in report.lower() else None
        fallback_version = version_match[1].strip() if version_match else None
        pending = [(_robot_tree(root[1]), fallback_version)]
        visited: set[int] = set()
        results = []
        while pending:
            suite, inherited_version = pending.pop()
            if id(suite) in visited:
                continue
            visited.add(id(suite))
            version = inherited_version
            metadata = suite[4]
            for key_id, value_id in zip(metadata[::2], metadata[1::2]):
                key = re.sub(r"[_ -]+", " ", read_string(key_id).lower())
                if key in {"dut version", "vpp version"}:
                    version = _plain(read_string(value_id)).strip() or version
            pending.extend((child, version) for child in reversed(resolve(suite[6])))
            for record in resolve(suite[7]):
                status = record[4]
                passed = status[0] == 1
                tags = tuple(read_string(index) for index in record[3])
                message = _plain(read_string(status[3])) if passed and len(status) > 3 else ""
                tagged_version = next((match[1] for tag in tags if (match := VERSION_TAG.fullmatch(tag))), None)
                message_version = VERSION_LABEL.search(message)
                test_version = tagged_version or (message_version[1].strip() if message_version else version)
                results.append(RobotTest(read_string(record[0]), tags, passed, message, test_version))
        return results
    except (IndexError, KeyError, TypeError, AttributeError, ValueError, zlib.error) as exc:
        raise ReportError(f"invalid Robot report data: {exc}") from exc


def _finite(value: object) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _trial_measurement(message: str, label: str, unit: str) -> Measurement | None:
    match = re.search(label + r"\s*:\s*(\[[^\]]*\])", message, re.I)
    if not match:
        return None
    try:
        trials = [_finite(value) for value in literal_eval(match[1])]
    except (SyntaxError, ValueError, TypeError):
        return None
    if not trials or None in trials:
        return None
    return Measurement(unit, statistics.fmean(trials), statistics.pstdev(trials))


def _json_number(text: str, key: str) -> float | None:
    match = re.search(r'"' + re.escape(key) + r'"\s*:\s*"?(' + NUMBER + ")", text)
    return _finite(match[1]) if match else None


def _hoststack_measurement(message: str) -> Measurement | None:
    rate = re.search(r"Connection\s+(cps|rps)\s+rate\s*:\s*(" + NUMBER + r")\s+per sec",
                     message, re.I)
    if rate and (value := _finite(rate[2])) is not None:
        return Measurement(rate[1].lower(), value)

    # These messages can contain consecutive objects and partially formatted
    # vperf output. Read the exact metric keys within each flat object.
    objects = re.findall(r"\{[^{}]*\}", message)
    for obj in objects:
        if re.search(r'"role"\s*:\s*"server"', obj, re.I):
            if (value := _json_number(obj, "rx_bits_per_second")) is not None:
                return Measurement("bps", value)
    for obj in objects:
        if "CLIENT RESULTS" in obj and (value := _json_number(obj, "tx bytes")) is not None:
            return Measurement("bps", value)
    for obj in objects:
        if (value := _json_number(obj, "bits_per_second")) is not None:
            return Measurement("bps", value)
    for obj in objects:
        if (value := _json_number(obj, "tx bytes")) is not None:
            return Measurement("bps", value)
    return None


def parse_measurements(test_type: str, message: str) -> list[tuple[str, Measurement]]:
    """Extract the metrics defined for the CSV row's test family."""
    if test_type == "ndrpdr":
        rates = {}
        pattern = r"^\s*(NDR|PDR):\s*(" + NUMBER + r")\s+(pps|cps)\b"
        for match in re.finditer(pattern, message, re.I | re.M):
            if (value := _finite(match[2])) is not None:
                rates[match[1].lower(), match[3].lower()] = value
        return [(subtype, Measurement(unit, value)) for (subtype, unit), value in rates.items()]
    if test_type == "soak":
        lower = re.search(r"^\s*PLRsearch lower bound:\s*([^\n]+)", message, re.I | re.M)
        if not lower:
            return []
        return [
            (test_type, Measurement(match[2].lower(), value))
            for match in re.finditer("(" + NUMBER + r")\s+(pps|cps)\b", lower[1], re.I)
            if (value := _finite(match[1])) is not None
        ]
    if test_type == "mrr":
        labels = (
            ("packets per second", "pps"),
            (r"(?:estimated )?connections per second", "cps"),
        )
        return [
            (test_type, measurement) for label, unit in labels
            if (measurement := _trial_measurement(
                message, "Maximum Receive Rate trial results in " + label, unit
            )) is not None
        ]
    if test_type == "gso":
        measurement = _trial_measurement(message, r"iPerf3 trial results in Gbits per second", "Gbs")
    elif test_type == "hoststack":
        measurement = _hoststack_measurement(message)
    else:
        measurement = None
    return [(test_type, measurement)] if measurement else []


def _tag_value(tags: tuple[str, ...], prefix: str) -> str | None:
    return next((tag[len(prefix):] for tag in tags if tag.upper().startswith(prefix) and tag[len(prefix):]), None)


def test_identity(run: dict[str, str], test: RobotTest, test_type: str) -> tuple:
    tags = test.tags
    framesize = next((tag.upper() for tag in tags if re.fullmatch(r"\d+(?:[KMG]?B)|IMIX(?:[_-]\w+)?", tag, re.I)), None)
    cores = next((tag.lower() for tag in tags if re.fullmatch(r"\d+C", tag, re.I)), None)
    name = f"-{test.name.casefold()}-"
    excluded = {item.casefold() for item in (framesize, cores, *TEST_TYPES, "ndr", "pdr", "bps", "rps", "cps") if item}
    candidates = [
        tag for tag in tags
        if tag.casefold() not in excluded and not tag.upper().startswith(("NIC_", "DRV_"))
        and f"-{tag.casefold()}-" in name
    ]
    area = max(candidates, key=lambda tag: (len(tag), f"-{tag}-" in f"-{test.name}-"), default=None)
    return (
        run["DUT"], test.version, run["Node"], run["Testbed"], run["Job type"],
        _tag_value(tags, "NIC_"), _tag_value(tags, "DRV_"), framesize, cores, area, test_type,
    )


def _stats(values: list[float]) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    if len(values) == 1:
        return values[0], None
    return statistics.fmean(values), statistics.pstdev(values)


def summarize(identity: tuple, unit: str | None, values: list[float]) -> tuple:
    keep, outliers = values, []
    if len(values) > 1:
        q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
        spread = 1.5 * (q3 - q1)
        keep = [value for value in values if q1 - spread <= value <= q3 + spread]
        outliers = [value for value in values if value < q1 - spread or value > q3 + spread]
    return identity + (
        len(values), unit, *_stats(values), *_stats(keep),
        "; ".join(repr(value) for value in outliers) or None,
    )


def _report_url(log: str) -> str:
    url = urllib.parse.urlsplit(log)
    if url.scheme not in {"http", "https"} or not url.netloc:
        raise ValueError("Log is not an HTTP or HTTPS URL")
    return urllib.parse.urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") + "/report.html.gz", url.query, ""))


def fetch_report(log: str, cache_dir: Path, refresh: bool) -> tuple[str, str]:
    url = _report_url(log)
    path = cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".report.html.gz")
    if not refresh:
        try:
            return gzip.decompress(path.read_bytes()).decode("utf-8"), "cache"
        except (OSError, EOFError, ValueError, zlib.error):
            pass

    request = urllib.request.Request(url, headers={"User-Agent": "csit-test-results/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = response.read()
            report = gzip.decompress(data).decode("utf-8")
            break
        except (OSError, EOFError, ValueError, zlib.error) as exc:
            if attempt == 2 or (isinstance(exc, urllib.error.HTTPError)
                                and exc.code < 500 and exc.code not in {408, 429}):
                raise
            time.sleep(0.4 * (attempt + 1))

    with tempfile.NamedTemporaryFile(dir=cache_dir, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return report, "download"


def read_runs(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        missing = REQUIRED_COLUMNS - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"Missing required CSV columns: {', '.join(sorted(missing))}")
        return [{key: (value or "").strip() for key, value in row.items() if key is not None} for row in reader]


def _read_one(run: dict[str, str], cache_dir: Path, refresh: bool) -> tuple[list[RobotTest], str]:
    report, source = fetch_report(run["Log"], cache_dir, refresh)
    return parse_report(report), source


def process_runs(runs: list[dict[str, str]], cache_dir: Path, refresh: bool, workers: int) -> list[tuple]:
    usable = [run for run in runs if run["Log"]]
    print(f"Processing {len(usable)} reports ({len(runs) - len(usable)} rows with empty Log skipped).", flush=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    groups: dict[tuple, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    coverage = []
    passed = failed = incomplete = reports = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(_read_one, run, cache_dir, refresh) for run in usable]
        for index, (run, job) in enumerate(zip(usable, jobs), 1):
            label = run.get("Run URL") or run.get("Run") or run["Log"]
            try:
                tests, source = job.result()
            except (OSError, EOFError, ValueError, zlib.error) as exc:
                print(f"Warning [{index}/{len(usable)}] {label}: {exc}", file=sys.stderr)
                continue
            reports += 1
            if (run.get("Total", "").isdigit() and int(run["Total"]) != len(tests)):
                print(f"Warning [{index}/{len(usable)}] {label}: {len(tests)} report tests, "
                      f"{run['Total']} in CSV.", file=sys.stderr)
            kind = run["Test type"].lower()
            job_type = run["Job type"].lower()
            run = {**run, "Job type": job_type}
            if kind not in TEST_TYPES or job_type not in {"iterative", "coverage"}:
                print(f"Warning [{index}/{len(usable)}] {label}: unknown job or test type.", file=sys.stderr)
                continue
            no_measurement = 0
            run_groups: dict[tuple, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
            for test in tests:
                if not test.passed:
                    failed += 1
                    continue
                passed += 1
                measurements = parse_measurements(kind, test.message)
                expected = ("ndr", "pdr") if kind == "ndrpdr" else (kind,)
                if set(expected) - {subtype for subtype, _ in measurements}:
                    no_measurement += 1
                for subtype in expected:
                    group = run_groups[test_identity(run, test, subtype)]
                    for metric_type, measurement in measurements:
                        if metric_type == subtype:
                            group[measurement.unit].append(measurement.value)
            for identity, by_unit in run_groups.items():
                if job_type == "coverage":
                    if not by_unit:
                        coverage.append(summarize(identity, None, []))
                    for unit, values in by_unit.items():
                        coverage.append(summarize(identity, unit, [statistics.fmean(values)]))
                else:
                    group = groups[identity]
                    for unit, values in by_unit.items():
                        group[unit].append(statistics.fmean(values))
            incomplete += no_measurement
            print(f"[{index}/{len(usable)}] {source}: {label} ({len(tests)} tests"
                  + (f", {no_measurement} passed tests with incomplete metrics" if no_measurement else "")
                  + ")", flush=True)

    print(f"Read {reports}/{len(usable)} reports. Passed tests: {passed}; "
          f"failed or skipped: {failed}; passed tests with incomplete metrics: {incomplete}.")
    if usable and not reports:
        raise ValueError("No reports could be read")
    rows = coverage
    for identity, by_unit in groups.items():
        rows.extend(summarize(identity, unit, values) for unit, values in by_unit.items())
        if not by_unit:
            rows.append(summarize(identity, None, []))
    return sorted(rows, key=lambda row: tuple(str(value or "") for value in (*row[:len(IDENTITY_COLUMNS)], row[12])))


def write_reports(output_dir: Path, rows: list[tuple]) -> None:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as directory:
        csv_path = Path(directory) / "test-results.csv"
        xlsx_path = Path(directory) / "test-results.xlsx"
        with csv_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(OUTPUT_COLUMNS)
            writer.writerows(rows)

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Test Results"
        sheet.append(OUTPUT_COLUMNS)
        for row_number, row in enumerate(rows, 2):
            sheet.append(row)
            for column, value in enumerate(row, 1):
                if isinstance(value, str) and value.startswith("="):
                    sheet.cell(row=row_number, column=column).data_type = "s"
        sheet.freeze_panes = "A2"
        if rows:
            table = Table(displayName="TestResults", ref=sheet.dimensions)
            table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            sheet.add_table(table)
        else:
            sheet.auto_filter.ref = sheet.dimensions
        for index, name in enumerate(OUTPUT_COLUMNS, 1):
            sheet.column_dimensions[get_column_letter(index)].width = max(len(name) + 2, 16)
        sheet.column_dimensions["J"].width = 45
        workbook.save(xlsx_path)

        for file in (csv_path, xlsx_path):
            file.replace(output_dir / file.name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("data.csv"), help="run CSV (default: data.csv)")
    parser.add_argument("--output-dir", type=Path, default=Path("."), help="output directory (default: current directory)")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE, help="report cache (default: .cache/test-results)")
    parser.add_argument("--refresh-cache", action="store_true", help="download fresh reports")
    parser.add_argument("--workers", type=int, default=8, help="concurrent report workers, 1–32 (default: 8)")
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    if any((args.output_dir / name).resolve() == args.input.resolve()
           for name in ("test-results.csv", "test-results.xlsx")):
        parser.error("the input path must differ from the output paths")
    try:
        import openpyxl  # Check dependency before downloading reports.
        rows = process_runs(read_runs(args.input), args.cache_dir, args.refresh_cache, args.workers)
        write_reports(args.output_dir, rows)
    except ImportError as exc:
        print(f"Error: {exc}. Install requirements.txt or use ./run.sh.", file=sys.stderr)
        return 2
    except (OSError, ValueError, csv.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {len(rows)} rows to {args.output_dir / 'test-results.csv'} and "
          f"{args.output_dir / 'test-results.xlsx'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
