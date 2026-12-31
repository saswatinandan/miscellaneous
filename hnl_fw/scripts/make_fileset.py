#!/usr/bin/env python3
"""
STEP 3: coffea fileset. Collect the NanoAOD files made in step 2 and write a fileset JSON for the analysis:
    {"<sample>__<era>": {"files": {"root://eoscms.cern.ch//eos/...root": "Events", ...},
                         "metadata": {"sample", "era", "process", "xsec_pb", "lumi_fb", "is_signal", ...}}}
Only files that exist are taken (a sample still being produced gets the files done so far; rerun later).

    python3 scripts/make_fileset.py                         # era 2024, channel mumu -> filesets/2024/mumu.json
    python3 scripts/make_fileset.py --only TTto2L2Nu --out filesets/tt_test.json
    python3 scripts/make_fileset.py --no-xrootd             # plain /eos paths (to read through the mount)
"""
import argparse
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import common  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--era", default="2024")
    ap.add_argument("--channel", default="mumu", choices=common.CHANNELS, help="emu = e mu and mu e")
    ap.add_argument("--metadata", nargs="+", default=None,
                    help="metadata JSON(s) of step 1 (default: metadata/<era>/<channel>/bkg.json and signal.json)")
    ap.add_argument("--fw-config", default=None)
    ap.add_argument("--nano-base", default=None, help="default: settings.nano_out_base of fw.yaml")
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--signal", action="store_true", help="only the signal samples")
    ap.add_argument("--bkg", action="store_true", help="alone: only background; with --signal / --mass: both")
    ap.add_argument("--mass", type=float, nargs="*", default=None,
                    help="only signal samples with these HNL masses in GeV (default: all masses)")
    ap.add_argument("--no-xrootd", action="store_true", help="write /eos paths instead of root://eoscms...")
    ap.add_argument("--out", default=None, help="default: filesets/<era>/<channel>.json")
    args = ap.parse_args()

    fw = common.load_fw_config(args.fw_config)
    base = (args.nano_base or fw["settings"]["nano_out_base"]).rstrip("/")
    prefix = "" if args.no_xrootd else fw["settings"]["eos_xrootd"]
    common.check_era_channel(fw, args.era, args.channel)
    args.metadata = args.metadata or common.metadata_files(args.era, args.channel)
    out = args.out or common.fileset_file(args.era, args.channel)

    fileset, total = {}, 0
    print(f"{'dataset':40s} {'NanoAOD files':>14s} {'MiniAOD files':>14s}")
    kind = common.sample_kind(args.signal, args.bkg, args.mass)   # nothing given = signal + background
    for m in common.read_metadata(args.metadata, args.only, [args.era], args.mass, kind):
        files = sorted(glob.glob(os.path.join(common.nano_dir(fw, base, m["sample"], m["era"]), "*.root")))
        key = f"{m['sample']}__{m['era']}"
        print(f"{key:40s} {len(files):14d} {m['nfiles']:14d}")
        if not files:
            continue
        total += len(files)
        meta = {k: m.get(k) for k in ("sample", "era", "process", "xsec_pb", "xsec_note", "lumi_fb", "is_signal", "nevents")}
        meta["n_nano_files"], meta["n_miniaod_files"] = len(files), m["nfiles"]
        fileset[key] = {"files": {prefix + f: "Events" for f in files}, "metadata": meta}
    if not fileset:
        sys.exit(f"no NanoAOD file found under {common.nano_dir(fw, base, '<sample>', '<era>')}/")
    common.write_json(out, fileset)
    print(f"\n{len(fileset)} dataset(s), {total} file(s) -> {out}")


if __name__ == "__main__":
    main()
