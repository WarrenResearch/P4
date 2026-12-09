"""GPC shoulder analysis (UV channel) for the P4 platform.

WHAT THIS DOES, IN PLAIN TERMS
==============================
After a reaction, each sample is run through the GPC (a column that sorts polymer chains
by size). The UV detector draws a bump (a "peak") for the polymer. In a clean reaction the
bump is a smooth, slightly lopsided hill. When a side reaction has happened, extra material
shows up as a "shoulder": a lump on the late (right-hand) side of the hill.

This script measures how big that shoulder is, as a percentage of the whole peak, so the
optimiser can treat "how much side-product" as one more number next to Mn, Mw and dispersity.

The steps, for each sample:

  1. LOAD     Read the raw UV signal (signal strength against time since injection).

  2. FIND THE PEAK   Do a rough clean-up of the signal and find the top of the hill (the
              apex). The apex is found from the data each time, so it still works when the
              peak moves earlier or later as conversion changes.

  3. FIND THE PEAK'S EDGES   Walk left and right from the apex until the signal has gone
              flat (stopped rising or falling and is close to zero). Those are where the
              peak starts and ends.

  4. FLATTEN THE BASELINE   The detector's "zero" drifts slowly, so the flat parts of the
              trace are not exactly zero. We take two short stretches of flat signal, one
              just before the peak starts and one just after it ends, draw a straight line
              through them and subtract that line. This makes the empty parts of the
              trace read zero, so what is left is the peak alone.

  5. TOTAL AREA   Add up the area under the cleaned-up peak, from its start to its end,
              after scaling it so the apex height is 1.

  6. FIT A "NORMAL" PEAK   Take only the front of the peak (from its start to just past the
              top, stopping where the signal falls to 65% of the apex height) and fit the
              ideal lopsided hill shape (an exponentially modified Gaussian, "EMG") to it.
              The front of the peak is used because the shoulder sits on the back, so the
              front shows what the peak would have looked like without the side reaction.
              The fitted hill is then extended over the whole peak.

  7. SHOULDER   Area of the real peak minus area of the ideal fitted hill = the extra
              material = the shoulder. Shoulder % = shoulder area / total area x 100.
              (If the fitted hill comes out bigger than the real peak, the fit is tightened
              and repeated a few times; if it still will not fit this is flagged.)

  8. SAVE     Write one row per sample to GPC_shoulder.csv, add a `shoulder_percent`
              column to GPC_summary.csv (which holds Mn, Mw, PD, MP...), and save a
              picture of each fit so a person can check it by eye.

WHEN THE SCRIPT GIVES NO NUMBER (blank / NaN, with the reason in the `note` column)
  - the peak never flattens out before the small molecules appear (very broad peaks);
  - the trace is too short, has no UV channel, or has no clear peak;
  - an injection's slice is too short to contain its peak (e.g. old triple runs with injections
    only ~3 min apart; the current protocol uses 10 min).
A blank means "could not be measured". It does NOT mean "zero shoulder".

Always glance at the fit pictures in shoulder_plots/ the first time you use new
conditions: the number is only as good as the fit.

TECHNICAL NOTES
===============
Reads the raw chromatograms that gpc_results_store.save_result() writes (trace CSV, or the
.pkl result dict for older runs). Ported from
2oa_platform/Deconvolution/Peak_fitting/gpc_shoulder_processing.py, with the interactive
prompt and Excel I/O replaced by importable functions so the result can be added to the
GPC summary that the optimiser reads.

Usage
-----
    python gpc_shoulder.py GPC_results/<run>            # whole run folder
    python gpc_shoulder.py GPC_results/<run>/<trace>.csv

    from gpc_shoulder import process_run_folder, calculate_shoulder
    process_run_folder("GPC_results/2026-12-02_13-57-42")   # adds shoulder_percent to GPC_summary.csv

Outputs (in the run folder)
    GPC_shoulder.csv          one row per trace: shoulder_area, shoulder_percent, fit_ok, ...
    GPC_summary.csv           gains/refreshes a 'shoulder_percent' column (if the file exists)
    shoulder_plots/<name>.png fit check plot (skip with plots=False)

Triple-injection traces (injections 10 min apart, 45 min recording) are analysed as three single
injections (see gpc_triple.py): one run-wide baseline, each injection cut out using its own start
time, then mean / standard deviation reported in shoulder_percent / shoulder_sd.
"""

