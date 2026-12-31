#!/usr/bin/env python3
"""
STEP 5: plots and yields from a .coffea output of run_analysis.py.

Each dataset (<sample>__<era>) is scaled to  xsec_pb * 1000 * lumi_fb / sumw  (xsec, lumi from the fileset
metadata) and the eras are added; samples are grouped by process (ttbar, wjets, dy, ...) and stacked.
Datasets with xsec_pb = null are left out (a warning is printed).

    python3 scripts/plot.py --input outputs/hnl.coffea --fileset filesets/2024/mumu.json
    python3 scripts/plot.py --input work_ana/condor_2024_mumu/merged.coffea --fileset filesets/2024/mumu.json --log
Output: plots/<histogram>.png and the yields table on the screen.
"""
import argparse
import json
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from coffea.util import load  # noqa: E402

COLORS = {"ttbar": "#257de0", "wjets": "#00b894", "dy": "#f47230", "qcd": "#a06cd5", "signal": "#191919"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--fileset", required=True, help="the fileset used for the run (for xsec, lumi, process)")
    ap.add_argument("--out-dir", default="plots")
    ap.add_argument("--log", action="store_true", help="log y axis")
    args = ap.parse_args()

    out = load(args.input)
    with open(args.fileset) as f:
        meta = {k: v.get("metadata", {}) for k, v in json.load(f).items()}

    scale, skipped = {}, []
    for ds, sumw in out["sumw"].items():
        m = meta.get(ds, {})
        if m.get("xsec_pb") is None or not m.get("lumi_fb") or sumw == 0:
            skipped.append(ds)
            continue
        scale[ds] = m["xsec_pb"] * 1000.0 * m["lumi_fb"] / sumw
    for ds in skipped:
        print(f"WARNING: {ds} left out (xsec_pb or lumi_fb missing in the fileset metadata, or sum of weights 0)")
    if not scale:
        sys.exit("nothing to plot")
    lumi = sum({meta[d]["era"]: meta[d]["lumi_fb"] for d in scale}.values())

    # ---- yields after each cut, per process
    procs = sorted({meta[d]["process"] for d in scale})
    cuts = list(next(iter(out["cutflow"].values())).keys())
    print(f"\nexpected events for {lumi:.1f} fb^-1")
    print(f"{'cut':24s}" + "".join(f"{p:>14s}" for p in procs))
    for cut in cuts:
        row = [sum(out["cutflow"][d][cut] * s for d, s in scale.items() if meta[d]["process"] == p) for p in procs]
        print(f"{cut:24s}" + "".join(f"{v:14.4g}" for v in row))

    # ---- stacked histograms
    os.makedirs(args.out_dir, exist_ok=True)
    for name, h in out["hists"].items():
        axis = h.axes["x"]
        edges = axis.edges
        stacks, labels, colors = [], [], []
        for p in procs:
            vals = np.zeros(len(edges) - 1)
            for d, s in scale.items():
                if meta[d]["process"] == p and d in h.axes["dataset"]:
                    vals += h[{"dataset": d}].values() * s
            stacks.append(vals)
            labels.append(f"{p} ({vals.sum():.3g})")
            colors.append(COLORS.get(p, None))
        fig, ax = plt.subplots(figsize=(7, 5))
        ax.hist([edges[:-1]] * len(stacks), bins=edges, weights=stacks, stacked=True, histtype="stepfilled",
                label=labels, color=colors, edgecolor="white", linewidth=0.5)
        ax.set_xlabel(axis.label)
        ax.set_ylabel("events")
        if args.log:
            ax.set_yscale("log")
        ax.set_title(f"simulation, {lumi:.1f} fb$^{{-1}}$ (13.6 TeV)", loc="right", fontsize=10)
        ax.legend(frameon=False, fontsize=9)
        fig.tight_layout()
        path = os.path.join(args.out_dir, f"{name}.png")
        fig.savefig(path, dpi=130)
        plt.close(fig)
        print(f"  {path}")


if __name__ == "__main__":
    main()
