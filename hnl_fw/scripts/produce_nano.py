#!/usr/bin/env python3
"""
STEP 2: MiniAOD -> NanoAOD with the displaced-muon ID and the EXO displaced SV tables, for every sample in the
metadata (step 1). The NanoAOD content is taken from the repository's produce_nanoaod*.py (same cmsDriver
options and the same EXTRA_CFG: relaxed mediumId, DispMuon table, EXO SV tables, GenPart vertex for signal);
only the GlobalTag / era are replaced by the values of config/fw.yaml for each era.

Variants (--variant): base -> produce_nanoaod.py, AN_step2 -> produce_nanoaod_AN_step2.py (AN IVF settings),
AN_step3 -> produce_nanoaod_AN_step3.py (+ AN muon-SV link, needs the CMSSW patch, see that script).

One cmsRun config is made per (variant, era, signal/background) with cmsDriver; input files, output file,
number of events and threads are given to it at run time (environment variables), so every job uses the same
config. Output:  <nano_out_base>/<variant>/<era>/<sample>/<input file name>_NanoAOD.root

Run on lxplus after cmsenv in a CMSSW >= 16_0_9 area (el8, e.g. inside cmssw-el8), with a grid proxy:
    python3 scripts/produce_nano.py --status                                  # done / missing per sample
    python3 scripts/produce_nano.py --local --test --only TTto2L2Nu --eras 2024   # 1 file, 200 events, here
    python3 scripts/produce_nano.py --local --workers 4 --only DYto2L          # 4 cmsRun at a time, here
    python3 scripts/produce_nano.py --condor                                  # one job per file, all samples
    python3 scripts/produce_nano.py --condor --no-submit                      # only write the submit files
    python3 scripts/produce_nano.py --condor --files-per-job 3 --max-events 50000
Re-running the same command only redoes outputs that do not exist yet (failed or missing jobs).
condor_submit is not available inside cmssw-el8: there use --no-submit, leave the container and submit the
printed .sub files.
"""
import argparse
import hashlib
import importlib
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import common  # noqa: E402

VARIANTS = {"base": "produce_nanoaod", "AN_step2": "produce_nanoaod_AN_step2", "AN_step3": "produce_nanoaod_AN_step3"}
CFG_NAME = "nano_cfg.py"

RUNTIME_CFG = '''
# ---------------- added by hnl_fw/scripts/produce_nano.py: inputs and outputs given at run time ----------------
import os as _os
process.source.fileNames = cms.untracked.vstring(_os.environ["FW_INPUTS"].split(","))
process.maxEvents.input = cms.untracked.int32(int(_os.environ.get("FW_MAXEVENTS", "-1")))
for _name in process.outputModules_():
    getattr(process, _name).fileName = cms.untracked.string("file:" + _os.environ.get("FW_OUTPUT", "nano.root"))
if int(_os.environ.get("FW_NTHREADS", "0")) > 0:
    process.options.numberOfThreads = int(_os.environ["FW_NTHREADS"])
    process.options.numberOfStreams = 0
'''

JOB_SH = """#!/bin/bash
# one NanoAOD job: arguments <config> <comma-separated inputs> <output on /eos> <max events> <threads>
echo "host: $(hostname)  os: $(cat /etc/redhat-release)  start: $(date)"
source /cvmfs/cms.cern.ch/cmsset_default.sh
cd {cmssw}/src && eval $(scramv1 runtime -sh) && cd - > /dev/null || exit 2
export FW_INPUTS="$2" FW_OUTPUT=nano.root FW_MAXEVENTS="$4" FW_NTHREADS="$5"
cmsRun "$(basename $1)" > cmsRun.log 2>&1
rc=$?
if [ $rc -ne 0 ] || [ ! -s nano.root ]; then
  echo "cmsRun failed (exit code $rc); last 60 lines of cmsRun.log:"; tail -60 cmsRun.log; exit 1
fi
# copy to <output>.part and rename when complete: a killed copy never looks like a finished output
xrdcp -f --nopbar nano.root {eos}"$3".part && xrdfs {eos_host} mv "$3".part "$3" || exit 3
rm -f nano.root
echo "end: $(date)"
"""

