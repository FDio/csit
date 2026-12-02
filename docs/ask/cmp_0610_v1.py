# TODO: Separate coveragr or single-run rows to separate files so iterative signal is concentrated.

import itertools
import math
from pathlib import Path
import pandas as pd

KEY_COLS = [
    "Node",
    "Testbed",
    "Job type",
    "NIC",
    "Driver",
    "Framesize",
    "Number of cores",
    "Test area",
    "Test type",
    "Unit",
]

FILES = {
    "06": "2606rls.csv",
    "rc": "2610rc2.csv",
    "10": "2610rls.csv",
}

VARIANTS = {
    "i": ("Value", "Standard deviation"),
    "o": ("Value excluding outliers", "Standard deviation excluding outliers"),
}

# 3 file pairs * 4 outlier-mode pairs = 12 comparison pairs
FILE_PAIRS = [("06", "rc"), ("rc", "10"), ("06", "10")]
MODE_PAIRS = list(itertools.product(["i", "o"], repeat=2))

OUTPUT_DIR = Path("comparison_outputs")


def load_and_prepare(prefix: str, path: str) -> pd.DataFrame:
    df = pd.read_csv(path)

    # Verify composite key uniqueness within each file
    if df.duplicated(subset=KEY_COLS).any():
        dupes = df[df.duplicated(subset=KEY_COLS, keep=False)][KEY_COLS]
        raise ValueError(f"Duplicate composite keys found in {path}:\n{dupes.head(10)}")

    out = df[KEY_COLS].copy()
    n_runs = pd.to_numeric(df["Number of runs"], errors="coerce")

    for mode, (val_col, std_col) in VARIANTS.items():
        val = pd.to_numeric(df[val_col], errors="coerce")
        s_std = pd.to_numeric(df[std_col], errors="coerce")

        # Convert sample std to population std when n_runs > 1:
        # sigma = s * sqrt((n - 1) / n)
        pop_std = pd.Series(float("nan"), index=df.index, dtype="float64")
        multi_run = n_runs > 1
        pop_std.loc[multi_run] = (
            s_std.loc[multi_run]
            * ((n_runs.loc[multi_run] - 1) / n_runs.loc[multi_run]) ** 0.5
        )

        tag = f"{prefix}{mode}"
        out[f"val_{tag}"] = val
        out[f"std_{tag}"] = pop_std

    return out


def compute_pair(v1: pd.Series, s1: pd.Series, v2: pd.Series, s2: pd.Series):
    diffs = []
    stds = []

    for a, sa, b, sb in zip(v1, s1, v2, s2):
        if pd.isna(a) or pd.isna(b):
            diffs.append(float("nan"))
            stds.append(float("nan"))
            continue

        if a >= b:
            larger, s_larger = a, sa
            smaller, s_smaller = b, sb
        else:
            larger, s_larger = b, sb
            smaller, s_smaller = a, sa

        if larger <= 0:
            diffs.append(float("nan"))
            stds.append(float("nan"))
            continue

        q = smaller / larger
        diff_pct = (1.0 - q) * 100.0
        if a > b:
            diff_pct = -diff_pct

        if pd.isna(s_smaller) or pd.isna(s_larger) or smaller <= 0:
            std_pct = float("nan")
        else:
            rel_err_sq = (s_smaller / smaller) ** 2 + (s_larger / larger) ** 2
            std_pct = 100.0 * q * math.sqrt(rel_err_sq)

        diffs.append(diff_pct)
        stds.append(std_pct)

    return pd.Series(diffs, index=v1.index), pd.Series(stds, index=v1.index)


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    merged = None
    for prefix, path in FILES.items():
        part = load_and_prepare(prefix, path)
        if merged is None:
            merged = part
        else:
            merged = pd.merge(merged, part, on=KEY_COLS, how="outer")

    for f1, f2 in FILE_PAIRS:
        for m1, m2 in MODE_PAIRS:
            t1 = f"{f1}{m1}"
            t2 = f"{f2}{m2}"
            pair_name = f"{t1}_{t2}"

            diff_col = f"diff_{pair_name}"
            std_col = f"std_{pair_name}"
            plus_std_col = f"diff_plus_std_{pair_name}"

            diff_s, std_s = compute_pair(
                merged[f"val_{t1}"],
                merged[f"std_{t1}"],
                merged[f"val_{t2}"],
                merged[f"std_{t2}"],
            )

            pair_df = merged[KEY_COLS].copy()
            pair_df[diff_col] = diff_s
            pair_df[std_col] = std_s

            # Keep only rows with a valid diff (skips keys missing in either source or non-positive max)
            pair_df = pair_df[pair_df[diff_col].notna()].copy()

            # Add diff + std (using 0.0 when std is undefined / NaN)
            pair_df[plus_std_col] = pair_df[diff_col] + pair_df[std_col].fillna(0.0)

            # Sort ascending by the new column
            pair_df = pair_df.sort_values(by=plus_std_col, ascending=True, kind="mergesort")

            out_path = OUTPUT_DIR / f"comparison_{pair_name}.csv"
            pair_df.to_csv(out_path, index=False)
            print(f"Wrote {len(pair_df)} rows to {out_path}")


if __name__ == "__main__":
    main()
