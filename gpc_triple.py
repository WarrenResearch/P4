"""Single / triple-injection timing, baseline and triplicate statistics for the GPC.

WHAT THIS DOES, IN PLAIN TERMS
==============================
A GPC sample can be injected once (single) or three times (triple, for a mean and an error).

  Single:  inject once, record for 25 min (1500 s).
  Triple:  inject at 0, 10 and 20 min, record for 45 min in total (2 x 10 + 25 = 2700 s).
           One continuous trace holds all three chromatograms.

The detector "zero" drifts, so a straight baseline is drawn through the two flat (peak-free)
stretches of the trace and subtracted:
  - the first flat stretch: 1-5 min after the first injection (before anything elutes);
  - the last flat stretch:  23-25 min after the LAST injection (everything has eluted).
For a single injection that is the original 1-5 min / 23-25 min baseline. For a triple
injection the second stretch simply moves out to 43-45 min, so one line runs across the whole run.

Because we know when each injection happened, each one is cut out of the corrected trace and
treated exactly as a single injection (Mn, Mw, dispersity, shoulder, ...). The three polymer
peaks therefore line up when overlaid on "time since injection". The three sets of numbers
are then also reported as a collection: mean, standard deviation, standard error and n.

This module has no GUI or hardware imports, so it can be used from the handler, from
gpc_shoulder.py and from the command line / notebooks.
"""

import warnings

import numpy as np
import pandas as pd

# ---- Protocol timing (seconds) ---------------------------------------------------------------
SINGLE_RUN_S = 1500            # one chromatogram: 25 min
TRIPLE_INTERVAL_S = 600        # gap between triple injections: 10 min
MIN_INTERVAL_S = 600           # shorter gaps than this let neighbouring chromatograms overlap

# ---- Baseline windows (seconds after the relevant injection) ---------------------------------
BASELINE_FIRST_S = (60, 300)           # 1-5 min after the FIRST injection
BASELINE_LAST_S = (1380, 1500)         # 23-25 min after the LAST injection

# How far into a chromatogram the next injection's content can reach the analysis. The apex of the
# polymer is searched for from 10 min, so cutting an injection's slice at (interval + 10 min)
# guarantees the next injection's peak never enters the shoulder analysis.
NEXT_INJECTION_GUARD_S = 600

METRICS = ("Mn", "Mw", "PD", "MP", "shoulder_percent", "shoulder_area")


def measurement_time_s(injnum, interval_s=TRIPLE_INTERVAL_S):
    """Total recording time: (injnum - 1) gaps plus one full 25 min chromatogram."""
    return (max(int(injnum), 1) - 1) * interval_s + SINGLE_RUN_S


def injection_offsets_s(start_times):
    """Seconds from the first injection to each injection (first = 0)."""
    first = start_times[0]
    return [float((t - first).total_seconds()) for t in start_times]


def baseline_windows_s(offsets_s):
    """(first flat stretch, last flat stretch) in seconds since the recording started."""
    first, last = offsets_s[0], offsets_s[-1]
    return ((first + BASELINE_FIRST_S[0], first + BASELINE_FIRST_S[1]),
            (last + BASELINE_LAST_S[0], last + BASELINE_LAST_S[1]))


def baseline_correct(time_s, signal, windows):
    """Fit one straight line through the flat windows and subtract it from the whole trace.

    A window with no data is skipped; with fewer than 2 baseline points the signal is returned
    uncorrected (a line cannot be drawn).
    """
    time_s = np.asarray(time_s, dtype=float)
    signal = np.asarray(signal, dtype=float)
    mask = np.zeros(len(time_s), dtype=bool)
    for start_s, end_s in windows:
        mask |= (time_s >= start_s) & (time_s <= end_s)
    mask &= np.isfinite(signal)
    if mask.sum() < 2:
        print("Baseline windows contain no data: signal left uncorrected.")
        return signal.copy()
    return signal - np.polyval(np.polyfit(time_s[mask], signal[mask], 1), time_s)


def injection_window_s(offsets_s, i, interval_s=None):
    """(start, end) in seconds since recording start of the slice that belongs to injection i.

    The last injection gets everything up to its full 25 min. Earlier injections stop short of
    where the next injection's peak would start to appear (see NEXT_INJECTION_GUARD_S).
    """
    start = offsets_s[i]
    if i == len(offsets_s) - 1:
        return start, start + SINGLE_RUN_S
    gap = offsets_s[i + 1] - start
    return start, start + min(SINGLE_RUN_S, gap + NEXT_INJECTION_GUARD_S)


def summarise(values):
    """Mean, sample standard deviation (n-1), standard error and n for one metric.

    NaNs are ignored. With a single value the spread is NaN rather than 0, because one
    measurement says nothing about the error.
    """
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    n = len(values)
    if n == 0:
        return {"mean": np.nan, "sd": np.nan, "sem": np.nan, "n": 0}
    sd = float(np.std(values, ddof=1)) if n > 1 else np.nan
    return {"mean": float(np.mean(values)), "sd": sd,
            "sem": sd / np.sqrt(n) if n > 1 else np.nan, "n": n}


def shoulder_per_injection(time_s, uv_raw, offsets_s):
    """Shoulder result (see gpc_shoulder.calculate_shoulder) for each injection of one sample.

    Single injection: exactly the original single-injection analysis.
    Triple: the whole trace gets the run-wide baseline, then each injection is cut out and analysed
    on its own, with time measured from its own injection.
    """
    import gpc_shoulder  # imported here so gpc_shoulder can import this module without a cycle

    if len(offsets_s) == 1:
        return [gpc_shoulder.calculate_shoulder(time_s, uv_raw, offsets_s[0])]

    time_s = np.asarray(time_s, dtype=float)
    uv_corr = baseline_correct(time_s, uv_raw, baseline_windows_s(offsets_s))
    results = []
    for i in range(len(offsets_s)):
        start, end = injection_window_s(offsets_s, i)
        keep = (time_s >= start) & (time_s < end)
        results.append(gpc_shoulder.calculate_shoulder(
            time_s[keep], uv_corr[keep], injection_offset_s=start, pre_corrected=True))
    return results


def collection_table(per_injection):
    """Per-injection table (DataFrame, one row per injection) -> the collection statistics.

    Returns a DataFrame indexed by metric with columns mean, sd, sem, n. Only metrics present in
    the table are included.
    """
    rows = {m: summarise(per_injection[m]) for m in METRICS if m in per_injection.columns}
    return pd.DataFrame(rows).T[["mean", "sd", "sem", "n"]]


def analyse_collection(time_s, uv_raw, offsets_s, mw_metrics=None):
    """Convenience wrapper for offline use: shoulder for every injection plus the statistics.

    mw_metrics: optional dict with arrays "Mn", "Mw", "PD", "MP" (one value per injection)
    computed elsewhere (the handler does this from the calibration). Returns
    (per_injection DataFrame, collection DataFrame).
    """
    shoulders = shoulder_per_injection(time_s, uv_raw, offsets_s)
    table = pd.DataFrame({
        "injection": np.arange(1, len(offsets_s) + 1),
        "offset_s": offsets_s,
        "shoulder_percent": [s["shoulder_percent"] for s in shoulders],
        "shoulder_area": [s["shoulder_area"] for s in shoulders],
        "fit_ok": [s["fit_ok"] for s in shoulders],
        "note": [s["note"] for s in shoulders],
    })
    for name, values in (mw_metrics or {}).items():
        table[name] = np.asarray(values, dtype=float)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        stats = collection_table(table)
    return table, stats
