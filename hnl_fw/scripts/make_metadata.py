#!/usr/bin/env python3
"""
STEP 1: metadata. For every sample in config/samples_<tag>.yaml and every era, find the MiniAOD dataset(s) in
DAS and write ONE file, metadata/<tag>.json:
    {"tag": "2024", "created": ..., "samples": {"<sample>__<era>": {
        "sample", "era", "process", "is_signal", "xsec_pb", "xsec_note", "lumi_fb",
        "das_pattern":  the pattern searched,
        "das_search":   dasgoclient command that lists the datasets,
        "datasets": [{"name", "nevents", "nfiles", "das_files": dasgoclient command that lists its files}],
        "nevents", "nfiles", "created"}}}
If DAS has several datasets for a sample (main, _ext1, ...), only the one with the most events is used
(dataset_choice: largest, the default in the samples file; "all" adds them all); the others are listed under
"not_used_datasets". The file lists are NOT stored: produce_nano.py runs the "das_files" query when it makes the
jobs (locally or for condor) and keeps all lists in one file, work_nano/filelists.json.

Run on lxplus after cmsenv (gives dasgoclient and PyYAML), with a grid proxy:
    voms-proxy-init -voms cms -rfc -valid 192:00
    python3 scripts/make_metadata.py --list                   # print what DAS finds, write nothing
    python3 scripts/make_metadata.py                          # all samples, all eras of samples_2024.yaml
    python3 scripts/make_metadata.py --only TTto2L2Nu         # add / update only these samples
    python3 scripts/make_metadata.py --force                  # look up again samples already in the file
    python3 scripts/make_metadata.py --signal                 # only the signal samples (EOS), all masses
    python3 scripts/make_metadata.py --mass 3 5 8             # only the signal samples with these masses
Signal (block "signal:" of the samples file): private MiniAOD on EOS, one sample per directory; the entry has
"source": "eos", "mass", "eos_dir", "eos_files" (command that lists its files) instead of the DAS fields.
"""
import argparse
import datetime
import fnmatch
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import common  # noqa: E402


