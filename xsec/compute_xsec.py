#!/usr/bin/env python3
"""
Cross section of every generated HNL sample with GenXSecAnalyzer (genXsec_cfg.py from cms-sw/xsecdb).

For each (mass, |V|^2) the NanoAOD directory used by the notebooks is turned into the MiniAOD directory
    .../Results/NanoAOD/NLO/<sample>_NanoAOD/   ->   .../Results/MiniAOD/NLO/<sample>_MiniAOD*/
ALL .root files there are given to cmsRun, and "After filter: final cross section = X +- Y pb" is read
from the log. Results go to xsec.csv (mass, v2, xsec_pb, xsec_err_pb, n_files), read by
signal_reweight_validation.ipynb.

Run where cmsRun exists (lxplus, el8, after cmsenv in CMSSW_15_0_x):
    python3 compute_xsec.py                 # all samples in SAMPLES
    python3 compute_xsec.py --mass 2        # only mass 2
    python3 compute_xsec.py --dry-run       # print the MiniAOD directories and commands only
Only the standard library is needed.
"""
import argparse
import csv
import glob
import math
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "genXsec_cfg.py")

SAMPLES = {                    # HNL mass [GeV] -> |V|^2 values (same naming as the notebooks)
    2: [4.74E-04, 1.23E-04, 9.48E-05],
}
NANO_DIR = ("/eos/cms/store/group/phys_exotica/HNL/Run3/Results/NanoAOD/NLO/"
            "M-HeavyNeutrino_lljj_M{m}_V{coupling}_mu_NLO_Run3Summer24-150X_NanoAOD/")
OUT_CSV = os.path.join(HERE, "xsec.csv")
LOG_DIR = os.path.join(HERE, "logs")


def miniaod_dir(m, v2):
    """NanoAOD directory of the sample with NanoAOD -> MiniAOD (the version suffix, e.g. MiniAODv6, is found by glob)."""
    nano = NANO_DIR.format(m=m, coupling=f"{math.sqrt(float(v2)):.6f}").rstrip("/")
    pattern = nano.replace("/NanoAOD/", "/MiniAOD/")
    pattern = pattern[: -len("_NanoAOD")] + "_MiniAOD*"
    found = sorted(d for d in glob.glob(pattern) if os.path.isdir(d))
    return found[0] if found else None, pattern


def parse_xsec(log_text):
    """last 'final cross section = X +- Y pb' in the GenXSecAnalyzer log (the 'After filter' value)"""
    hits = re.findall(r"final cross section = ([0-9.eE+-]+) \+- ([0-9.eE+-]+) pb", log_text)
    if not hits:
        return None
    x, e = hits[-1]
    return float(x), float(e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mass", type=float, default=None, help="only this mass")
    ap.add_argument("--max-events", type=int, default=-1, help="events per sample (-1 = all)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    os.makedirs(LOG_DIR, exist_ok=True)

    # keep results of other samples already in the csv
    rows = {}
    if os.path.isfile(OUT_CSV):
        with open(OUT_CSV) as f:
            for r in csv.DictReader(f):
                rows[(float(r["mass"]), float(r["v2"]))] = r

    for m, v2s in SAMPLES.items():
        if args.mass is not None and m != args.mass:
            continue
        for v2 in v2s:
            d, pattern = miniaod_dir(m, v2)
            if d is None:
                print(f"M={m} V2={v2:.2e}: no MiniAOD directory matches {pattern}")
                continue
            files = sorted(glob.glob(os.path.join(d, "*.root")))
            print(f"M={m} V2={v2:.2e}: {len(files)} files in {d}")
            if not files:
                continue
            tag = f"M{m}_V2_{v2:.2e}"
            file_list = os.path.join(LOG_DIR, f"{tag}_files.txt")
            log_path = os.path.join(LOG_DIR, f"{tag}.log")
            cmd = ["cmsRun", CFG, f"inputFiles_load={file_list}", f"maxEvents={args.max_events}"]
            print("  $", " ".join(cmd), ">", log_path)
            if args.dry_run:
                continue
            with open(file_list, "w") as f:
                f.write("\n".join("file:" + p for p in files) + "\n")
            with open(log_path, "w") as log:
                subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=False)
            res = parse_xsec(open(log_path).read())
            if res is None:
                print(f"  no cross section found, see {log_path}")
                continue
            print(f"  sigma = {res[0]:.6g} +- {res[1]:.3g} pb")
            rows[(float(m), float(v2))] = {"mass": m, "v2": v2, "xsec_pb": res[0],
                                           "xsec_err_pb": res[1], "n_files": len(files)}

    if args.dry_run:
        return
    with open(OUT_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["mass", "v2", "xsec_pb", "xsec_err_pb", "n_files"])
        w.writeheader()
        for key in sorted(rows):
            w.writerow(rows[key])
    print(f"written {OUT_CSV}")


if __name__ == "__main__":
    sys.exit(main())