import glob
import os
import pickle
import sys

import numpy as np
import pandas as pd
from scipy.integrate import simpson          # area under a curve
from scipy.optimize import curve_fit         # fits the EMG shape to the data
from scipy.special import erfcx              # scaled error function (keeps the EMG numerically stable)

# =========================================================================================
# SETTINGS  (times are minutes since injection unless the name ends in _S, which is seconds)
# =========================================================================================

# --- Rough baseline (only used to locate the peak and its edges) ---------------------------
# A straight line through these two peak-free stretches is subtracted from the whole trace.
# These match the baseline the GPC handler uses for RI and UV; keep in step with
# GPC_handler.BASELINE_WINDOWS_S. They are copied (not imported) so this module does not
# need the GUI / hardware libraries that GPC_handler pulls in.
BASELINE_WINDOWS_S = ((60, 300), (1380, 1500))   # (start, end) in seconds

# --- Finding the apex ----------------------------------------------------------------------
APEX_SEARCH_MIN = (10.0, 19.0)  # the polymer apex is looked for only between these times
SMOOTH_S = 10                   # smooth the signal over this many seconds before looking for the apex/edges

# --- Final baseline -------------------------------------------------------------------------
# "edges"  : straight line through one short window just BEFORE the peak starts and one just
#            AFTER it ends (the recommended mode - see EDGE_* below). Area is measured
#            between the two edges.
# "handler": just reuse the rough baseline above, and measure the area from PRE_GAP_MIN
#            before the apex to ANALYSIS_END_MIN. Kept for comparison; noisier.
BASELINE_MODE = "edges"
PRE_GAP_MIN = 2.5        # "handler" mode only: analysis starts this long before the apex
ANALYSIS_END_MIN = 19.0  # "handler" mode only: analysis stops here (before the small molecules)

# --- Finding the peak edges ("edges" mode) --------------------------------------------------
# "slope": an edge is where the signal has gone flat (see EDGE_SLOPE / EDGE_FLAT_S) AND is
#          low (below EDGE_LEVEL_CAP of the apex height - this stops a flat shoulder
#          plateau being mistaken for the end of the peak).
# "level": an edge is simply where the signal falls below EDGE_FRACTION of the apex height.
#          Simpler, but a drifting baseline can fool it.
EDGE_METHOD = "slope"
EDGE_FRACTION = 0.03    # "level" method: edge = signal below this fraction of the apex height
EDGE_LEVEL_CAP = 0.15   # "slope" method: signal must also be below this fraction of the apex height
EDGE_SLOPE = 0.002      # "slope" method: "flat" = changing by less than this fraction of apex height per second
EDGE_FLAT_S = 10        # "slope" method: ... and staying flat for at least this many seconds

# Baseline anchor windows, placed outside the detected edges so they contain no peak.
EDGE_GAP_S = 30         # leave this much clear space between the edge and the anchor window
ANCHOR_WIDTH_S = 30     # each anchor window is this wide (needs a few data points to fit a line)

# --- Fitting the "normal" peak ---------------------------------------------------------------
# Only the front of the peak is shown to the fit: from the peak start up to the first point
# after the apex where the (apex = 1) signal has fallen to this fraction. The shoulder sits
# on the back of the peak, so the front tells us the shape without it.
CUTOFF_FRACTION = 0.65
# Starting guesses for the EMG shape (minutes): sigma = how wide the hill is,
# tau = how long and drawn-out the tail is.
INITIAL_SIGMA, INITIAL_TAU = 0.25, 0.15
MAX_TAU_START, MIN_TAU = 0.5, 0.001  # tau is allowed between these (the upper limit is tightened if needed)
MU_RANGE_MIN = 1.5                   # the EMG centre may sit up to this far either side of the apex
MAX_ITERATIONS = 25                  # how many times to tighten tau and refit before giving up

