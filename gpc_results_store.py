import os
import pickle
import re
import datetime

import numpy as np
import pandas as pd

# Sits beside Experimental_logs / Sequence_logs (relative to where the app is launched).
RESULTS_ROOT = "GPC_results"

SUMMARY_COLUMNS = [
    "sample_id", "injection_start", "injections", "row", "reactor_volumes",
    "target_temp_C", "residence_time_min", "total_flow_ml_min",
    "Mn", "Mw", "PD", "MP", "shoulder_percent",
    "Mn_sd", "Mw_sd", "PD_sd", "MP_sd", "shoulder_percent_sd", "trace_file",
]

# The one key output table: one row per sample, in this column order. Per-pump flow columns
# (flow_<pump name>_ml_min) are inserted after the conditions; blank cells = not measured / not yet available.
TABLE_NAME = "GPC_results_table.csv"
TABLE_HEAD = ["sample_id", "injection_start", "injections", "row", "temperature_C", "reactor_volumes",
              "residence_time_min", "total_flow_ml_min"]
TABLE_TAIL = ["monomer_conversion_percent",            # left blank until a conversion method is defined
              "dispersity", "dispersity_sd", "Mn", "Mn_sd", "Mw", "Mw_sd",
              "shoulder_area", "shoulder_area_sd", "shoulder_percent", "shoulder_percent_sd",
              "trace_file"]

_session_folder = None


def _safe(name):
    # Make a sample ID safe to use as a file name.
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name)).strip("_") or "sample"


