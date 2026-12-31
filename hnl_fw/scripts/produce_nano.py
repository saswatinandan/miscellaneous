#!/usr/bin/env python3
"""
STEP 2: MiniAOD -> NanoAOD with the displaced-muon ID and the EXO displaced SV tables, for every sample in the
metadata (step 1). The NanoAOD content is taken from the repository's produce_nanoaod.py (same cmsDriver
options and the same EXTRA_CFG: relaxed mediumId, DispMuon table, EXO SV tables, GenPart vertex for signal);
only the GlobalTag / era are replaced by the values of config/fw.yaml for each era.

--condor: each job sets up CMSSW itself on the worker node (scram project <release>), makes the config there with
cmsDriver + EXTRA_CFG of produce_nanoaod.py, runs cmsRun and copies the output to EOS; the release is
eras.<era>.cmssw of fw.yaml, so no CMSSW area / cmsenv is needed to submit.
--local: one config per (era, signal/background) is made here with the cmsenv of this shell.
Input files, output file, events and threads are given to the config at run time (environment variables).
Output:  <nano_out_base>/<nano_out_layout>/<input file name>  (default layout "{sample}": the same
file name as the MiniAOD, e.g. .../NanoAOD/ZZto4L/0021fe87-5dde-4f84-9bc3-e4bf18c20e97.root)

Run on lxplus with a grid proxy (--local also needs cmsenv in a CMSSW >= 16_0_9 area, el8):
    python3 scripts/produce_nano.py --status                                  # done / missing per sample
    python3 scripts/produce_nano.py --local --test --only TTto2L2Nu             # 1 file, 200 events, here
    python3 scripts/produce_nano.py --local --workers 4 --only DYto2L          # 4 cmsRun at a time, here
    python3 scripts/produce_nano.py --condor                                  # one job per file, all samples
    python3 scripts/produce_nano.py --condor --no-submit                      # only write the submit files
    python3 scripts/produce_nano.py --condor --files-per-job 3 --max-events 50000
    python3 scripts/produce_nano.py --condor --signal                         # only signal (EOS), all masses
    python3 scripts/produce_nano.py --condor --mass 3 5                       # only signal with M = 3 and 5 GeV
    python3 scripts/produce_nano.py --condor --bkg                            # only background
    python3 scripts/produce_nano.py --condor --bkg --mass 3                   # background + signal M = 3 GeV
Re-running the same command only redoes outputs that do not exist yet (failed or missing jobs).
condor_submit is not available inside cmssw-el8: there use --no-submit, leave the container and submit the
printed .sub files.
"""
import argparse
import hashlib
import importlib
import os
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import common, condor  # noqa: E402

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

# Condor job (one per line of the .jobs file). As in the private MC production scripts, the job sets up
# CMSSW itself on the worker node (scram project), makes the config there with cmsDriver (command of
# produce_nanoaod.py), adds EXTRA_CFG (produce_nanoaod.add_extra) and the run-time block, runs cmsRun and
# copies the output to EOS. Arguments: <comma-separated inputs> <output on /eos> <max events> <threads>
JOB_SH = """#!/bin/bash
set -e
echo "host: $(hostname)  os: $(cat /etc/redhat-release)  start: $(date)"
source /cvmfs/cms.cern.ch/cmsset_default.sh
# SCRAM_ARCH of the release for this OS (el8), taken from cvmfs
export SCRAM_ARCH=$(scram list -c {release} | awk '{{print $3}}' | grep -o 'el8_amd64_gcc[0-9]*' | head -1)
[ -n "$SCRAM_ARCH" ] || {{ echo "{release} not found for el8 on cvmfs"; exit 2; }}
scram project CMSSW {release}
cd {release}/src
eval `scram runtime -sh`
cd ../..

# cmsRun config, made here on the worker node
{cmsdriver}
python3 -c "import sys; sys.path.insert(0, '.'); import produce_nanoaod as p; p.add_extra('{cfg}', gen_vertex={gen_vertex})"
cat runtime_cfg.py >> {cfg}

export FW_INPUTS="$1" FW_OUTPUT=nano.root FW_MAXEVENTS="$3" FW_NTHREADS="$4"
rc=0; cmsRun {cfg} > cmsRun.log 2>&1 || rc=$?
if [ $rc -ne 0 ] || [ ! -s nano.root ]; then         # the exit code is read by fw/condor.py to choose the fix
  echo "last 60 lines of cmsRun.log:"; tail -60 cmsRun.log; echo "cmsRun exit code $rc"; exit 1
fi
# copy to <output>.part and rename when complete: a killed copy never looks like a finished output
xrdfs {eos_host} mkdir -p "$(dirname "$2")"
xrdcp -f --nopbar nano.root {eos}"$2".part
xrdfs {eos_host} mv "$2".part "$2"
rm -f nano.root
echo "end: $(date)"
"""