# --- File names -----------------------------------------------------------------------------
SUMMARY_NAME = "GPC_summary.csv"      # written by gpc_results_store (Mn, Mw, PD, MP, ...)
SHOULDER_NAME = "GPC_shoulder.csv"    # written by this script
# Columns of the per-sample result row.
RESULT_COLUMNS = ["trace_file", "sample_id", "shoulder_area", "shoulder_percent", "shoulder_sd",
                  "shoulder_n", "injection_shoulder_percent", "fit_ok",
                  "emg_mu_min", "emg_sigma_min", "emg_tau_min", "note"]


def emg(x, h, mu, sigma, tau):
    """Exponentially modified Gaussian: a bell curve with a drawn-out tail on the right.

    x: time (min).  h: height scale.  mu: centre of the bell.  sigma: width of the bell.
    tau: length of the tail (bigger = longer tail).

    Same function as the reference script, rewritten with erfcx so it stays finite for
    small tau (exp(a)*erfc(b) == exp(-(x-mu)^2/(2 sigma^2)) * erfcx(b)).
    """
    # Nonsense values: return a huge number so the optimiser steers away from them.
    if tau <= 0 or sigma <= 0:
        return np.full_like(x, 1e10, dtype=float)
    b = sigma / (np.sqrt(2) * tau) - (x - mu) / (np.sqrt(2) * sigma)
    return (h * sigma / tau) * np.sqrt(np.pi / 2) * np.exp(-((x - mu) ** 2) / (2 * sigma ** 2)) * erfcx(b)


def _empty(note):
    """A 'could not measure' result: blank numbers plus the reason."""
    return {"shoulder_area": np.nan, "shoulder_percent": np.nan, "fit_ok": False,
            "emg_mu_min": np.nan, "emg_sigma_min": np.nan, "emg_tau_min": np.nan,
            "note": note, "_plot": None}


