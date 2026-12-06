#!/usr/bin/env python3
"""
lxplus version of create_metadata.ipynb.

For every HNL MiniAOD sample folder in BASE_DIR:
  - count the events in its files (uproot),
  - compute |V|^2, tau and ctau from the formula
        tau = 4.49e-12 s * (M / 1 GeV)^-5.19 / |V|^2     (times 0.5 for Majorana),
  - compute the cross section with GenXSecAnalyzer: cmsRun xsec/genXsec_cfg.py on all readable files,
and write the table to hnl_samples.csv. The cross sections are also saved in xsec/xsec.csv
(read by signal_reweight_validation.ipynb), after every sample.

Run on lxplus from the repository folder, after cmsenv in a CMSSW_15_0_x area
(cmsenv gives cmsRun, and python3 with uproot and pandas):
    cd <your CMSSW_15_0_x>/src && cmsenv && cd -
    python3 create_metadata.py --first 1          # test on the first sample
    python3 create_metadata.py                    # all samples
    python3 create_metadata.py --mass 2           # only mass 2
    python3 create_metadata.py --no-xsec          # no cmsRun: read the cross sections already in xsec/xsec.csv
    python3 create_metadata.py --xsec-files -1 --xsec-max-events -1 --jobs 8   # ALL files and events, 8 samples at a time
Speed: the cross section is taken from at most --xsec-max-events events (default 20000, statistical error
~0.2%) of the first --xsec-files files of each sample (default 20), cmsRun reads them through xrootd, and
--jobs samples run cmsRun at the same time (default 10).
Logs of cmsRun: xsec/logs/<sample>.log
"""
import argparse
import glob
import json
import math
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

import pandas as pd
import uproot

HERE = os.path.dirname(os.path.abspath(__file__))

BASE_DIR = "/eos/cms/store/group/phys_exotica/HNL/Run3/Results/MiniAOD/NLO"   # folder with the sample folders
SAMPLE_GLOB = "M-HeavyNeutrino_lljj_M*_V*_mu_NLO_Run3Summer24-150X_MiniAODv6"
TREE = "Events"
V_IS_V2 = False      # False: the number after "_V" in the folder name is |V|, True: it is already |V|^2
MAJORANA = True      # True: multiply the Dirac lifetime by 0.5 (check the convention of your model)
MASS_ACROSS = False  # True: masses along the top row, quantities down the first column; False: one row per sample
OUT_CSV = os.path.join(HERE, "hnl_samples.csv")
COUPLING_CSV = os.path.join(HERE, "coupling_table.csv")   # same layout as the coupling table in Google Sheets
XSEC_CSV = os.path.join(HERE, "xsec", "xsec.csv")      # cross sections (also read by signal_reweight_validation)
XSEC_CFG = os.path.join(HERE, "xsec", "genXsec_cfg.py")
XSEC_LOG_DIR = os.path.join(HERE, "xsec", "logs")      # cmsRun logs and file lists
XROOTD = "root://eoscms.cern.ch/"   # cmsRun reads /eos/cms files through xrootd (much faster than the /eos mount)
COUNT_CACHE = os.path.join(HERE, "xsec", "event_counts.json")   # events per file, so files are counted only once
UPLOAD = False       # True: also write the table into a Google Sheet (see the block at the end)

C_CM_PER_S = 2.99792458e10
M_W = 80.385                                  # GeV
NAME_PATTERN = re.compile(r"_M(?P<m>[0-9.]+)_V(?P<v>[0-9.eE+-]+?)_mu_")


def hnl_tau_s(mass, v2, majorana=True):
    tau = 4.49e-12 * mass ** -5.19 / v2          # seconds, Dirac
    return 0.5 * tau if majorana else tau


def count_events(path):
    """number of events in one file. ROOT (C++, comes with cmsenv) is much faster than uproot for MiniAOD,
    whose Events tree has thousands of branches; /eos/cms files are read through xrootd."""
    url = XROOTD + path if path.startswith("/eos/cms/") else path
    try:
        import ROOT
        f = ROOT.TFile.Open(url)
        if not f or f.IsZombie():
            f = ROOT.TFile.Open(path)           # xrootd failed: use the /eos mount
        if not f or f.IsZombie():
            raise OSError(f"cannot open {path}")
        n = int(f.Get(TREE).GetEntries())
        f.Close()
        return n
    except ImportError:                          # no ROOT in this python: uproot
        with uproot.open(path) as f:
            return f[TREE].num_entries