SUB = """universe                = vanilla
executable              = {job_sh}
arguments               = $(inputs) $(output) $(nevents) {threads}
transfer_input_files    = {producer}, {runtime_cfg}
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
queue inputs, output, nevents from {jobs}
"""

def load_producer():
    """The repository's produce_nanoaod.py (gives cms_driver and add_extra)."""
    sys.path.insert(0, common.REPO_DIR)
    return importlib.import_module("produce_nanoaod")


def driver_command(mod, era_cfg, cfg_path):
    """cmsDriver command of produce_nanoaod.py with GlobalTag / era of this era and our config file name."""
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
    """Write (once) the cmsRun config for this era / sample type; returns its path."""
    d = os.path.abspath(os.path.join(args.work_dir, "cfg", f"{era}_{'sig' if is_signal else 'bkg'}"))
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
    out_dir = common.nano_dir(fw, args.out_base, meta["sample"], meta["era"], args.test)
    files = common.sample_file_list(meta, os.path.join(args.work_dir, "filelists.json"), args.refresh_filelists)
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
        name = f"{base}.root" if len(group) == 1 else f"{base}_plus{len(group) - 1}.root"   # same name as the input
        jobs.append((group, os.path.join(out_dir, name), 200 if args.test else args.max_events))
    return jobs


def status(metas, args, fw):
    print(f"{'sample':40s} {'era':7s} {'jobs':>6s} {'done':>6s} {'missing':>8s}")
    for m in metas:
        jobs = plan_jobs(m, args, fw)
        done = sum(os.path.exists(o) for _, o, _ in jobs)
        print(f"{m['sample']:40s} {m['era']:7s} {len(jobs):6d} {done:6d} {len(jobs) - done:8d}")