def calculate_shoulder(time_s, uv, injection_offset_s=0.0, pre_corrected=False):
    """Shoulder area and percentage for one UV chromatogram.

    time_s: time in seconds since the measurement started.
    uv: raw UV signal at those times.
    injection_offset_s: when the sample was injected (so retention time = time - this).
    pre_corrected: True when `uv` already has the run-wide baseline subtracted (triple
        injections: the baseline is drawn once across the whole 45 min run, and each injection is
        then cut out). The rough baseline of Step 2 is skipped because the slice does not contain
        the 1-5 min / 23-25 min flat windows of its own.
    Returns a dict with the keys in RESULT_COLUMNS (plus '_plot', the data used for the fit picture).
    """
    # ---- Step 1: tidy the input -------------------------------------------------------
    time_s = np.asarray(time_s, dtype=float)
    uv = np.asarray(uv, dtype=float)
    ok = np.isfinite(time_s) & np.isfinite(uv)         # drop any missing / broken readings
    rt = (time_s[ok] - injection_offset_s) / 60.0       # retention time in minutes
    uv = uv[ok]

    # ---- Step 2: rough baseline ---------------------------------------------------------
    # Fit a straight line through the handler's two peak-free stretches and subtract it.
    if pre_corrected:
        uv_corr = uv.copy()                             # baseline already removed for the whole run
    else:
        base = np.zeros(len(rt), dtype=bool)
        for lo, hi in BASELINE_WINDOWS_S:
            base |= (rt * 60 >= lo) & (rt * 60 <= hi)
        if base.sum() < 2:                              # need at least 2 points to draw a line
            return _empty("insufficient baseline points")
        uv_corr = uv - np.polyval(np.polyfit(rt[base], uv[base], 1), rt)

    # ---- Step 3: find the apex ----------------------------------------------------------
    search = (rt >= APEX_SEARCH_MIN[0]) & (rt <= APEX_SEARCH_MIN[1])
    if search.sum() < 10:
        return _empty("trace does not cover apex search window")
    dt_s = np.median(np.diff(rt)) * 60                  # seconds between data points
    # Smooth with a moving average so detector noise does not fool the apex/edge finding.
    n_smooth = max(1, int(round(SMOOTH_S / dt_s)))
    smooth = np.convolve(uv_corr, np.ones(n_smooth) / n_smooth, mode="same")
    apex_idx = np.nonzero(search)[0][np.argmax(smooth[search])]   # highest point in the search range
    apex_rt = rt[apex_idx]
    height = smooth[apex_idx]
    if height <= 0:
        return _empty("no positive UV peak")

    if BASELINE_MODE == "edges":
        # ---- Step 4: find where the peak starts and ends ---------------------------------
        # The end must come before the handler's late baseline window (small molecules and
        # then pure baseline live out there).
        post_limit = BASELINE_WINDOWS_S[-1][0] / 60.0
        if EDGE_METHOD == "level":
            # "Flat" = simply close to zero.
            flat = smooth <= EDGE_FRACTION * height
        else:
            # "Flat" = barely changing AND low. Slope is measured as a fraction of the apex
            # height per second, so it works for tall and short peaks alike.
            slope = np.abs(np.gradient(smooth, dt_s)) / height
            quiet = (slope <= EDGE_SLOPE) & (smooth <= EDGE_LEVEL_CAP * height)
            # Require it to stay quiet for EDGE_FLAT_S seconds, not just one lucky point.
            n_flat = max(1, int(round(EDGE_FLAT_S / dt_s)))
            flat = np.convolve(quiet, np.ones(n_flat), mode="same") >= n_flat
        # Start edge = the last flat point before the apex; end edge = the first flat point after it.
        left = np.nonzero(flat[:apex_idx])[0]
        start_rt = rt[left[-1]] if len(left) else None
        right = np.nonzero(flat[apex_idx:] & (rt[apex_idx:] < post_limit))[0]
        if start_rt is None or not len(right):
            return _empty("peak edge not found (signal does not flatten)")
        end_rt = rt[apex_idx + right[0]]

        # ---- Step 5: final baseline from two anchor windows around the peak ----------------
        gap, width = EDGE_GAP_S / 60.0, ANCHOR_WIDTH_S / 60.0
        pre = (rt >= start_rt - gap - width) & (rt <= start_rt - gap)    # just before the peak
        post = (rt >= end_rt + gap) & (rt <= end_rt + gap + width)       # just after the peak
        if pre.sum() < 2 or post.sum() < 2:
            return _empty("baseline anchors outside trace")
        anchors = pre | post
        # Straight line through both anchor windows, subtracted from the RAW signal.
        uv_corr = uv - np.polyval(np.polyfit(rt[anchors], uv[anchors], 1), rt)
        win = (rt >= start_rt) & (rt <= end_rt)           # analyse only the peak itself
    else:
        # "handler" mode: keep the rough baseline and use a fixed-size analysis window.
        win = (rt >= apex_rt - PRE_GAP_MIN) & (rt <= ANALYSIS_END_MIN)

    if win.sum() < 10:
        return _empty("trace does not cover analysis window")
    rt, uv_corr = rt[win], uv_corr[win]
    apex = int(np.argmax(uv_corr))
    if uv_corr[apex] <= 0:
        return _empty("no positive UV peak")
    y = uv_corr / uv_corr[apex]                           # scale so the apex height = 1

    # ---- Step 6: total area under the real peak -----------------------------------------
    total_area = simpson(y=y, x=rt)
    if total_area <= 0:
        return _empty("non-positive total area")

    # ---- Step 7: choose the front part of the peak to fit -------------------------------
    # From the start of the peak up to the first point past the apex where the signal has
    # dropped to CUTOFF_FRACTION of the apex height.
    below = np.nonzero(y[apex:] <= CUTOFF_FRACTION)[0]
    if len(below) == 0:
        return _empty("signal never falls below cutoff after apex")
    cut = apex + int(below[0])
    x_fit, y_fit = rt[:cut + 1], y[:cut + 1]

    # ---- Step 8: fit the ideal (EMG) peak ----------------------------------------------
    mu0 = float(rt[apex])
    guesses = [1.0, mu0, INITIAL_SIGMA, INITIAL_TAU]      # [height, centre, width, tail length]
    max_tau = MAX_TAU_START
    popt, emg_area, converged = None, np.nan, False
    try:
        for _ in range(MAX_ITERATIONS):
            # Limits on each EMG parameter: [height, centre, width, tail length].
            bounds = ([0, mu0 - MU_RANGE_MIN, 0.001, MIN_TAU], [5.0, mu0 + MU_RANGE_MIN, 2.0, max_tau])
            popt, _ = curve_fit(emg, x_fit, y_fit, p0=np.clip(guesses, *bounds), bounds=bounds, maxfev=20000)
            # Area of the fitted ideal peak, extended over the WHOLE peak (not just the front).
            emg_area = simpson(y=emg(rt, *popt), x=rt)
            if emg_area <= total_area:                    # sensible: ideal peak is no bigger than the real one
                converged = True
                break
            # The fitted tail is too generous (ideal peak bigger than the real one): cap the
            # tail length a bit lower and refit, starting from the last answer.
            max_tau *= 0.85
            if max_tau <= MIN_TAU:
                break
            guesses = list(popt)
    except Exception as error:
        return _empty(f"fit failed: {error}")

    # ---- Step 9: the shoulder is whatever the ideal peak does not account for ------------
    shoulder_area = max(total_area - emg_area, 0.0)       # never negative
    return {
        "shoulder_area": shoulder_area,
        "shoulder_percent": 100.0 * shoulder_area / total_area,
        "fit_ok": converged,
        "emg_mu_min": popt[1], "emg_sigma_min": popt[2], "emg_tau_min": popt[3],
        "note": "" if converged else "EMG area exceeded total area at minimum tau",
        # Data for the check picture: time, real peak, fitted section, ideal peak.
        "_plot": (rt, y, x_fit, y_fit, emg(rt, *popt)),
    }


