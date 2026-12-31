#!/usr/bin/env python3
"""
STEP 1: metadata of one era and channel, from config/<era>/<channel>/samples.yaml:
    background (entries with "das")  -> metadata/<era>/<channel>/bkg.json     (looked up in DAS)
    signal     (entries with "eos")  -> metadata/<era>/<channel>/signal.json  (private MiniAOD on EOS)
--bkg / --signal / --mass: only that file; nothing given: both. Each file:
    {"era", "channel", "created", "samples": {"<sample>__<era>": {
        "sample", "era", "channel", "process", "is_signal", "xsec_pb", "xsec_note", "lumi_fb",
        background: "das_pattern", "das_search" (dasgoclient command that lists the datasets),
                    "datasets": [{"name", "nevents", "nfiles", "das_files": dasgoclient command that lists its files}]
        signal:     "mass", "coupling" (|V|), "ctau_mm", "eos_dir", "eos_files" (command that lists its files),
        "nevents", "nfiles", "created"}}}
If DAS has several datasets for a sample (main, _ext1, ...), only the one with the most events is used
(dataset_choice: largest, the default in the samples file; "all" adds them all); the others are listed under
"not_used_datasets". A "*" in a signal "eos" path gives one sample per matching directory; its process is
M<mass>_ctau<ctau>mm (ctau from the mass and |V| in the name, Gronau's formula, Majorana). The file lists are NOT
stored: produce_nano.py makes them when it makes the jobs and keeps them in work_nano/filelists.json.

Run on lxplus after cmsenv (gives dasgoclient, PyYAML and PyROOT for the signal event counts), with a grid proxy:
    voms-proxy-init -voms cms -rfc -valid 192:00
    python3 scripts/make_metadata.py --list                   # print what is found, write nothing
    python3 scripts/make_metadata.py                          # era 2024, channel mumu: background + signal
    python3 scripts/make_metadata.py --era 2024 --channel ee  # another channel (needs config/2024/ee/samples.yaml)
    python3 scripts/make_metadata.py --only TTto2L2Nu         # add / update only these samples
    python3 scripts/make_metadata.py --force                  # look up again samples already in the file
    python3 scripts/make_metadata.py --signal                 # only the signal samples, all masses
    python3 scripts/make_metadata.py --mass 3 5 8             # only the signal samples with these masses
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
        import ROOT
    except ImportError:
        return None
    ROOT.EnableThreadSafety()                                      # several signal samples are counted at once
    n = 0
    for f in files:
        tf = ROOT.TFile.Open(f if not f.startswith("/eos/") else "root://eoscms.cern.ch/" + f)
        if not tf or tf.IsZombie():
            raise RuntimeError(f"cannot open {f}")
        n += int(tf.Get("Events").GetEntries())
        tf.Close()
    return n


def signal_dirs(sample, spec, only, masses):
    """[(sample name, EOS directory)] of a signal entry: its "eos" path, or every directory matching it if it has a *."""
    pattern = spec["eos"].rstrip("/")
    base, glob_part = os.path.split(pattern)
    if "*" not in pattern:
        found = [(sample, pattern)]
    else:
        if os.path.isdir(base):
            names = os.listdir(base)
        else:
            r = common.subprocess.run(["xrdfs", "root://eoscms.cern.ch", "ls", base], capture_output=True, text=True)
            names = [os.path.basename(l.strip()) for l in r.stdout.splitlines()]
        strip = spec.get("strip", "")
        found = [(d[:-len(strip)] if strip and d.endswith(strip) else d, f"{base}/{d}")
                 for d in sorted(names) if fnmatch.fnmatch(d, glob_part)]
        if not found:
            print(f"{sample}: no directory {glob_part} in {base}")
    out = []
    for name, path in found:
        mass = common.sample_mass(name)
        if only and not any(o in name for o in only):
            continue
        if masses and (mass is None or not any(abs(mass - x) < 1e-6 for x in masses)):
            continue
        out.append((name, path))
    return out


def one_signal(sample, path, spec, era, era_cfg, count):
    """EOS lookup for one signal sample and era. Returns (metadata entry, message), like one() for background."""
    files = common.eos_root_files(path)
    if not files:
        return None, f"{sample:34s} {era:6s} NO .root files in {path}"
    nev = count_events(files) if count else None
    hnl_type = spec.get("hnl_type", "majorana")
    mass, v = common.sample_mass(sample), common.sample_coupling(sample)
    ctau = common.hnl_ctau_mm(mass, v, common.sample_flavour(sample), hnl_type) if mass and v else None
    meta = {
        "sample": sample, "era": era, "is_signal": True,
        "process": spec.get("process") or common.signal_process(sample, hnl_type) or sample,
        "mass": mass, "coupling": v, "ctau_mm": ctau, "hnl_type": hnl_type, "source": "eos",
        "xsec_pb": (spec.get("xsec_pb_by_sample") or {}).get(sample, spec.get("xsec_pb")),
        "xsec_note": spec.get("xsec_note", ""), "lumi_fb": era_cfg.get("lumi_fb"),
        "eos_dir": path, "eos_files": f"ls {path}/*.root",
        "datasets": [{"name": path, "nevents": nev, "nfiles": len(files), "eos_files": f"ls {path}/*.root"}],
        "nevents": nev, "nfiles": len(files),
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    return meta, (f"{sample:34s} {era:6s} {meta['process']}, {len(files)} files, "
                  f"{'?' if nev is None else f'{nev:,}'} events   ({path})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--era", default="2024")
    ap.add_argument("--channel", default="mumu", choices=common.CHANNELS, help="emu = e mu and mu e")
    ap.add_argument("--samples", default=None, help="default: config/<era>/<channel>/samples.yaml")
    ap.add_argument("--fw-config", default=None, help="default: config/fw.yaml")
    ap.add_argument("--only", nargs="*", default=None, help="only samples whose name contains one of these")
    ap.add_argument("--jobs", type=int, default=6, help="samples looked up at the same time (DAS and EOS)")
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
    common.check_era_channel(fw, args.era, args.channel)
    args.samples = args.samples or common.samples_file(args.era, args.channel)
    smp = common.load_samples(args.samples)
    eras = [args.era]
    bkg_samples = {k: v for k, v in smp["samples"].items() if "eos" not in v}      # looked up in DAS
    sig_samples = {k: v for k, v in smp["samples"].items() if "eos" in v}          # private MiniAOD on EOS

    default_choice = smp.get("dataset_choice", "largest")
    for name, spec in bkg_samples.items():
        if spec.get("dataset_choice", default_choice) not in ("largest", "all"):
            sys.exit(f"{name}: dataset_choice must be 'largest' or 'all'")
    # background -> metadata/<era>/<channel>/bkg.json, signal -> .../signal.json (entries already there are kept)
    out = {k: common.metadata_file(args.era, args.channel, k) for k in ("bkg", "signal")}
    stores = {k: common.load_metadata_file(p) for k, p in out.items()}
    kind = common.sample_kind(args.signal, args.bkg, args.mass)   # nothing given = signal + background
    do_signal = bool(sig_samples) and kind in (None, "signal")
    do_bkg = kind in (None, "bkg")
    # one task per (kind, sample, era): background is looked up in DAS, signal on EOS; all run in one pool
    todo = []
    for sample, spec in (bkg_samples.items() if do_bkg else []):
        if not args.only or any(o in sample for o in args.only):
            todo += [("bkg", sample, spec, era) for era in eras]
    for entry, spec in (sig_samples.items() if do_signal else []):
        for sample, path in signal_dirs(entry, spec, args.only, args.mass):
            todo += [("signal", sample, (path, spec), era) for era in eras]
    kept = [t for t in todo if f"{t[1]}__{t[3]}" in stores[t[0]]["samples"] and not (args.force or args.list)]
    for kd, sample, _, era in kept:
        print(f"{sample:34s} {era:6s} already in {out[kd]}, kept (--force to redo)")
    todo = [t for t in todo if t not in kept]
    print(f"{sum(t[0] == 'bkg' for t in todo)} background (DAS) + {sum(t[0] == 'signal' for t in todo)} signal (EOS) "
          f"sample x era to look up, {args.jobs} at a time")

    def work(task):
        kd, sample, spec, era = task
        try:
            if kd == "bkg":
                return task, *one(sample, spec, era, fw["eras"][era], spec.get("dataset_choice", default_choice))
            path, sspec = spec
            return task, *one_signal(sample, path, sspec, era, fw["eras"][era], not args.no_signal_events)
        except RuntimeError as e:
            return task, None, f"{sample:34s} {era:6s} FAILED: {e}"

    missing = []
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for (kd, sample, spec, era), meta, msg in pool.map(work, todo):
            print(msg)
            if meta is None:
                missing.append(f"{sample} {era}")
                continue
            if meta["xsec_pb"] is None:
                print(f"    note: xsec_pb not set for {sample} (the plots will skip it until it is filled)")
            meta["channel"] = args.channel
            stores[kd]["samples"][f"{sample}__{era}"] = meta
    if not args.list:
        for kd in [k for k, done in (("bkg", do_bkg), ("signal", do_signal)) if done]:   # the file(s) asked for
            store, path = stores[kd], out[kd]
            if not store["samples"]:
                continue
            store.update(era=args.era, channel=args.channel, samples_file=os.path.relpath(os.path.abspath(args.samples), common.FW_DIR),
                         created=datetime.datetime.now().isoformat(timespec="seconds"))
            store["samples"] = dict(sorted(store["samples"].items()))
            common.write_json(path, store)
            print(f"\n{len(store['samples'])} sample x era in {path}")
    if missing:
        print("not found / failed:\n  " + "\n  ".join(missing))
        sys.exit(1)


if __name__ == "__main__":
    main()
