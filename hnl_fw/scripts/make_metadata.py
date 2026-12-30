#!/usr/bin/env python3
"""
STEP 1: metadata. For every sample in config/samples_<tag>.yaml and every era, find the MiniAOD dataset(s) in
DAS and store the list of files with their number of events, plus process, cross section and era settings, in
    metadata/<tag>/<sample>__<era>.json
Every later step reads only these files (no DAS query at job time).

Run on lxplus after cmsenv (gives dasgoclient and PyYAML), with a grid proxy:
    voms-proxy-init -voms cms -rfc -valid 192:00
    python3 scripts/make_metadata.py                          # all samples, all eras of samples_2024.yaml
    python3 scripts/make_metadata.py --only TTto2L2Nu --eras 2024
    python3 scripts/make_metadata.py --list                   # only print the datasets found, write nothing
    python3 scripts/make_metadata.py --force                  # rewrite files that already exist
"""
import argparse
import datetime
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import common  # noqa: E402


def one(sample, spec, era, era_cfg):
    """DAS lookup for one sample and era. Returns (metadata dict or None, message)."""
    pattern = spec["das"].format(campaign=era_cfg["campaign"])
    datasets = common.das_datasets(pattern)
    datasets = [d for d in datasets if not any(x in d for x in spec.get("exclude", []))]
    if not datasets:
        return None, f"{sample:28s} {era:7s} NOTHING in DAS for {pattern}"
    entries, total = [], 0
    for ds in datasets:
        files = common.das_files_nevents(ds)
        n = sum(nev for _, nev in files)
        total += n
        entries.append({"name": ds, "nevents": n, "files": [{"lfn": l, "nevents": nev} for l, nev in files]})
    meta = {
        "sample": sample,
        "era": era,
        "process": spec.get("process", sample),
        "is_signal": bool(spec.get("is_signal", False)),
        "xsec_pb": spec.get("xsec_pb"),
        "lumi_fb": era_cfg.get("lumi_fb"),
        "das_pattern": pattern,
        "datasets": entries,
        "nfiles": sum(len(e["files"]) for e in entries),
        "nevents": total,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    lines = [f"{sample:28s} {era:7s} {len(datasets)} dataset(s), {meta['nfiles']} files, {total:,} events"]
    lines += [f"    {e['name']}  ({len(e['files'])} files, {e['nevents']:,} events)" for e in entries]
    return meta, "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--samples", default=os.path.join(common.CONFIG_DIR, "samples_2024.yaml"))
    ap.add_argument("--fw-config", default=None, help="default: config/fw.yaml")
    ap.add_argument("--out-dir", default=None, help="default: metadata/<tag of the samples file>")
    ap.add_argument("--only", nargs="*", default=None, help="only samples whose name contains one of these")
    ap.add_argument("--eras", nargs="*", default=None, help="default: the eras listed in the samples file")
    ap.add_argument("--jobs", type=int, default=6, help="DAS queries running at the same time")
    ap.add_argument("--force", action="store_true", help="rewrite metadata files that already exist")
    ap.add_argument("--list", action="store_true", help="only print what is found, write nothing")
    args = ap.parse_args()

    fw = common.load_fw_config(args.fw_config)
    smp = common.load_samples(args.samples)
    out_dir = args.out_dir or os.path.join(common.METADATA_DIR, common.tag_of(args.samples))
    eras = args.eras or smp["eras"]
    for e in eras:
        if e not in fw["eras"]:
            sys.exit(f"era {e} is not defined in fw.yaml (known: {', '.join(fw['eras'])})")

    todo = []
    for sample, spec in smp["samples"].items():
        if args.only and not any(o in sample for o in args.only):
            continue
        for era in eras:
            path = common.metadata_path(out_dir, sample, era)
            if os.path.exists(path) and not (args.force or args.list):
                print(f"{sample:28s} {era:7s} exists, kept ({path}; --force to redo)")
                continue
            todo.append((sample, spec, era))
    print(f"{len(todo)} sample x era to look up in DAS")

    def work(item):
        sample, spec, era = item
        try:
            return item, *one(sample, spec, era, fw["eras"][era])
        except RuntimeError as e:
            return item, None, f"{sample:28s} {era:7s} FAILED: {e}"

    missing = []
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for (sample, spec, era), meta, msg in pool.map(work, todo):
            print(msg)
            if meta is None:
                missing.append(f"{sample} {era}")
                continue
            if meta["xsec_pb"] is None:
                print(f"    note: xsec_pb not set for {sample} (the plots will skip it until it is filled)")
            if not args.list:
                common.write_json(common.metadata_path(out_dir, sample, era), meta)
    if not args.list:
        print(f"\nmetadata in {out_dir}")
    if missing:
        print("not found / failed:\n  " + "\n  ".join(missing))
        sys.exit(1)


if __name__ == "__main__":
    main()