def one(sample, spec, era, era_cfg, choice):
    """DAS lookup for one sample and era. Returns (metadata entry or None, message).
    choice "largest": of several datasets (main, _ext1, ...) only the one with the most events is used;
    choice "all": all of them are added to the sample."""
    pattern = spec["das"].format(campaign=era_cfg["campaign"])
    datasets = common.das_datasets(pattern)
    datasets = [d for d in datasets if not any(x in d for x in spec.get("exclude", []))]
    if not datasets:
        return None, f"{sample:34s} {era:6s} NOTHING in DAS for {pattern}"
    entries = []
    for ds in datasets:
        files = common.das_files_nevents(ds)                       # only counted, not stored
        entries.append({"name": ds, "nevents": sum(n for _, n in files), "nfiles": len(files),
                        "das_files": f'dasgoclient -query "file dataset={ds}"'})
    dropped = []
    if choice == "largest" and len(entries) > 1:
        best = max(entries, key=lambda e: e["nevents"])
        dropped = [{"name": e["name"], "nevents": e["nevents"], "nfiles": e["nfiles"]} for e in entries if e is not best]
        entries = [best]
    meta = {
        "sample": sample,
        "era": era,
        "process": spec.get("process", sample),
        "is_signal": bool(spec.get("is_signal", False)),
        "xsec_pb": spec.get("xsec_pb"),
        "xsec_note": spec.get("xsec_note", ""),
        "lumi_fb": era_cfg.get("lumi_fb"),
        "das_pattern": pattern,
        "das_search": f'dasgoclient -query "dataset dataset={pattern}"',
        "dataset_choice": choice,
        "datasets": entries,
        "not_used_datasets": dropped,
        "nevents": sum(e["nevents"] for e in entries),
        "nfiles": sum(e["nfiles"] for e in entries),
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    lines = [f"{sample:34s} {era:6s} {len(entries)} dataset(s), {meta['nfiles']} files, {meta['nevents']:,} events"]
    lines += [f"    {e['name']}  ({e['nfiles']} files, {e['nevents']:,} events)" for e in entries]
    lines += [f"    not used: {e['name']}  ({e['nfiles']} files, {e['nevents']:,} events)" for e in dropped]
    return meta, "\n".join(lines)


def count_events(files):
    """Events in MiniAOD files (tree "Events") with PyROOT (there after cmsenv); None if PyROOT is not there."""
    try:
        import ROOT  # noqa: F401
    except ImportError:
        return None
    n = 0
    for f in files:
        tf = ROOT.TFile.Open(f if not f.startswith("/eos/") else "root://eoscms.cern.ch/" + f)
        if not tf or tf.IsZombie():
            raise RuntimeError(f"cannot open {f}")
        n += int(tf.Get("Events").GetEntries())
        tf.Close()
    return n


def signal_entries(sig, eras, fw, only, masses, count, skip=()):
    """Metadata entries of the signal samples on EOS: one per directory of sig["eos_dir"] matching dir_glob."""
    base = sig["eos_dir"].rstrip("/")
    if os.path.isdir(base):
        dirs = sorted(d for d in os.listdir(base) if fnmatch.fnmatch(d, sig["dir_glob"]))
    else:
        r = common.subprocess.run(["xrdfs", "root://eoscms.cern.ch", "ls", base], capture_output=True, text=True)
        dirs = sorted(os.path.basename(l.strip()) for l in r.stdout.splitlines()
                      if fnmatch.fnmatch(os.path.basename(l.strip()), sig["dir_glob"]))
    if not dirs:
        print(f"signal: no directory {sig['dir_glob']} in {base}")
    out = []
    for d in dirs:
        sample = d[:-len(sig["strip"])] if sig.get("strip") and d.endswith(sig["strip"]) else d
        mass = common.sample_mass(sample)
        if only and not any(o in sample for o in only):
            continue
        if masses and (mass is None or not any(abs(mass - x) < 1e-6 for x in masses)):
            continue
        if all(f"{sample}__{era}" in skip for era in eras if era in sig.get("eras", eras)):
            print(f"{sample:34s} already in the metadata file, kept (--force to redo)")
            continue
        path = f"{base}/{d}"
        files = common.eos_root_files(path)
        nev = count_events(files) if count and files else None
        for era in eras:
            if era not in sig.get("eras", eras):
                continue
            out.append({
                "sample": sample, "era": era, "process": sig.get("process", "signal"), "is_signal": True,
                "mass": mass, "source": "eos",
                "xsec_pb": (sig.get("xsec_pb_by_sample") or {}).get(sample, sig.get("xsec_pb")),
                "xsec_note": sig.get("xsec_note", ""), "lumi_fb": fw["eras"][era].get("lumi_fb"),
                "eos_dir": path, "eos_files": f"ls {path}/*.root",
                "datasets": [{"name": path, "nevents": nev, "nfiles": len(files), "eos_files": f"ls {path}/*.root"}],
                "nevents": nev, "nfiles": len(files),
                "created": datetime.datetime.now().isoformat(timespec="seconds"),
            })
            print(f"{sample:34s} {era:6s} signal M = {mass} GeV, {len(files)} files, "
                  f"{'?' if nev is None else f'{nev:,}'} events   ({path})")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--samples", default=os.path.join(common.CONFIG_DIR, "samples_2024.yaml"))
    ap.add_argument("--fw-config", default=None, help="default: config/fw.yaml")
    ap.add_argument("--out", default=None, help="default: metadata/<tag of the samples file>.json")
    ap.add_argument("--only", nargs="*", default=None, help="only samples whose name contains one of these")
    ap.add_argument("--eras", nargs="*", default=None, help="default: the eras listed in the samples file")
    ap.add_argument("--jobs", type=int, default=6, help="DAS queries running at the same time")
    ap.add_argument("--force", action="store_true", help="look up again samples that are already in the file")
    ap.add_argument("--list", action="store_true", help="only print what is found, write nothing")
    ap.add_argument("--signal", action="store_true", help="only the signal samples (EOS)")
    ap.add_argument("--bkg", action="store_true",
                    help="the background samples (DAS); alone: only background, with --signal / --mass: both")
    ap.add_argument("--mass", type=float, nargs="*", default=None,
                    help="only signal samples with these HNL masses in GeV (e.g. --mass 3 5 8); default: all masses")
    ap.add_argument("--no-signal-events", action="store_true", help="do not count the signal events (faster)")
    args = ap.parse_args()

    fw = common.load_fw_config(args.fw_config)
    smp = common.load_samples(args.samples)
    tag = common.tag_of(args.samples)
    out = args.out or common.metadata_file(tag)
    eras = args.eras or smp["eras"]
    for e in eras:
        if e not in fw["eras"]:
            sys.exit(f"era {e} is not defined in fw.yaml (known: {', '.join(fw['eras'])})")

    default_choice = smp.get("dataset_choice", "largest")
    for name, spec in smp["samples"].items():
        if spec.get("dataset_choice", default_choice) not in ("largest", "all"):
            sys.exit(f"{name}: dataset_choice must be 'largest' or 'all'")
    store = common.load_metadata_file(out)                       # entries already there are kept
    kind = common.sample_kind(args.signal, args.bkg, args.mass)   # nothing given = signal + background
    do_signal = "signal" in smp and kind in (None, "signal")
    do_bkg = kind in (None, "bkg")
    todo = []
    for sample, spec in (smp["samples"].items() if do_bkg else []):
        if args.only and not any(o in sample for o in args.only):
            continue
        for era in eras:
            if f"{sample}__{era}" in store["samples"] and not (args.force or args.list):
                print(f"{sample:34s} {era:6s} already in {out}, kept (--force to redo)")
                continue
            todo.append((sample, spec, era))
    print(f"{len(todo)} background sample x era to look up in DAS")

    def work(item):
        sample, spec, era = item
        try:
            return item, *one(sample, spec, era, fw["eras"][era], spec.get("dataset_choice", default_choice))
        except RuntimeError as e:
            return item, None, f"{sample:34s} {era:6s} FAILED: {e}"

    missing = []
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for (sample, spec, era), meta, msg in pool.map(work, todo):
            print(msg)
            if meta is None:
                missing.append(f"{sample} {era}")
                continue
            if meta["xsec_pb"] is None:
                print(f"    note: xsec_pb not set for {sample} (the plots will skip it until it is filled)")
            store["samples"][f"{sample}__{era}"] = meta
    if do_signal:
        print("signal samples on EOS:")
        skip = () if (args.force or args.list) else set(store["samples"])
        for meta in signal_entries(smp["signal"], eras, fw, args.only, args.mass, not args.no_signal_events, skip):
            store["samples"][f"{meta['sample']}__{meta['era']}"] = meta
    if not args.list:
        store.update(tag=tag, samples_file=os.path.relpath(os.path.abspath(args.samples), common.FW_DIR),
                     created=datetime.datetime.now().isoformat(timespec="seconds"))
        store["samples"] = dict(sorted(store["samples"].items()))
        common.write_json(out, store)
        print(f"\n{len(store['samples'])} sample x era in {out}")
    if missing:
        print("not found / failed:\n  " + "\n  ".join(missing))
        sys.exit(1)


if __name__ == "__main__":
    main()