def load_counts(path=COUNT_CACHE):
    """{file: [size, n_events]} counted in earlier runs"""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_counts(counts, path=COUNT_CACHE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(counts, f)


def safe_count(f):
    try:
        return f, count_events(f), None
    except Exception as e:                       # unreadable or corrupted file
        return f, 0, str(e)


# ---------------- cross sections ----------------
def load_xsec(path=XSEC_CSV):
    """[(mass, v2, xsec_pb, err_pb, n_files)] already in XSEC_CSV, empty list if the file does not exist yet"""
    if not os.path.isfile(path):
        return []
    x = pd.read_csv(path)
    return [tuple(r) for r in x[["mass", "v2", "xsec_pb", "xsec_err_pb", "n_files"]].itertuples(index=False)]


def find_xsec(xsec_list, mass, v2):
    """cross section of the sample with this mass and |V|^2 (2% tolerance: |V| in folder names is rounded)"""
    for m, v, x, *_ in xsec_list:
        if m == mass and abs(v - v2) <= 0.02 * v2:
            return x
    return float("nan")


def save_xsec(xsec_list, path=XSEC_CSV):
    """write all known cross sections (one row per sample) to XSEC_CSV"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pd.DataFrame(sorted(xsec_list), columns=["mass", "v2", "xsec_pb", "xsec_err_pb", "n_files"]).to_csv(path, index=False)


def run_genxsec(files, tag, max_events=-1, cmssw_dir=""):
    """cmsRun genXsec_cfg.py on these files; returns (xsec_pb, err_pb) or (nan, nan)"""
    os.makedirs(XSEC_LOG_DIR, exist_ok=True)
    file_list = os.path.join(XSEC_LOG_DIR, f"{tag}_files.txt")
    log_path = os.path.join(XSEC_LOG_DIR, f"{tag}.log")
    with open(file_list, "w") as f:
        f.write("\n".join(XROOTD + p if p.startswith("/eos/cms/") else "file:" + p for p in files) + "\n")
    cmd = f"cmsRun {XSEC_CFG} inputFiles_load={file_list} maxEvents={max_events}"
    if cmssw_dir:                                 # set up CMSSW first
        cmd = (f"source /cvmfs/cms.cern.ch/cmsset_default.sh && cd {cmssw_dir} && "
               f"eval $(scramv1 runtime -sh) && cd {os.getcwd()} && {cmd}")
    elif shutil.which("cmsRun") is None:
        print("  cmsRun not found: do cmsenv first (or give --cmssw-dir); xsec left empty")
        return float("nan"), float("nan")
    print(f"  cross section: {cmd}\n  log: {log_path}")
    start = time.time()
    with open(log_path, "w") as log:
        subprocess.run(["bash", "-c", cmd], stdout=log, stderr=subprocess.STDOUT)
    print(f"  {tag}: cmsRun took {time.time() - start:.0f} s")
    hits = re.findall(r"final cross section = ([0-9.eE+-]+) \+- ([0-9.eE+-]+) pb", open(log_path).read())
    if not hits:
        print(f"  no cross section in {log_path}")
        return float("nan"), float("nan")
    return float(hits[-1][0]), float(hits[-1][1])


# ---------------- table ----------------
def coupling_table(df):
    """Rows as in the Google Sheet coupling table: mass (once per mass), mean displacement <d> = betagamma * ctau
    with betagamma = (m_W^2 - m^2) / (2 m m_W), ctau, Majorana |V|^2, Dirac |V|^2 (= 2 x Majorana for the same
    ctau), V_mu, number of events, cross section. Two header lines like the sheet."""
    header = [["Mass [GeV]", "<d> = βγcτ [cm]", "cτ [cm]", "Majorana", "", "Dirac", "", "", "# of events", "xsection [pb]"],
              ["", "", "", "", "|V|^2", "", "|V|^2", "V_mu", "", ""]]
    rows = []
    for mass, g in df.groupby("mass_GeV"):
        betagamma = (M_W ** 2 - mass ** 2) / (2 * mass * M_W)
        for k, r in enumerate(g.sort_values("V2", ascending=False).itertuples()):   # short to long lifetime
            v2_majorana = r.V2 if MAJORANA else 0.5 * r.V2
            rows.append([f"{mass:g}" if k == 0 else "", f"{betagamma * r.ctau_cm:.2f}", f"{r.ctau_cm:.2f}",
                         "✅", f"{v2_majorana:.2E}", "❌", f"{2 * v2_majorana:.2E}", "TRUE", r.n_events,
                         "" if pd.isna(r.xsec_pb) else f"{r.xsec_pb:.4g}"])
    return pd.DataFrame(header + rows)


def make_table(df):
    if MASS_ACROSS:
        dup = df["mass_GeV"].duplicated(keep=False).any()       # several V2 for the same mass?
        labels = [f"M={r.mass_GeV:g}, V2={r.V2:.3g}" if dup else f"M={r.mass_GeV:g}" for r in df.itertuples()]
        quantities = ["ctau_cm", "V2", "tau_s", "n_events", "xsec_pb"]
        table = {"quantity": quantities}
        for lab, r in zip(labels, df.itertuples()):
            table[lab] = [getattr(r, q) for q in quantities]
        return pd.DataFrame(table, dtype=object)                 # object keeps the event counts as integers
    rows_out = []
    for mass, g in df.groupby("mass_GeV"):
        rows_out.append({"mass_GeV": f"{mass:g}", "V2": "", "ctau_cm": "", "tau_s": "",
                         "n_events": int(g["n_events"].sum()), "xsec_pb": ""})
        for r in g.itertuples():
            rows_out.append({"mass_GeV": "", "V2": f"{r.V2:.3e}", "ctau_cm": f"{r.ctau_cm:.4g}",
                             "tau_s": f"{r.tau_s:.3e}", "n_events": r.n_events,
                             "xsec_pb": "" if pd.isna(r.xsec_pb) else f"{r.xsec_pb:.4g}"})
    return pd.DataFrame(rows_out, dtype=object)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-dir", default=BASE_DIR)
    ap.add_argument("--first", type=int, default=None, help="only the first N samples (for a test)")
    ap.add_argument("--mass", type=float, default=None, help="only this mass")
    ap.add_argument("--no-xsec", action="store_true", help="no cmsRun: read the cross sections from xsec/xsec.csv")
    ap.add_argument("--xsec-max-events", type=int, default=20000,
                    help="events per sample for the cross section (-1: all events of the --xsec-files files)")
    ap.add_argument("--xsec-files", type=int, default=20,
                    help="files per sample for the cross section (-1: all files)")
    ap.add_argument("--jobs", type=int, default=10, help="samples running cmsRun at the same time")
    ap.add_argument("--count-jobs", type=int, default=16, help="files read at the same time to count events")
    ap.add_argument("--cmssw-dir", default="", help="CMSSW src area to set up before cmsRun (not needed after cmsenv)")
    args = ap.parse_args()

    xsec_list = load_xsec()
    counts = load_counts()
    dirs = sorted(glob.glob(os.path.join(args.base_dir, SAMPLE_GLOB)))
    print(f"{len(dirs)} sample folders in {args.base_dir}")

    # 1) every sample: mass, |V|^2, events, readable files
    rows, todo = [], []                 # todo: (row index, files, tag) of the samples that need cmsRun
    for d in dirs:
        m = NAME_PATTERN.search(os.path.basename(d))
        if not m:
            print("cannot read mass/V from", d)
            continue
        mass = float(m["m"])
        if args.mass is not None and mass != args.mass:
            continue
        if args.first is not None and len(rows) >= args.first:
            break
        v = float(m["v"])
        v2 = v if V_IS_V2 else v ** 2
        print(f"\nM={mass:g} |V|^2={v2:.3e}: {d}")

        files = sorted(glob.glob(os.path.join(d, "*.root")))
        sizes = {f: os.path.getsize(f) for f in files}
        new = [f for f in files if counts.get(f, [None])[0] != sizes[f]]      # not counted yet (or file changed)
        start = time.time()
        with ProcessPoolExecutor(max_workers=args.count_jobs) as ex:     # processes: really in parallel
            for f, n, e in ex.map(safe_count, new, chunksize=4):
                if e is None:
                    counts[f] = [sizes[f], n]
        if new:
            save_counts(counts)
        results = [(f, counts[f][1], None) if f in counts and counts[f][0] == sizes[f]
                   else (f, 0, "unreadable") for f in files]
        print(f"  counted {len(new)} new files in {time.time() - start:.0f} s "
              f"({len(files) - len(new)} from {os.path.basename(COUNT_CACHE)})")
        n_events = sum(n for _, n, e in results if e is None)
        good = [f for f, _, e in results if e is None]
        bad = [(f, e) for f, _, e in results if e is not None]
        print(f"  {len(good)} files, {n_events} events" + (f", {len(bad)} unreadable files skipped" if bad else ""))
        tau = hnl_tau_s(mass, v2, MAJORANA)

        if args.no_xsec:
            xsec = find_xsec(xsec_list, mass, v2)
        else:
            xsec = float("nan")                            # filled in step 2
            xsec_files = good if args.xsec_files < 0 else good[:args.xsec_files]
            todo.append((len(rows), xsec_files, f"M{mass:g}_V2_{v2:.3e}"))
        rows.append({"mass_GeV": mass, "V2": v2, "tau_s": tau, "ctau_cm": C_CM_PER_S * tau,
                     "n_events": n_events, "xsec_pb": xsec})

    # 2) cross sections: GenXSecAnalyzer, --jobs samples at the same time
    if todo:
        print(f"\ncross sections of {len(todo)} samples, {args.jobs} at a time")
        with ThreadPoolExecutor(max_workers=args.jobs) as ex:
            futures = {ex.submit(run_genxsec, files, tag, args.xsec_max_events, args.cmssw_dir): (i, files, tag)
                       for i, files, tag in todo}
            for fut in as_completed(futures):              # as soon as one sample is done
                i, files, tag = futures[fut]
                xsec, xsec_err = fut.result()
                mass, v2 = rows[i]["mass_GeV"], rows[i]["V2"]
                rows[i]["xsec_pb"] = xsec
                if math.isnan(xsec):
                    continue
                rel = xsec_err / xsec if xsec else float("nan")
                print(f"  {tag}: sigma = {xsec:.6g} +- {xsec_err:.3g} pb (relative error {rel:.2%}, "
                      f"{len(files)} files)" + ("   <-- above 1%: use more events" if rel > 0.01 else ""))
                xsec_list = [r for r in xsec_list if not (r[0] == mass and abs(r[1] - v2) <= 0.02 * v2)]
                xsec_list.append((mass, v2, xsec, xsec_err, len(files)))
                save_xsec(xsec_list)                    # saved after every sample

    if not rows:
        print("no samples")
        return
    df = pd.DataFrame(rows).sort_values(["mass_GeV", "V2"]).reset_index(drop=True)
    out = make_table(df)
    out.to_csv(OUT_CSV, index=False)
    coupling_table(df).to_csv(COUPLING_CSV, index=False, header=False)
    print()
    print(out.to_string(index=False))
    print("written:", OUT_CSV)
    print("written:", COUPLING_CSV, "(Google Sheets: File > Import > Upload)")
    if not args.no_xsec:
        print("cross sections:", XSEC_CSV)

    # ---------------- optional: upload to a Google Sheet ----------------
    # Simplest alternative: in Google Sheets use File > Import > Upload and pick the CSV.
    if UPLOAD:
        import gspread
        gc = gspread.service_account(filename="service_account.json")   # key of a Google service account
        ws = gc.open("HNL samples").sheet1          # the sheet must be shared with the service-account e-mail
        ws.clear()
        values = [out.columns.tolist()] + json.loads(out.to_json(orient="values"))
        ws.update(range_name="A1", values=values)
        print("uploaded to the Google Sheet")


if __name__ == "__main__":
    main()