SUB = """universe                = vanilla
executable              = {job_sh}
arguments               = $(cfg) $(inputs) $(output) $(nevents) {threads}
transfer_input_files    = $(cfg)
output                  = {logs}/$(ClusterId).$(ProcId).out
error                   = {logs}/$(ClusterId).$(ProcId).err
log                     = {logs}/$(ClusterId).log
should_transfer_files   = YES
when_to_transfer_output = ON_EXIT
transfer_output_files   = ""
use_x509userproxy       = true
x509userproxy           = {proxy}
request_cpus            = {threads}
+JobFlavour             = "{flavour}"
max_retries             = {retries}
success_exit_code       = 0
MY.WantOS               = "el8"
queue cfg, inputs, output, nevents from {jobs}
"""


def load_variant(name):
    """The repository's produce_nanoaod*.py module of this variant (gives cms_driver and add_extra)."""
    sys.path.insert(0, common.REPO_DIR)
    return importlib.import_module(VARIANTS[name])


def driver_command(mod, era_cfg, cfg_path):
    """cmsDriver command of the variant with GlobalTag / era of this era and our config file name."""
    cmd = list(mod.cms_driver(["file:placeholder.root"], -1))
    replace = {"--conditions": era_cfg["conditions"], "--era": era_cfg["era"], "--python_filename": CFG_NAME,
               "--fileout": "file:nano.root"}
    for flag, value in replace.items():
        if flag in cmd:
            cmd[cmd.index(flag) + 1] = value
        else:
            cmd += [flag, value]
    if "--no_exec" not in cmd:
        cmd.append("--no_exec")
    return cmd


def make_cfg(args, mod, era, era_cfg, is_signal):
    """Write (once) the cmsRun config for this variant / era / sample type; returns its path."""
    d = os.path.abspath(os.path.join(args.work_dir, "cfg", f"{args.variant}_{era}_{'sig' if is_signal else 'bkg'}"))
    cfg = os.path.join(d, CFG_NAME)
    if os.path.exists(cfg) and not args.remake_cfg:
        return cfg
    cmd = driver_command(mod, era_cfg, cfg)
    print("  $", " ".join(cmd), f"   (in {d})")
    if args.dry_run:
        return cfg
    if not shutil.which("cmsDriver.py"):
        sys.exit("cmsDriver.py not found: do cmsenv in a CMSSW >= 16_0_9 area first")
    os.makedirs(d, exist_ok=True)
    if os.path.exists(cfg):
        os.remove(cfg)
    subprocess.run(cmd, cwd=d, check=True, stdout=subprocess.DEVNULL)
    mod.add_extra(cfg, gen_vertex=is_signal)                 # DispMuon, relaxed mediumId, EXO SV (+ GenPart vertex)
    with open(cfg, "a") as f:
        f.write(RUNTIME_CFG)
    print(f"  config: {cfg}")
    return cfg


def plan_jobs(meta, args, fw):
    """[(inputs [LFN,...], output path, max events)] for one sample / era."""
    variant_dir = args.variant + ("_test" if args.test else "")      # test outputs never count as finished files
    out_dir = os.path.join(args.out_base.rstrip("/"), variant_dir, meta["era"], meta["sample"])
    cache = os.path.join(args.work_dir, "filelists")               # DAS file lists, asked once per dataset
    files = [f for ds in meta["datasets"] for f in common.das_file_list(ds["name"], cache, args.refresh_filelists)]
    if args.test:
        files = files[:1]
    elif args.max_files and args.max_files > 0:
        files = files[:args.max_files]
    jobs, used = [], set()
    for group in common.chunks(files, args.files_per_job):
        base = os.path.basename(group[0])[:-5]
        if base in used:                     # same file name in two datasets of the sample (e.g. an extension)
            base += "_" + hashlib.md5(group[0].encode()).hexdigest()[:8]
        used.add(base)
        name = f"{base}_NanoAOD.root" if len(group) == 1 else f"{base}_plus{len(group) - 1}_NanoAOD.root"
        jobs.append((group, os.path.join(out_dir, name), 200 if args.test else args.max_events))
    return jobs


