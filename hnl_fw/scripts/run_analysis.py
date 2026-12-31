#!/usr/bin/env python3
"""
STEP 4: run the coffea analysis (analysis/processor.py) on a fileset from step 3.

Needs a python with coffea, hist and pyyaml (NOT the cmsenv python), e.g. once on lxplus:
    python3 -m venv ~/hnlvenv && source ~/hnlvenv/bin/activate && pip install coffea hist pyyaml matplotlib
and a grid proxy to read the files with xrootd.

Local, in parallel (--workers processes, one chunk of --chunksize events each):
    python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --workers 8
    python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --only TTto2L2Nu --maxchunks 2   # quick test
HTCondor (the fileset is split into jobs of --files-per-job files; each job runs this script with --workers 1):
    python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --condor --files-per-job 10
    python3 scripts/run_analysis.py --resubmit work_ana/condor_2024_mumu   # jobs that left no output
    python3 scripts/run_analysis.py --merge work_ana/condor_2024_mumu      # when the jobs are done
Output: a .coffea file (coffea.util.save) with sumw, cutflow and histograms; plot it with scripts/plot.py.
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time

FW_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, FW_DIR)

JOB_SH = """#!/bin/bash
# one analysis job: argument <job index>; reads part_<i>.json, writes out_<i>.coffea (sent back by condor)
echo "host: $(hostname)  start: $(date)"
{env}
python3 {script} --fileset part_$1.json --workers 1 --chunksize {chunksize} --out out_$1.coffea || exit 1
echo "end: $(date)"
"""

SUB = """universe                = vanilla
executable              = {job_sh}
arguments               = $(job)
transfer_input_files    = {parts}/part_$(job).json
transfer_output_files   = out_$(job).coffea
transfer_output_remaps  = "out_$(job).coffea = {outputs}/out_$(job).coffea"
output                  = {logs}/$(ClusterId).$(ProcId).out
error                   = {logs}/$(ClusterId).$(ProcId).err
log                     = {logs}/$(ClusterId).log
should_transfer_files   = YES
when_to_transfer_output = ON_EXIT
use_x509userproxy       = true
x509userproxy           = {proxy}
request_cpus            = 1
request_memory          = 2500
+JobFlavour             = "{flavour}"
max_retries             = {retries}
queue job from {joblist}
"""


def load_fileset(path, only=None):
    with open(path) as f:
        fs = json.load(f)
    if only:
        fs = {k: v for k, v in fs.items() if any(o in k for o in only)}
    if not fs:
        sys.exit(f"no dataset selected from {path}")
    return fs


def triggers_by_era():
    try:
        from fw import common
        return {e: c.get("triggers", ["HLT_IsoMu24"]) for e, c in common.load_fw_config()["eras"].items()}
    except Exception as e:                                        # noqa: BLE001  (config optional here)
        print(f"note: fw.yaml not read ({e}); using HLT_IsoMu24")
        return {}


def run_local(args):
    from coffea import processor
    from coffea.nanoevents import NanoAODSchema
    from coffea.util import save
    from analysis.processor import HNLProcessor

    fileset = load_fileset(args.fileset, args.only)
    nfiles = sum(len(v["files"]) for v in fileset.values())
    print(f"{len(fileset)} dataset(s), {nfiles} file(s); {args.workers} worker(s), chunks of {args.chunksize} events")
    if args.workers > 1:
        executor = processor.FuturesExecutor(workers=args.workers, status=not args.quiet)
    else:
        executor = processor.IterativeExecutor(status=not args.quiet)
    runner = processor.Runner(executor=executor, schema=NanoAODSchema, chunksize=args.chunksize,
                              maxchunks=args.maxchunks, skipbadfiles=args.skip_bad_files,
                              xrootdtimeout=args.xrootd_timeout)
    t0 = time.time()
    out = runner(fileset, processor_instance=HNLProcessor(triggers=triggers_by_era()), treename="Events")
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    save(out, args.out)
    print(f"done in {time.time() - t0:.0f} s -> {args.out}")
    print_cutflow(out)


def print_cutflow(out):
    for ds, cf in sorted(out["cutflow"].items()):
        print(f"\n{ds}   (sum of weights of all events: {out['sumw'][ds]:.4g})")
        for cut, v in cf.items():
            print(f"  {cut:24s} {v:14.4g}")


def submit_condor(args):
    from fw import common
    fileset = load_fileset(args.fileset, args.only)
    # filesets/2024/mumu.json -> condor_2024_mumu
    parts = os.path.normpath(os.path.splitext(args.fileset)[0]).split(os.sep)
    tag = "_".join(parts[-2:]) if len(parts) >= 2 and parts[-2] != "filesets" else parts[-1]
    sub_dir = os.path.abspath(os.path.join(args.work_dir, f"condor_{tag}"))
    parts, outputs, logs = (os.path.join(sub_dir, d) for d in ("parts", "outputs", "logs"))
    if os.path.isdir(parts):
        shutil.rmtree(parts)                                      # a new submission replaces the old split
    for d in (parts, outputs, logs):
        os.makedirs(d, exist_ok=True)

    njobs = 0
    for ds, entry in sorted(fileset.items()):
        files = list(entry["files"].items())
        for group in common.chunks(files, args.files_per_job):
            part = {ds: {"files": dict(group), "metadata": entry.get("metadata", {})}}
            common.write_json(os.path.join(parts, f"part_{njobs}.json"), part)
            njobs += 1
    env = common.load_fw_config()["settings"]["analysis_env"]
    job_sh = os.path.join(sub_dir, "job.sh")
    with open(job_sh, "w") as f:
        f.write(JOB_SH.format(env=env, script=os.path.abspath(__file__), chunksize=args.chunksize))
    os.chmod(job_sh, 0o755)
    for old in glob.glob(os.path.join(outputs, "out_*.coffea")):
        os.remove(old)                                            # outputs of a previous split do not match
    print(f"{njobs} job(s), {args.files_per_job} file(s) each")
    write_and_submit(sub_dir, "analysis", list(range(njobs)), args)
    print(f"when done:  python3 scripts/run_analysis.py --merge {sub_dir}"
          f"      (missing jobs: --resubmit {sub_dir})")


def write_and_submit(sub_dir, name, jobs, args):
    """Write <name>.sub running the given job indices (part_<i>.json) and submit it."""
    from fw import common
    joblist = os.path.join(sub_dir, f"{name}.jobs")
    with open(joblist, "w") as f:
        f.write("\n".join(str(j) for j in jobs) + "\n")
    proxy = common.find_proxy(args.proxy) if not args.no_submit else "<proxy>"
    sub = os.path.join(sub_dir, f"{name}.sub")
    with open(sub, "w") as f:
        f.write(SUB.format(job_sh=os.path.join(sub_dir, "job.sh"), parts=os.path.join(sub_dir, "parts"),
                           outputs=os.path.join(sub_dir, "outputs"), logs=os.path.join(sub_dir, "logs"), proxy=proxy,
                           flavour=args.job_flavour, retries=args.max_retries, joblist=joblist))
    exe = shutil.which("condor_submit")
    if args.no_submit or not exe:
        print(f"  condor_submit {sub}      # {len(jobs)} job(s)")
    else:
        subprocess.run([exe, sub], check=True)


def missing_jobs(sub_dir):
    njobs = len(glob.glob(os.path.join(sub_dir, "parts", "part_*.json")))
    done = {int(os.path.basename(o)[4:-7]) for o in glob.glob(os.path.join(sub_dir, "outputs", "out_*.coffea"))}
    return njobs, sorted(set(range(njobs)) - done)


def resubmit(args):
    njobs, missing = missing_jobs(args.resubmit)
    print(f"{njobs - len(missing)} of {njobs} job output(s) found, {len(missing)} to resubmit")
    if missing:
        write_and_submit(os.path.abspath(args.resubmit), "resubmit", missing, args)


def merge(args):
    from coffea.processor import accumulate
    from coffea.util import load, save
    sub_dir = args.merge
    outs = sorted(glob.glob(os.path.join(sub_dir, "outputs", "out_*.coffea")))
    if not outs:
        sys.exit(f"no output in {sub_dir}/outputs")
    njobs, missing = missing_jobs(sub_dir)
    print(f"{len(outs)} of {njobs} job output(s) found")
    if missing:
        print(f"MISSING jobs: {missing[:50]}{' ...' if len(missing) > 50 else ''}")
        if not args.allow_missing:
            sys.exit(f"resubmit them:  python3 scripts/run_analysis.py --resubmit {sub_dir}\n"
                     "(or use --allow-missing to merge what exists)")
    out = accumulate(load(o) for o in outs)
    path = args.out if args.out != DEFAULT_OUT else os.path.join(sub_dir, "merged.coffea")
    save(out, path)
    print(f"merged -> {path}")
    print_cutflow(out)


DEFAULT_OUT = "outputs/hnl.coffea"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fileset", default=None)
    ap.add_argument("--only", nargs="*", default=None, help="only datasets whose name contains one of these")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=4, help="local processes (1 = no parallelism)")
    ap.add_argument("--chunksize", type=int, default=200_000)
    ap.add_argument("--maxchunks", type=int, default=None, help="at most this many chunks per dataset (test)")
    ap.add_argument("--skip-bad-files", action="store_true", help="skip unreadable files instead of stopping")
    ap.add_argument("--xrootd-timeout", type=int, default=120)
    ap.add_argument("--quiet", action="store_true", help="no progress bars")
    ap.add_argument("--condor", action="store_true", help="split the fileset and submit HTCondor jobs")
    ap.add_argument("--files-per-job", type=int, default=10)
    ap.add_argument("--work-dir", default="work_ana")
    ap.add_argument("--no-submit", action="store_true")
    ap.add_argument("--job-flavour", default="longlunch")
    ap.add_argument("--max-retries", type=int, default=2)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--merge", default=None, metavar="CONDOR_DIR", help="merge the job outputs of a condor submission")
    ap.add_argument("--resubmit", default=None, metavar="CONDOR_DIR", help="resubmit the jobs without output")
    ap.add_argument("--allow-missing", action="store_true", help="with --merge: merge even if some jobs are missing")
    args = ap.parse_args()

    if args.merge:
        merge(args)
    elif args.resubmit:
        resubmit(args)
    elif not args.fileset:
        sys.exit("give --fileset (or --merge)")
    elif args.condor:
        submit_condor(args)
    else:
        run_local(args)


if __name__ == "__main__":
    main()