# =========================================================================================
# LOADING AND SAVING
# =========================================================================================
def _offsets_from_summary(folder, trace_name):
    """Injection offsets (s after the first injection) for a trace CSV, from GPC_summary.csv.

    The summary holds 'injections' and 'injection_start' ("t1; t2; t3") for each trace_file.
    Falls back to a single injection if the summary or the row is missing.
    """
    path = os.path.join(folder, SUMMARY_NAME)
    if not os.path.isfile(path):
        return [0.0]
    summary = pd.read_csv(path)
    if "trace_file" not in summary.columns:
        return [0.0]
    row = summary[summary["trace_file"] == trace_name]
    if row.empty:
        return [0.0]
    row = row.iloc[-1]
    injnum = int(row["injections"]) if pd.notna(row.get("injections")) else 1
    starts = [pd.Timestamp(t) for t in str(row.get("injection_start", "")).split(";") if t.strip()]
    if injnum <= 1 or len(starts) < injnum:
        return [0.0]
    return [float((t - starts[0]).total_seconds()) for t in starts[:injnum]]


def load_trace(path):
    """Read one saved GPC result.

    Accepts the trace CSV from gpc_results_store, or the older .pkl result file.
    Returns (time_s, uv, injection_offsets_s, sample_id). injection_offsets_s lists when each
    injection happened, in seconds after the first (one entry = single injection).
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    if path.lower().endswith(".pkl"):
        # Older runs: the full result dict was pickled (inside a list).
        with open(path, "rb") as handle:
            result = pickle.load(handle)
        result = result[0] if isinstance(result, list) else result
        raw = result["rawchrom"]
        if "UV" not in raw.columns:
            raise ValueError("no UV channel in this result")
        injnum = int(result.get("injnum", 1))
        start = result["StartTime"][:injnum]
        offsets = [float((t - start[0]).total_seconds()) for t in start]
        return (raw["Time"].to_numpy(), raw["UV"].to_numpy(), offsets, result.get("sampleID") or stem)
    # Newer runs: a CSV with Time (s), RI_raw, RI_corrected, UV_raw, UV_corrected.
    trace = pd.read_csv(path)
    uv_col = "UV_raw" if "UV_raw" in trace.columns else "UV" if "UV" in trace.columns else None
    if uv_col is None:
        raise ValueError("no UV channel in this trace")
    # The CSV does not record how many injections it holds: the run's summary does.
    offsets = _offsets_from_summary(os.path.dirname(path), os.path.basename(path))
    return trace["Time"].to_numpy(), trace[uv_col].to_numpy(), offsets, stem


def _plot(plot_data, title, out_png):
    """Save a picture of the fit so it can be checked by eye."""
    import matplotlib
    matplotlib.use("Agg")                  # draw to a file; no window needed
    import matplotlib.pyplot as plt
    rt, y, x_fit, y_fit, y_emg = plot_data
    fig, ax = plt.subplots(figsize=(8, 5))
    ax.plot(rt, y, color="black", alpha=0.3, label="Baseline-corrected UV")      # the real peak
    ax.plot(x_fit, y_fit, "--", color="black", label="Data sent to fit")        # the front part the fit saw
    ax.plot(rt, y_emg, color="#1f77b4", lw=2, alpha=0.7, label="EMG fit")       # the ideal peak
    ax.set_xlabel("Retention time (min)")
    ax.set_ylabel("Normalised UV")
    ax.set_title(title)
    ax.legend(loc="upper right")
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)


def process_trace_file(path, plot_dir=None):
    """Analyse one trace file and return its result row (a dict with the RESULT_COLUMNS).

    A triple-injection trace is analysed as three single injections (see gpc_triple); the row
    then holds the mean shoulder, with the spread in shoulder_sd and the count in shoulder_n.
    The three individual values are written to <trace>_injections.csv beside the plots.
    """
    import gpc_triple
    name = os.path.basename(path)
    try:
        time_s, uv, offsets, sample_id = load_trace(path)
    except Exception as error:
        # An unreadable file gives a blank row with the reason rather than crashing the batch.
        return {"trace_file": name, "sample_id": "", **{k: v for k, v in _empty(f"load failed: {error}").items() if k != "_plot"}}
    results = gpc_triple.shoulder_per_injection(time_s, uv, offsets)
    stem = os.path.splitext(name)[0]
    multi = len(results) > 1
    # Save the check pictures (only when a fit exists).
    if plot_dir:
        for i, res in enumerate(results, start=1):
            if res["_plot"] is None:
                continue
            os.makedirs(plot_dir, exist_ok=True)
            tag = f" injection {i}" if multi else ""
            _plot(res["_plot"], f"{sample_id}{tag}: shoulder {res['shoulder_percent']:.2f}%",
                  os.path.join(plot_dir, stem + (f"_inj{i}" if multi else "") + ".png"))
    if not multi:
        row = {"trace_file": name, "sample_id": sample_id, "shoulder_sd": np.nan, "shoulder_n": int(np.isfinite(results[0]["shoulder_percent"]))}
        row.update({k: results[0][k] for k in RESULT_COLUMNS if k in results[0]})
        return row
    # Triple: mean +/- SD over the injections that could be measured.
    stats = gpc_triple.summarise([r["shoulder_percent"] for r in results])
    notes = [f"inj{i}: {r['note']}" for i, r in enumerate(results, start=1) if r["note"]]
    return {
        "trace_file": name, "sample_id": sample_id,
        "shoulder_area": float(np.nanmean([r["shoulder_area"] for r in results])) if stats["n"] else np.nan,
        "shoulder_percent": stats["mean"], "shoulder_sd": stats["sd"], "shoulder_n": stats["n"],
        "fit_ok": all(r["fit_ok"] for r in results),
        "emg_mu_min": np.nan, "emg_sigma_min": np.nan, "emg_tau_min": np.nan,
        "note": "; ".join(notes),
        "injection_shoulder_percent": "; ".join(f"{r['shoulder_percent']:.3f}" for r in results),
    }


def process_run_folder(folder, plots=True, update_summary=True):
    """Analyse every trace in a GPC_results/<run> folder. Returns the results as a DataFrame.

    Writes GPC_shoulder.csv, optionally the check pictures, and adds/refreshes a
    'shoulder_percent' column in GPC_summary.csv (matched on the trace_file name).
    """
    # Trace CSVs (ignoring the two summary files that live in the same folder)...
    traces = sorted(p for p in glob.glob(os.path.join(folder, "*.csv"))
                    if os.path.basename(p) not in (SUMMARY_NAME, SHOULDER_NAME)
                    and not p.endswith("_injections.csv"))      # per-injection tables, not traces
    have_csv = {os.path.splitext(os.path.basename(p))[0] for p in traces}
    # ...plus older runs that only saved the pkl (used where there is no CSV for that sample).
    traces += sorted(p for p in glob.glob(os.path.join(folder, "*.pkl"))
                     if os.path.splitext(os.path.basename(p))[0] not in have_csv)
    plot_dir = os.path.join(folder, "shoulder_plots") if plots else None
    rows = [process_trace_file(p, plot_dir) for p in traces]
    results = pd.DataFrame(rows, columns=RESULT_COLUMNS)
    results.to_csv(os.path.join(folder, SHOULDER_NAME), index=False)

    # Add the shoulder % to the main GPC summary so the optimiser finds it next to Mn/Mw/PD.
    summary_path = os.path.join(folder, SUMMARY_NAME)
    if update_summary and os.path.isfile(summary_path) and len(results):
        summary = pd.read_csv(summary_path)
        if "trace_file" in summary.columns:
            # Drop any old shoulder column first so re-running just refreshes it.
            cols = ["shoulder_percent", "shoulder_sd", "shoulder_n"]
            summary = summary.drop(columns=cols, errors="ignore")
            summary = summary.merge(results[["trace_file"] + cols], on="trace_file", how="left")
            summary.to_csv(summary_path, index=False)

    # Keep the key output table (written by gpc_results_store) in step too.
    table_path = os.path.join(folder, "GPC_results_table.csv")
    if update_summary and os.path.isfile(table_path) and len(results):
        table = pd.read_csv(table_path)
        if "trace_file" in table.columns:
            new = results.set_index("trace_file")
            for col, src in (("shoulder_area", "shoulder_area"), ("shoulder_percent", "shoulder_percent"),
                             ("shoulder_percent_sd", "shoulder_sd")):
                if col in table.columns:
                    table[col] = table["trace_file"].map(new[src]).where(table["trace_file"].isin(new.index), table[col])
            table.to_csv(table_path, index=False)
    return results


def main(argv):
    """Command line entry point: analyse a run folder or a single trace file."""
    if len(argv) != 2:
        print(__doc__)
        return 1
    target = argv[1].strip('"')          # tolerate drag-and-dropped quoted paths
    if os.path.isdir(target):
        results = process_run_folder(target)
    else:
        results = pd.DataFrame([process_trace_file(target)], columns=RESULT_COLUMNS)
    print(results[["trace_file", "shoulder_percent", "fit_ok", "note"]].to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