def get_run_folder(run_tag=None):
    # One folder per run: GPC_results/<run start time>. run_tag matches the
    # Experimental_log / Sequence_log start time when available.
    global _session_folder
    if run_tag:
        folder = os.path.join(RESULTS_ROOT, _safe(run_tag))
    else:
        # No run tag (e.g. manual injections): reuse one timestamped folder for the session.
        if _session_folder is None:
            _session_folder = os.path.join(RESULTS_ROOT, datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S"))
        folder = _session_folder
    os.makedirs(folder, exist_ok=True)
    return folder


def update_results_table(folder, results, row, trace_file):
    """Add this sample to the run's key table (GPC_results_table.csv).

    Identifier, conditions (temperature, residence time, each pump's flow rate) and polymer output
    (dispersity, Mn, Mw, shoulder integral area; monomer conversion left blank). For a triple
    injection each value is the mean of the three, with its standard deviation in the *_sd column.
    The table is rebuilt on each save so a new pump name just adds a column.
    """
    conditions = results.get("conditions") or {}
    averages = results.get("Averages")

    def avg(col):
        try:
            value = float(averages[col].values[0])
            return "" if np.isnan(value) else value
        except Exception:
            return ""

    new = {
        "sample_id": row["sample_id"], "injection_start": row["injection_start"],
        "injections": row["injections"], "row": row["row"],
        "temperature_C": row["target_temp_C"], "reactor_volumes": row["reactor_volumes"],
        "residence_time_min": row["residence_time_min"], "total_flow_ml_min": row["total_flow_ml_min"],
        "monomer_conversion_percent": "",
        "dispersity": avg("PD"), "dispersity_sd": avg("PD_sd"),
        "Mn": avg("Mn"), "Mn_sd": avg("Mn_sd"), "Mw": avg("Mw"), "Mw_sd": avg("Mw_sd"),
        "shoulder_area": avg("shoulder_area"), "shoulder_area_sd": avg("shoulder_area_sd"),
        "shoulder_percent": avg("shoulder_percent"), "shoulder_percent_sd": avg("shoulder_percent_sd"),
        "trace_file": trace_file,
    }
    for pump, flow in (conditions.get("pump_flows_ml_min") or {}).items():
        new[f"flow_{pump}_ml_min"] = flow

    path = os.path.join(folder, TABLE_NAME)
    table = pd.read_csv(path) if os.path.isfile(path) else pd.DataFrame()
    table = pd.concat([table, pd.DataFrame([new])], ignore_index=True)
    flow_cols = [c for c in table.columns if c.startswith("flow_")]
    order = TABLE_HEAD + flow_cols + TABLE_TAIL
    table = table.reindex(columns=order + [c for c in table.columns if c not in order])
    table.to_csv(path, index=False)


def save_result(results, run_tag=None):
    """Save one finished GPC result and append it to the run's summary CSV.

    Writes (all in GPC_results/<run>/):
      <sample_id>_<time>.csv  full trace: Time, RI_raw (ch1), RI_corrected (baseline subtracted),
                              UV_raw (ch2), UV_corrected
      <sample_id>_<time>.pkl  full result dict (loadable with "Load GPC data")
      GPC_summary.csv         one row per sample with its conditions
      GPC_results_table.csv   THE key output table: sample, conditions (temperature, residence time,
                              each pump's flow), dispersity, Mn, Mw, shoulder area (conversion blank)
      <sample_id>_<time>_injections.csv  (triple injection only) every injection's own Mn, Mw, PD,
                              MP and shoulder, plus mean / SD / SEM / n for the three.
    For a triple injection the summary row holds the mean of the three, with *_sd beside it.
    Mn/Mw/PD/MP are blank until a calibration curve exists.
    Returns the trace file path.
    """
    folder = get_run_folder(run_tag)
    conditions = results.get("conditions") or {}
    sample_id = results.get("sampleID") or "sample"
    start = results["StartTime"][0]
    stamp = start.strftime("%Y%m%d-%H%M%S")
    base = f"{_safe(sample_id)}_{stamp}"

    # One CSV per sample (a triple injection stays in one file, as the baseline is fitted
    # through the whole trace): Time (s since measurement start), RI_raw (ch1),
    # RI_corrected (baseline subtracted), UV_raw (ch2), UV_corrected.
    trace = results["rawchrom"].copy()
    if "RI_corrected" in results:
        trace.insert(trace.columns.get_loc("RI") + 1 if "RI" in trace.columns else len(trace.columns),
                     "RI_corrected", results["RI_corrected"])
    if "UV_corrected" in results and "UV" in trace.columns:
        trace.insert(trace.columns.get_loc("UV") + 1, "UV_corrected", results["UV_corrected"])
    if "RI" in trace.columns:
        trace = trace.rename(columns={"RI": "RI_raw"})
    if "UV" in trace.columns:
        trace = trace.rename(columns={"UV": "UV_raw"})
    trace_path = os.path.join(folder, base + ".csv")
    trace.to_csv(trace_path, index=False)

    with open(os.path.join(folder, base + ".pkl"), "wb") as handle:
        pickle.dump([results], handle)

    averages = results.get("Averages")
    def _avg(col):
        try:
            value = float(averages[col].values[0])
            return "" if np.isnan(value) else value
        except Exception:
            return ""

    row = {
        "sample_id": sample_id,
        "injection_start": "; ".join(results.get("injection_times") or [start.strftime("%Y-%m-%d %H:%M:%S")]),
        "injections": results.get("injnum", ""),
        "row": conditions.get("row", ""),
        "reactor_volumes": conditions.get("reactor_volumes", ""),
        "target_temp_C": conditions.get("target_temp_C", ""),
        "residence_time_min": conditions.get("residence_time_min", ""),
        "total_flow_ml_min": conditions.get("total_flow_ml_min", ""),
        "Mn": _avg("Mn"), "Mw": _avg("Mw"), "PD": _avg("PD"), "MP": _avg("MP"),
        "shoulder_percent": _avg("shoulder_percent"),
        "Mn_sd": _avg("Mn_sd"), "Mw_sd": _avg("Mw_sd"), "PD_sd": _avg("PD_sd"), "MP_sd": _avg("MP_sd"),
        "shoulder_percent_sd": _avg("shoulder_percent_sd"),
        "trace_file": os.path.basename(trace_path),
    }
    per_injection = results.get("per_injection")
    if per_injection is not None and len(per_injection) > 1:
        # Each injection on its own, then the collection statistics underneath.
        table = per_injection.copy()
        stats = results["Triplicate"]
        for label in ("mean", "sd", "sem", "n"):
            table.loc[len(table)] = {"injection": label, **{m: stats.loc[m, label] for m in stats.index}}
        table.to_csv(os.path.join(folder, base + "_injections.csv"), index=False)

    update_results_table(folder, results, row, os.path.basename(trace_path))

    summary_path = os.path.join(folder, "GPC_summary.csv")
    pd.DataFrame([row], columns=SUMMARY_COLUMNS).to_csv(
        summary_path, mode="a", index=False, header=not os.path.isfile(summary_path)
    )
    print(f"GPC result saved to {trace_path}")
    return trace_path