def status(metas, args, fw):
    print(f"{'sample':28s} {'era':7s} {'jobs':>6s} {'done':>6s} {'missing':>8s}")
    for m in metas:
        jobs = plan_jobs(m, args, fw)
        done = sum(os.path.exists(o) for _, o, _ in jobs)
        print(f"{m['sample']:28s} {m['era']:7s} {len(jobs):6d} {done:6d} {len(jobs) - done:8d}")


def run_local(todo, args, fw):
    """Run the jobs here, --workers cmsRun at the same time (each with --threads threads)."""
    xin = fw["settings"]["xrootd_in"]

    def one(job):
        cfg, inputs, out, nev = job
        variant, era, sample = out.split("/")[-4:-1]                # unique work area per output file
        work = os.path.abspath(os.path.join(args.work_dir, "local", variant, era, sample, os.path.basename(out)[:-5]))
        os.makedirs(work, exist_ok=True)
        env = dict(os.environ, FW_INPUTS=",".join(xin + l for l in inputs), FW_OUTPUT="nano.root",
                   FW_MAXEVENTS=str(nev), FW_NTHREADS=str(args.threads))
        t0 = time.time()
        with open(os.path.join(work, "cmsRun.log"), "w") as log:
            rc = subprocess.run(["cmsRun", cfg], cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
        tmp = os.path.join(work, "nano.root")
        if rc != 0 or not os.path.exists(tmp):
            return out, False, f"cmsRun exit code {rc}, see {work}/cmsRun.log"
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shutil.copy(tmp, out + ".part")                     # copy, then rename: never a half-written output
        os.replace(out + ".part", out)
        os.remove(tmp)
        return out, True, f"{time.time() - t0:.0f} s"

    ok = bad = 0
    with ThreadPoolExecutor(max(1, args.workers)) as pool:
        futures = [pool.submit(one, j) for j in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            out, good, msg = fut.result()
            ok, bad = ok + good, bad + (not good)
            print(f"  [{i}/{len(todo)}] {'done' if good else 'FAILED'}: {out}  ({msg})")
    print(f"\nlocal: done {ok}, failed {bad}")


def submit_condor(todo_by_sample, args, fw):
    cmssw = os.path.abspath(args.cmssw_dir or os.environ.get("CMSSW_BASE", ""))
    if not os.path.isdir(cmssw) and not args.dry_run:
        sys.exit("CMSSW area unknown: do cmsenv first, or give --cmssw-dir")
    proxy = common.find_proxy(args.proxy) if not args.dry_run else "<proxy>"
    eos = fw["settings"]["eos_xrootd"]
    xin = fw["settings"]["xrootd_in"]
    sub_dir = os.path.abspath(os.path.join(args.work_dir, "condor"))
    logs = os.path.join(sub_dir, "logs")
    os.makedirs(logs, exist_ok=True)
    job_sh = os.path.join(sub_dir, "job.sh")
    with open(job_sh, "w") as f:
        f.write(JOB_SH.format(cmssw=cmssw, eos=eos, eos_host=eos.rstrip("/")))
    os.chmod(job_sh, 0o755)

    subs = []
    for key, jobs in todo_by_sample.items():
        jobs_txt = os.path.join(sub_dir, f"{key}.jobs")
        with open(jobs_txt, "w") as f:
            for cfg, inputs, out, nev in jobs:
                f.write(f"{cfg} {','.join(xin + l for l in inputs)} {out} {nev}\n")
        sub = os.path.join(sub_dir, f"{key}.sub")
        with open(sub, "w") as f:
            f.write(SUB.format(job_sh=job_sh, logs=logs, proxy=proxy, threads=args.threads, flavour=args.job_flavour,
                               retries=args.max_retries, jobs=jobs_txt))
        if not args.dry_run:
            for _, _, out, _ in jobs:                          # output directories must exist before xrdcp
                os.makedirs(os.path.dirname(out), exist_ok=True)
        subs.append((sub, len(jobs)))

    exe = shutil.which("condor_submit")
    print(f"\n{len(subs)} submit file(s) in {sub_dir}")
    for sub, n in subs:
        if args.dry_run or args.no_submit or not exe:
            print(f"  condor_submit {sub}      # {n} job(s)")
        else:
            subprocess.run([exe, sub], check=True)
    if subs and not exe and not (args.dry_run or args.no_submit):
        print("condor_submit not found here (inside cmssw-el8?): leave the container and run the lines above")
    print(f"logs: {logs}      progress: python3 scripts/produce_nano.py --status")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--metadata", default=common.metadata_file("2024"), help="metadata JSON of step 1")
    ap.add_argument("--fw-config", default=None, help="default: config/fw.yaml")
    ap.add_argument("--only", nargs="*", default=None, help="only samples whose name contains one of these")
    ap.add_argument("--eras", nargs="*", default=None)
    ap.add_argument("--variant", choices=sorted(VARIANTS), default="base")
    ap.add_argument("--out-base", default=None, help="default: settings.nano_out_base of fw.yaml")
    ap.add_argument("--work-dir", default="work_nano", help="configs, local work areas, condor files and logs")
    ap.add_argument("--files-per-job", type=int, default=1)
    ap.add_argument("--max-files", type=int, default=-1, help="at most this many input files per sample (-1 = all)")
    ap.add_argument("--max-events", type=int, default=-1, help="events per job (-1 = all)")
    ap.add_argument("--threads", type=int, default=4, help="cmsRun threads per job")
    ap.add_argument("--test", action="store_true", help="first file of each sample, 200 events")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--local", action="store_true", help="run here")
    mode.add_argument("--condor", action="store_true", help="submit to HTCondor")
    mode.add_argument("--status", action="store_true", help="only count done / missing outputs")
    ap.add_argument("--workers", type=int, default=2, help="with --local: cmsRun processes at the same time")
    ap.add_argument("--no-submit", action="store_true", help="with --condor: write the .sub files, do not submit")
    ap.add_argument("--job-flavour", default="workday",
                    help="espresso 20m, microcentury 1h, longlunch 2h, workday 8h, tomorrow 1d")
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--cmssw-dir", default=None, help="CMSSW area for the jobs (default: $CMSSW_BASE)")
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--refresh-filelists", action="store_true",
                    help="ask DAS again for the file lists (default: lists cached in <work-dir>/filelists)")
    ap.add_argument("--remake-cfg", action="store_true", help="rewrite the cmsRun configs")
    ap.add_argument("--dry-run", action="store_true", help="print what would be done")
    args = ap.parse_args()

    fw = common.load_fw_config(args.fw_config)
    args.out_base = args.out_base or fw["settings"]["nano_out_base"]
    metas = common.read_metadata(args.metadata, args.only, args.eras)
    if args.status:
        status(metas, args, fw)
        return
    if not (args.local or args.condor):
        sys.exit("choose --local, --condor or --status")

    mod = load_variant(args.variant)
    todo_by_sample, n_done = {}, 0
    for m in metas:
        if m["era"] not in fw["eras"]:
            sys.exit(f"era {m['era']} of {m['sample']} not in fw.yaml")
        cfg = make_cfg(args, mod, m["era"], fw["eras"][m["era"]], m.get("is_signal", False))
        jobs = []
        for inputs, out, nev in plan_jobs(m, args, fw):
            if os.path.exists(out):
                n_done += 1
                continue
            jobs.append((cfg, inputs, out, nev))
        print(f"{m['sample']:28s} {m['era']:7s} {len(jobs)} job(s) to run")
        if jobs:
            todo_by_sample[f"{m['sample']}__{m['era']}__{args.variant}"] = jobs
    n_todo = sum(len(j) for j in todo_by_sample.values())
    print(f"{n_todo} job(s) to run, {n_done} output(s) already done")
    if not n_todo or args.dry_run:
        return
    if args.local:
        run_local([j for jobs in todo_by_sample.values() for j in jobs], args, fw)
    else:
        submit_condor(todo_by_sample, args, fw)


if __name__ == "__main__":
    main()