def run_local(todo, args, fw):
    """Run the jobs here, --workers cmsRun at the same time (each with --threads threads)."""
    def one(job):
        cfg, inputs, out, nev = job
        rel = os.path.relpath(out, args.out_base)[:-5]              # unique work area per output file
        work = os.path.abspath(os.path.join(args.work_dir, "local", rel))
        os.makedirs(work, exist_ok=True)
        env = dict(os.environ, FW_INPUTS=",".join(common.input_url(l, fw) for l in inputs), FW_OUTPUT="nano.root",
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


def job_release(fw, era):
    """CMSSW release the condor jobs set up on the worker node: eras.<era>.cmssw of fw.yaml."""
    release = fw["eras"][era].get("cmssw")
    if not release:
        sys.exit(f"set eras.{era}.cmssw (e.g. CMSSW_16_0_9) in fw.yaml: the condor jobs set up that release")
    return release


def submit_condor(todo_by_sample, args, fw, mod):
    proxy = common.find_proxy(args.proxy) if not args.dry_run else "<proxy>"
    eos = fw["settings"]["eos_xrootd"]
    sub_dir = os.path.abspath(os.path.join(args.work_dir, "condor"))
    logs = os.path.join(sub_dir, "logs")
    os.makedirs(logs, exist_ok=True)
    runtime_cfg = os.path.join(sub_dir, "runtime_cfg.py")            # appended to the config on the worker node
    with open(runtime_cfg, "w") as f:
        f.write(RUNTIME_CFG)
    producer = os.path.join(common.REPO_DIR, "produce_nanoaod.py")   # gives add_extra (EXTRA_CFG) on the worker node

    job_scripts, subs = {}, []
    for key, (m, jobs) in todo_by_sample.items():
        era, sig = m["era"], bool(m.get("is_signal", False))
        if (era, sig) not in job_scripts:                            # one job script per era and sample type
            release = job_release(fw, era)
            job_sh = os.path.join(sub_dir, f"job_{era}_{'sig' if sig else 'bkg'}.sh")
            with open(job_sh, "w") as f:
                f.write(JOB_SH.format(release=release, cfg=CFG_NAME, gen_vertex=sig,
                                      cmsdriver=shlex.join(driver_command(mod, fw["eras"][era], CFG_NAME)),
                                      eos=eos, eos_host=eos.rstrip("/")))
            os.chmod(job_sh, 0o755)
            job_scripts[(era, sig)] = job_sh
            print(f"  job script {job_sh}: sets up {release} and makes the config on the worker node")
        jobs_txt = os.path.join(sub_dir, f"{key}.jobs")
        with open(jobs_txt, "w") as f:
            for _, inputs, out, nev in jobs:
                f.write(f"{','.join(common.input_url(l, fw) for l in inputs)} {out} {nev}\n")
        sub = os.path.join(sub_dir, f"{key}.sub")
        with open(sub, "w") as f:
            f.write(SUB.format(job_sh=job_scripts[(era, sig)], producer=producer, runtime_cfg=runtime_cfg, logs=logs,
                               proxy=proxy, threads=args.threads, flavour=args.job_flavour,
                               retries=args.max_retries, jobs=jobs_txt))
        subs.append((sub, len(jobs)))

    exe = shutil.which("condor_submit")
    print(f"\n{len(subs)} submit file(s) in {sub_dir}")
    for sub, n in subs:
        if args.dry_run or args.no_submit or not exe:
            print(f"  condor_submit {sub}      # {n} job(s)")
        else:                                   # records the cluster in <sub>.state.json for condor_check.py
            condor.submit(sub, output_col=2)
    if subs and not exe and not (args.dry_run or args.no_submit):
        print("condor_submit not found here (inside cmssw-el8?): leave the container and run the lines above")
    if subs and (args.dry_run or args.no_submit or not exe):
        print("after condor_submit by hand, record the cluster:  python3 scripts/condor_check.py <sub> --cluster <ID>")
    print(f"logs: {logs}      progress: python3 scripts/produce_nano.py --status")
    print(f"failed jobs (why, and resubmit with more memory / time):  python3 scripts/condor_check.py "
          f"{sub_dir}/*.sub --resubmit")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--era", default="2024")
    ap.add_argument("--channel", default="mumu", choices=common.CHANNELS, help="emu = e mu and mu e")
    ap.add_argument("--metadata", nargs="+", default=None,
                    help="metadata JSON(s) of step 1 (default: metadata/<era>/<channel>/bkg.json and signal.json)")
    ap.add_argument("--fw-config", default=None, help="default: config/fw.yaml")
    ap.add_argument("--only", nargs="*", default=None, help="only samples whose name contains one of these")
    ap.add_argument("--signal", action="store_true", help="only the signal samples (MiniAOD on EOS)")
    ap.add_argument("--bkg", action="store_true",
                    help="the background samples (DAS); alone: only background, with --signal / --mass: both")
    ap.add_argument("--mass", type=float, nargs="*", default=None,
                    help="only signal samples with these HNL masses in GeV, e.g. --mass 3 5 8 (default: all masses)")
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
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--refresh-filelists", action="store_true",
                    help="ask DAS again for the file lists (default: kept in <work-dir>/filelists.json)")
    ap.add_argument("--remake-cfg", action="store_true", help="rewrite the cmsRun configs")
    ap.add_argument("--dry-run", action="store_true", help="print what would be done")
    args = ap.parse_args()

    fw = common.load_fw_config(args.fw_config)
    args.out_base = args.out_base or fw["settings"]["nano_out_base"]
    kind = common.sample_kind(args.signal, args.bkg, args.mass)   # nothing given = signal + background
    common.check_era_channel(fw, args.era, args.channel)
    args.metadata = args.metadata or common.metadata_files(args.era, args.channel)
    metas = common.read_metadata(args.metadata, args.only, [args.era], args.mass, kind)
    if args.status:
        status(metas, args, fw)
        return
    if not (args.local or args.condor):
        sys.exit("choose --local, --condor or --status")

    mod = load_producer()
    todo_by_sample, n_done = {}, 0
    for m in metas:
        if m["era"] not in fw["eras"]:
            sys.exit(f"era {m['era']} of {m['sample']} not in fw.yaml")
        # --local: config made here with the cmsenv of this shell; --condor: made inside each job
        cfg = make_cfg(args, mod, m["era"], fw["eras"][m["era"]], m.get("is_signal", False)) if args.local else None
        jobs = []
        for inputs, out, nev in plan_jobs(m, args, fw):
            if os.path.exists(out):
                n_done += 1
                continue
            jobs.append((cfg, inputs, out, nev))
        print(f"{m['sample']:40s} {m['era']:7s} {len(jobs)} job(s) to run")
        if jobs:
            todo_by_sample[f"{m['sample']}__{m['era']}"] = (m, jobs)
    n_todo = sum(len(jobs) for _, jobs in todo_by_sample.values())
    print(f"{n_todo} job(s) to run, {n_done} output(s) already done")
    if not n_todo or args.dry_run:
        return
    if args.local:
        run_local([j for _, jobs in todo_by_sample.values() for j in jobs], args, fw)
    else:
        submit_condor(todo_by_sample, args, fw, mod)


if __name__ == "__main__":
    main()
