# CSIT test results

Summarize FD.io CSIT performance tests as CSV and a sortable, filterable Excel
workbook. The input CSV identifies the runs. Each run uses one Robot Framework
`report.html.gz` to obtain the test status, tags, and measurement message.

## Requirements and usage

Use Python 3.10 or newer, Bash for the launcher, and network access on the first
run. Excel writing uses `openpyxl`. The supplied sample is `data.csv`.

```sh
./run.sh
```

The launcher takes no arguments. It runs from the project directory, creates
or repairs `.venv`, activates it, and installs the dependency if needed.

For other inputs or locations, activate the environment and run the CLI directly.

```sh
source .venv/bin/activate
python test_results.py --input data.csv --output-dir reports
```

| Option | Default | Purpose |
| --- | --- | --- |
| `--input` | `data.csv` | Run CSV to read. |
| `--output-dir` | Current directory | Destination for both generated files. |
| `--cache-dir` | `.cache/test-results` | Directory for downloaded reports. |
| `--refresh-cache` | Off | Fetch fresh reports even if a cached copy exists. |
| `--workers` | `8` | Number of concurrent report workers, from 1 to 32. |
| `-h`, `--help` | | Show CLI usage. |

## Input

The input is a UTF-8 CSV with a header row. The first six fields below are
required. Rows with an empty `Log` are treated as unfinished.

| Field | Use |
| --- | --- |
| `DUT`, `Node`, `Testbed` | Device and topology identifiers copied to the outputs. |
| `Job type` | `iterative` or `coverage`. |
| `Test type` | `mrr`, `ndrpdr`, `gso`, `hoststack`, or `soak`. |
| `Log` | Run directory URL. The CLI requests `<Log>/report.html.gz`. |
| `Run`, `Run URL` | Progress labels. |
| `Total` | Optional check against the number of tests in the report. |
| `Run status`, `Run conclusion`, `Started`, `Updated`, `Duration` | CI run context. |
| `HFR ID`, `HFR status`, `HFR conclusion`, `Pass`, `Fail`, `Failed tests` | Source run context. Individual test status comes from the Robot report. |

The downloaded archives remain compressed in the cache, keyed by their report
URLs. Only the reports are fetched, even for jobs with hundreds of tests. The
CLI prints progress for each run and a final count of reports and tests read.

## Measurement and statistics

Only tests whose Robot status is Pass contribute. The CLI reads each passed
test's Message according to its CSV test family.

| Test family | Value from the report | Unit |
| --- | --- | --- |
| MRR | Mean of maximum receive rate trials in packets or connections per second. | `pps` or `cps` |
| GSO | Mean of the iPerf3 gigabit trials. | `Gbs` |
| NDR/PDR | Separate NDR and PDR packet or connection rates. | `pps` or `cps` |
| Hoststack | The CPS or RPS rate, vperf client `tx bytes`, iPerf `bits_per_second`, or the server's `rx_bits_per_second`. For `tx bytes`, the numeric field is used as specified. | `cps`, `rps`, or `bps` |
| Soak | The PLRsearch lower bound for the reported packet or connection rate. | `pps` or `cps` |

The tool computes the arithmetic mean and population standard deviation of MRR
and GSO trials. Each run contributes one value to an iterative series: the
trial mean or the scalar value. The output standard deviation measures
variation across run values. When an identity and unit occur multiple times
within a single report, those observations are averaged into one run value.
A coverage row represents the value from one coverage run. CPS and pps use
separate rows and statistics, even when their test identities match.

Outliers are run values strictly below Q1 − 1.5 × IQR or above Q3 + 1.5 × IQR.
Quartiles use linear interpolation over the ordered values. Filtered statistics
use the remaining run values, and the run count records the number used before
filtering. A single remaining value has a blank standard deviation.

Definitions: [arithmetic mean](https://mathworld.wolfram.com/ArithmeticMean.html),
[population standard deviation](https://mathworld.wolfram.com/StandardDeviation.html),
and [outlier](https://mathworld.wolfram.com/Outlier.html).

## Output

The CLI writes `test-results.csv` and `test-results.xlsx` with the same columns.
In Excel, the **Test Results** table has sort and filter controls and its header
is frozen.

| Column | Meaning |
| --- | --- |
| `DUT`, `Node`, `Testbed`, `Job type` | Run identifiers from the input CSV. |
| `DUT version` | Explicit version in report metadata, tags, or a labeled message. |
| `NIC`, `Driver` | Tag values after removing `NIC_` and `DRV_`. |
| `Framesize`, `Number of cores` | Frame size and core count tags such as `128KB` and `2c`. |
| `Test area` | Most specific area tag found in the test name. |
| `Test type` | CSV test family, with NDR/PDR split into `ndr` and `pdr`. |
| `Number of runs` | Count of passed runs with a usable measurement in this row. |
| `Unit` | Unit of the measurements in this row. |
| `Value`, `Standard deviation` | Run value or mean, and population deviation when at least two runs contribute. |
| `Value excluding outliers`, `Standard deviation excluding outliers` | Same calculations after outlier removal. |
| `List of outliers` | Excluded values in input order, separated by semicolons. |

The first eleven columns form a test identity. Missing metadata stays blank.
When a passed identity has no usable measurement, the row has zero runs and blank
measurement cells.
Failed and skipped tests do not produce rows.

## Architecture and code

- `test_results.py` reads the CSV, fetches and caches reports, decodes Robot's
  embedded test tree and compressed strings as data, parses measurements,
  summarizes runs, and writes both tables.
- `run.sh` and `requirements.txt` set up and run the CLI.
- `test_test_results.py` exercises report decoding, all measurement formats,
  statistics, failed test handling, HTTP requests, cache reuse, and both outputs.

![Architecture](doc/diagrams/architecture.svg)

![Processing flow](doc/diagrams/processing-flow.svg)

![Code structure](doc/diagrams/code-structure.svg)

## Tests and operational notes

```sh
.venv/bin/python -m unittest -v
```

Unit tests use simulated reports and do not need a network connection. A
missing or unreadable report generates a warning and other runs can still
contribute. If no requested report can be read, the command exits with an
error. For a large run, reuse the default cache to avoid downloading the
reports again. Remove the cache directory to reclaim disk space.
