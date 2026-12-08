#!/usr/bin/env python3
"""
VARIANT of produce_nanoaod.py: identical, plus
  * a new table DispMuon from slimmedDisplacedMuons (pat::Muon built from the DSA tracks; has timing,
    isGlobal/isTracker flags and isolation -- what AN-2023/128 uses in Run 3), and
  * Muon_isStandalone in the standard Muon table,
written with the tag NanoAODDisp (instead of NanoAOD), so the existing NanoAOD files are not touched.
The DSAMuon table is kept, to cross-check DispMuon against it (check_dispmuon.ipynb).

For every sample directory in IN_BASE (Results/MiniAOD/NLO/...) take ONE MiniAOD file, make the NanoAOD
config with cmsDriver.py (your options), run it with cmsRun and put the result in the NanoAOD tree:

  .../Results/MiniAOD/NLO/<sample>_MiniAODv6/<file>.root
  .../Results/NanoAOD/NLO/<sample>_NanoAOD/<file with MiniAODv6 replaced by NanoAOD>.root

Run it from a shell where cmsenv has been done (CMSSW 15_0_x, el8), so that cmsDriver.py and cmsRun exist.
    python3 produce_nanoaod_disp.py --first 1 --dry-run     # only print the commands for the first sample
    python3 produce_nanoaod_disp.py --first 1               # run one sample as a test
    python3 produce_nanoaod_disp.py                         # all samples (a sample that already has its output is skipped)
    python3 produce_nanoaod_disp.py --sig-max-events 5000   # at most 5000 events per signal sample

Background (input taken from DAS, read with xrootd; needs a grid proxy: voms-proxy-init -voms cms -rfc -valid 192:00):
    python3 produce_nanoaod_disp.py --das /WtoMuNu-2Jets_TuneCP5_13p6TeV_amcatnloFXFX-pythia8/RunIII2024Summer24MiniAODv6-150X_mcRun3_2024_realistic_v2-v3/MINIAODSIM --das-files 5
    python3 produce_nanoaod_disp.py --bkg --das-files 5 --max-events 20000     # all datasets in bkg_datasets.txt
    python3 produce_nanoaod_disp.py --bkg --only QCD                          # only datasets whose name contains QCD
    python3 produce_nanoaod_disp.py --bkg --events-per-dataset 100000         # 100k events per dataset, fewest files
    python3 produce_nanoaod_disp.py --das-list my_list.txt                    # another list
  On HTCondor (one job per file, one cluster per dataset; outputs that already exist are not resubmitted):
    python3 produce_nanoaod_disp.py --bkg --condor --das-files 20 --bkg-max-events -1
    python3 produce_nanoaod_disp.py --bkg --condor --no-submit   # only write condor_bkg_disp/*.sub, submit them yourself
  One cmsRun per MiniAOD file; output in BKG_OUT_BASE/<primary dataset>_NanoAOD/<file>_NanoAOD.root.
  A NANOAODSIM name is accepted: its MiniAOD parent dataset is taken from DAS automatically.
Only the standard library is needed.
"""
import argparse
import glob
import os
import re
import shutil
import subprocess
import sys

IN_BASE = "/eos/cms/store/group/phys_exotica/HNL/Run3/Results/MiniAOD/NLO"
SAMPLE_GLOB = "M-HeavyNeutrino_lljj_M*_V*_mu_NLO_Run3Summer24-150X_MiniAODv6"
NANO_TAG = "NanoAODDisp"      # what replaces "MiniAODv6" in the directory and file names
TMP_OUT = "nano.root"         # temporary output in the work directory; copied to EOS when cmsRun has finished
CFG = "nano_cfg.py"
BKG_OUT_BASE = "/eos/cms/store/group/phys_exotica/HNL/Run3/Results/NanoAOD/Bkg"
XROOTD = "root://cms-xrd-global.cern.ch/"   # redirector used to read DAS files
EOS_XROOTD = "root://eoscms.cern.ch/"       # used by batch jobs to write the output to /eos/cms/...
BKG_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bkg_datasets.txt")  # used by --bkg

# Appended to nano_cfg.py after cmsDriver.py has written it (before cmsRun):
#  1) Muon_mediumId = Medium ID WITHOUT the valid-hit-fraction (> 0.8) and global chi2/ndof (< 3) cuts
#     (isMediumMuon in DataFormats/MuonReco/src/MuonSelectors.cc minus those two; it never had dxy/dz cuts)
#  2) new table DSAMuon from the displacedStandAloneMuons collection (present in the Run 3 MiniAOD)
#  3) (disabled for now) new table CaloJet from slimmedCaloJets (calorimeter-only AK4 jets)
#  4) GenPart_vx/vy/vz: production vertex of the gen particles -- SIGNAL ONLY (GEN_VERTEX_CFG)
EXTRA_CFG = '''
# ---------------- added by produce_nanoaod.py ----------------
from PhysicsTools.NanoAOD.common_cff import Var

# 1) relaxed Medium ID, same branch name Muon_mediumId
process.muonTable.variables.mediumId = Var(
    "passed('CutBasedIdLoose') && ((isGlobalMuon() && combinedQuality().chi2LocalPosition < 12"
    " && combinedQuality().trkKink < 20 && segmentCompatibility() > 0.303) || segmentCompatibility() > 0.451)",
    bool, doc="RELAXED medium ID: no validFraction > 0.8, no global chi2 < 3")

# 2) displaced standalone muons
process.dsaMuonTable = cms.EDProducer("SimpleTrackFlatTableProducer",
    src = cms.InputTag("displacedStandAloneMuons"),
    cut = cms.string(""),
    name = cms.string("DSAMuon"),
    doc = cms.string("displaced standalone muon tracks"),
    singleton = cms.bool(False),
    extension = cms.bool(False),
    variables = cms.PSet(
        pt       = Var("pt", float, doc="pt"),
        ptErr    = Var("ptError", float, doc="pt error"),
        eta      = Var("eta", float, doc="eta"),
        phi      = Var("phi", float, doc="phi"),
        charge   = Var("charge", int, doc="charge"),
        dxy      = Var("dxy", float, doc="dxy w.r.t. (0,0,0)"),
        dz       = Var("dz", float, doc="dz w.r.t. (0,0,0)"),
        vx       = Var("vx", float, doc="reference point x"),
        vy       = Var("vy", float, doc="reference point y"),
        vz       = Var("vz", float, doc="reference point z"),
        chi2     = Var("chi2", float, doc="chi2"),
        ndof     = Var("ndof", float, doc="ndof"),
        normChi2 = Var("normalizedChi2", float, doc="chi2/ndof"),
        nValidMuonHits = Var("hitPattern().numberOfValidMuonHits()", int, doc="valid muon-chamber hits"),
        nValidDTHits   = Var("hitPattern().numberOfValidMuonDTHits()", int, doc="valid DT hits"),
        nValidCSCHits  = Var("hitPattern().numberOfValidMuonCSCHits()", int, doc="valid CSC hits"),
        nStations      = Var("hitPattern().muonStationsWithValidHits()", int, doc="muon stations with valid hits"),
    ),
)
process.dsaMuonTask = cms.Task(process.dsaMuonTable)
process.schedule.associate(process.dsaMuonTask)

# 3) calo jets (calorimeter towers only, no tracks) -- DISABLED for now: remove the "# " at the start of the lines below to switch it on again
# process.caloJetTable = cms.EDProducer("SimpleCandidateFlatTableProducer",
#     src = cms.InputTag("slimmedCaloJets"),
#     cut = cms.string("pt > 15"),
#     name = cms.string("CaloJet"),
#     doc = cms.string("AK4 calo jets (calorimeter towers only, no tracks)"),
#     singleton = cms.bool(False),
#     extension = cms.bool(False),
#     lazyEval = cms.untracked.bool(True),
#     variables = cms.PSet(
#         pt      = Var("pt", float, doc="pt"),
#         eta     = Var("eta", float, doc="eta"),
#         phi     = Var("phi", float, doc="phi"),
#         mass    = Var("mass", float, doc="mass"),
#         emFrac  = Var("emEnergyFraction()", float, doc="electromagnetic energy fraction"),
#         hadFrac = Var("energyFractionHadronic()", float, doc="hadronic energy fraction"),
#         maxEEm  = Var("maxEInEmTowers()", float, doc="max energy in an EM tower"),
#         maxEHad = Var("maxEInHadTowers()", float, doc="max energy in a hadronic tower"),
#         n60     = Var("n60()", int, doc="number of towers with 60% of the energy"),
#         n90     = Var("n90()", int, doc="number of towers with 90% of the energy"),
#         area    = Var("towersArea()", float, doc="area of the towers"),
#     ),
# )
# for _v in process.caloJetTable.variables.parameterNames_():          # evaluate on the real CaloJet type
#     getattr(process.caloJetTable.variables, _v).lazyEval = cms.untracked.bool(True)
# process.caloJetTask = cms.Task(process.caloJetTable)
# process.schedule.associate(process.caloJetTask)

# 5) displaced muons as pat::Muon (slimmedDisplacedMuons): DSA-based muons merged with displaced tracker (dTK) and
#    displaced global (dGLB) muons. The dsa_* variables are the DSA track itself (outerTrack, embedded in MiniAOD);
#    pt/eta/phi are the muon's own (= tracker/global fit for dTK/dGLB). time = DT+CSC, rpcTime = RPC.
#    direction (MuonTime::direction is an enum): InsideOut if timeInOutErr <= timeOutInErr (and timeNdof >= 2)
from PhysicsTools.NanoAOD.simplePATMuonFlatTableProducer_cfi import simplePATMuonFlatTableProducer
_ot = lambda expr, default: f"?outerTrack().isNonnull()?outerTrack().{expr}:{default}"
process.dispMuonTable = simplePATMuonFlatTableProducer.clone(
    src = cms.InputTag("slimmedDisplacedMuons"),
    cut = cms.string(""),
    name = cms.string("DispMuon"),
    doc = cms.string("slimmedDisplacedMuons (DSA + displaced tracker/global muons, with timing)"),
    singleton = cms.bool(False),
    extension = cms.bool(False),
    variables = cms.PSet(
        pt       = Var("pt", float, doc="muon pt (tracker/global fit for dTK/dGLB)"),
        eta      = Var("eta", float, doc="muon eta"),
        phi      = Var("phi", float, doc="muon phi"),
        charge   = Var("charge", int, doc="muon charge"),
        isStandalone = Var("isStandAloneMuon()", bool, doc="has a DSA track"),
        isGlobal = Var("isGlobalMuon()", bool, doc="displaced global muon (dGLB)"),
        isTracker= Var("isTrackerMuon()", bool, doc="displaced tracker muon (dTK)"),
        dsa_pt     = Var(_ot("pt()", -1), float, doc="DSA track pt"),
        dsa_ptErr  = Var(_ot("ptError()", -1), float, doc="DSA track pt error"),
        dsa_eta    = Var(_ot("eta()", -99), float, doc="DSA track eta"),
        dsa_phi    = Var(_ot("phi()", -99), float, doc="DSA track phi"),
        dsa_charge = Var(_ot("charge()", 0), int, doc="DSA track charge"),
        dsa_dxy    = Var(_ot("dxy()", -999), float, doc="DSA track dxy w.r.t. (0,0,0)"),
        dsa_dz     = Var(_ot("dz()", -999), float, doc="DSA track dz w.r.t. (0,0,0)"),
        dsa_normChi2 = Var(_ot("normalizedChi2()", -1), float, doc="DSA track chi2/ndof"),
        dsa_nValidMuonHits = Var(_ot("hitPattern().numberOfValidMuonHits()", -1), int, doc="DSA valid muon hits"),
        dsa_nValidDTHits   = Var(_ot("hitPattern().numberOfValidMuonDTHits()", -1), int, doc="DSA valid DT hits"),
        dsa_nValidCSCHits  = Var(_ot("hitPattern().numberOfValidMuonCSCHits()", -1), int, doc="DSA valid CSC hits"),
        dsa_nStations      = Var(_ot("hitPattern().muonStationsWithValidHits()", -1), int, doc="DSA stations with valid hits"),
        inTime       = Var("passed('InTimeMuon')", bool, doc="in-time flag (MuonSelectors outOfTimeMuon)"),
        timeNdof     = Var("time().nDof", int, doc="DT+CSC hits used for the time (0 = no time)"),
        timeInOut    = Var("time().timeAtIpInOut", float, doc="DT+CSC time at IP, inside-out [ns]"),
        timeInOutErr = Var("time().timeAtIpInOutErr", float, doc="error [ns]"),
        timeOutIn    = Var("time().timeAtIpOutIn", float, doc="DT+CSC time at IP, outside-in [ns]"),
        timeOutInErr = Var("time().timeAtIpOutInErr", float, doc="error [ns]"),
        rpcTimeNdof  = Var("rpcTime().nDof", int, doc="RPC hits used (0 = no RPC time)"),
        rpcTimeInOut = Var("rpcTime().timeAtIpInOut", float, doc="RPC time at IP, inside-out [ns]"),
        rpcTimeInOutErr = Var("rpcTime().timeAtIpInOutErr", float, doc="error [ns]"),
        chIso03  = Var("pfIsolationR03().sumChargedHadronPt", float, doc="sum pt of charged hadrons, dR < 0.3 [GeV]"),
    ),
)
process.dispMuonTask = cms.Task(process.dispMuonTable)
process.schedule.associate(process.dispMuonTask)

# 6) standalone flag in the standard Muon table (the Muon selection itself is unchanged: STA-only muons need pt > 15)
process.muonTable.variables.isStandalone = Var("isStandAloneMuon()", bool, doc="muon is standalone muon")

# --------------------------------------------------------------
'''

# Signal only (needed for the HNL decay length / lifetime reweighting; not used for background):
GEN_VERTEX_CFG = '''
# 4) production vertex of gen particles (GenPart_vx/vy/vz); the HNL decay point = vertex of its daughters
process.genParticleTable.variables.vx = Var("vx", float, doc="gen particle production vertex x [cm]", precision=14)
process.genParticleTable.variables.vy = Var("vy", float, doc="gen particle production vertex y [cm]", precision=14)
process.genParticleTable.variables.vz = Var("vz", float, doc="gen particle production vertex z [cm]", precision=14)
'''


def add_extra(cfg_path, gen_vertex):
    """Append EXTRA_CFG (and, for signal, GEN_VERTEX_CFG) to the cmsDriver config (once)."""
    with open(cfg_path) as f:
        text = f.read()
    if "added by produce_nanoaod.py" in text:
        return
    with open(cfg_path, "a") as f:
        f.write(EXTRA_CFG + (GEN_VERTEX_CFG if gen_vertex else ""))
    print(f"  added relaxed mediumId + DSAMuon + DispMuon tables{' + GenPart vertex' if gen_vertex else ''} to {cfg_path}")


def to_nano(name):
    """Replace MiniAODv6 by NanoAOD in a directory or file name."""
    new = re.sub("MiniAODv6", NANO_TAG, name, flags=re.IGNORECASE)
    if new == name:                                   # the name has no MiniAODv6: add the tag instead
        new = name[:-5] + f"_{NANO_TAG}.root" if name.endswith(".root") else f"{name}_{NANO_TAG}"
    return new


def run(cmd, cwd, log_path=None, dry=False):
    print("  $", " ".join(cmd), f"   (in {cwd})")
    if dry:
        return
    if log_path:
        with open(log_path, "w") as log:
            subprocess.run(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, check=True)
    else:
        subprocess.run(cmd, cwd=cwd, check=True)


def mini_dataset(dataset):
    """Accept a NANOAODSIM name and return its MiniAOD parent dataset (asked from DAS; if that fails, built by
    replacing NanoAODvNN -> MiniAODv6 in the name). A MINIAODSIM name is returned unchanged."""
    if not dataset.endswith("/NANOAODSIM"):
        return dataset
    out = subprocess.run(["dasgoclient", "-query", f"parent dataset={dataset}"], capture_output=True, text=True)
    parents = [l.strip() for l in out.stdout.splitlines() if l.strip().endswith("/MINIAODSIM")]
    if out.returncode == 0 and len(parents) == 1:
        mini = parents[0]
    else:
        mini = re.sub(r"NanoAODv\d+", "MiniAODv6", dataset).replace("/NANOAODSIM", "/MINIAODSIM")
    print(f"  {dataset}\n   -> {mini}")
    return mini


def das_files(dataset, n):
    """First n files (LFN /store/...) of a dataset from DAS; n <= 0 means all."""
    out = subprocess.run(["dasgoclient", "-query", f"file dataset={dataset}"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"dasgoclient failed for {dataset}:\n{out.stderr.strip()}")
    lfns = sorted(l.strip() for l in out.stdout.splitlines() if l.strip().startswith("/store/"))
    return lfns if n <= 0 else lfns[:n]


def das_files_nevents(dataset):
    """All files of a dataset from DAS with their number of events: [(LFN, nevents), ...]"""
    out = subprocess.run(["dasgoclient", "-query", f"file dataset={dataset} | grep file.name, file.nevents"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"dasgoclient failed for {dataset}:\n{out.stderr.strip()}")
    files = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("/store/") and parts[1].isdigit():
            files.append((parts[0], int(parts[1])))
    return files


def file_plan(dataset, args):
    """Which files of a dataset to process and how many events from each: [(LFN, max_events), ...].
    --events-per-dataset N: the largest files first, as few as possible until N events (the last file is cut);
    otherwise: the first --das-files files, --bkg-max-events from each."""
    if args.events_per_dataset is None:
        return [(lfn, args.max_events) for lfn in das_files(dataset, args.das_files)]
    plan, total = [], 0
    for lfn, n in sorted(das_files_nevents(dataset), key=lambda x: (-x[1], x[0])):   # fixed order: reruns pick the same files
        if total >= args.events_per_dataset:
            break
        take = min(n, args.events_per_dataset - total)
        plan.append((lfn, -1 if take == n else take))                              # -1 = the whole file
        total += take
    print(f"  {args.events_per_dataset} events requested -> {len(plan)} file(s), {total} events")
    return plan


def cms_driver(in_files, n_events):
    """cmsDriver.py command for the NANO step; in_files are full names (file:/eos/... or root://...)."""
    return [
        "cmsDriver.py",
        "--eventcontent", "NANOAODSIM1",
        "--customise", "Configuration/DataProcessing/Utils.addMonitoring",
        "--datatier", "NANOAODSIM",
        "--conditions", "150X_mcRun3_2024_realistic_v2",
        "--step", "NANO",
        "--scenario", "pp",
        "--era", "Run3_2024",
        "--nThreads", "5",
        "--python_filename", CFG,
        "--fileout", f"file:{TMP_OUT}",
        "--filein", ",".join(in_files),
        "--number", str(n_events),
        "--no_exec",
        "--mc",
        "--customise_commands",
        "process.source.duplicateCheckMode = cms.untracked.string('noDuplicateCheck')",
    ]


def produce(driver, work, out_dir, final, args, gen_vertex=False):
    """cmsDriver -> add EXTRA_CFG -> cmsRun -> copy the output to final. Returns True if an output was made."""
    if not args.dry_run:
        os.makedirs(work, exist_ok=True)
    run(driver, work, dry=args.dry_run)                                          # writes nano_cfg.py
    if not args.dry_run:
        add_extra(os.path.join(work, CFG), gen_vertex)                           # relaxed mediumId + DSAMuon (+ GenPart vertex)
    if args.no_run or args.dry_run:
        if args.dry_run:
            run(["cmsRun", CFG], work, dry=True)
        return False
    run(["cmsRun", CFG], work, os.path.join(work, "cmsRun.log"))
    tmp = os.path.join(work, TMP_OUT)
    if getattr(args, "job_out", None):                                          # batch job: write to EOS with xrdcp
        # copy to <final>.part, rename only when the copy is complete: a job killed during the copy leaves only
        # a .part file, which the "output exists" check ignores, so the file is redone at the next submission
        run(["xrdcp", "-f", "--nopbar", tmp, EOS_XROOTD + final + ".part"], work)
        run(["xrdfs", EOS_XROOTD.rstrip("/"), "mv", final + ".part", final], work)
    else:
        os.makedirs(out_dir, exist_ok=True)
        shutil.copy(tmp, final + ".part")                                        # copy, then rename: no half-written file
        os.rename(final + ".part", final)
    os.remove(tmp)
    print("  done")
    return True


JOB_SH = """#!/bin/bash
# one background file: MiniAOD -> NanoAOD; arguments: <LFN> <output path on /eos> <max events, -1 = all>
set -e
echo "host: $(hostname)  os: $(cat /etc/redhat-release)  start: $(date)"
source /cvmfs/cms.cern.ch/cmsset_default.sh
cd {cmssw}/src && eval $(scramv1 runtime -sh) && cd - > /dev/null
python3 {script} --job-lfn "$1" --job-out "$2" --bkg-max-events "$3"
echo "end: $(date)"
"""

SUB = """universe              = vanilla
executable            = {job_sh}
arguments             = $(lfn) $(final) $(nevents)
output                = {logs}/$(ClusterId).$(ProcId).out
error                 = {logs}/$(ClusterId).$(ProcId).err
log                   = {logs}/$(ClusterId).log
should_transfer_files = YES
when_to_transfer_output = ON_EXIT
transfer_output_files = ""
use_x509userproxy     = true
x509userproxy         = {proxy}
request_cpus          = 5
+JobFlavour           = "{flavour}"
max_retries           = {retries}
success_exit_code     = 0
MY.WantOS             = "el8"
queue lfn, final, nevents from {jobs}
"""


def find_proxy(path):
    """Grid proxy to give to the jobs: --proxy, else $X509_USER_PROXY, else /tmp/x509up_u<uid>."""
    path = path or os.environ.get("X509_USER_PROXY") or f"/tmp/x509up_u{os.getuid()}"
    if not os.path.exists(path):
        sys.exit(f"no grid proxy at {path}: run  voms-proxy-init -voms cms -rfc -valid 192:00")
    return path


def submit_background(datasets, args):
    """Write one HTCondor cluster per dataset (one job per MiniAOD file) and submit it."""
    cmssw = args.cmssw_dir or os.environ.get("CMSSW_BASE")
    if cmssw:
        cmssw = os.path.abspath(cmssw)                                 # jobs run elsewhere: a relative path would break
    if not cmssw:
        sys.exit("CMSSW area unknown: do cmsenv first, or give --cmssw-dir")
    proxy = find_proxy(args.proxy)
    # the proxy is copied to ~/private (readable only by you); jobs read it from there
    private = os.path.expanduser("~/private")
    os.makedirs(private, exist_ok=True)
    proxy_copy = os.path.join(private, "x509up_produce_nanoaod")
    shutil.copy(proxy, proxy_copy)
    os.chmod(proxy_copy, 0o600)

    sub_dir = os.path.abspath(args.submit_dir)
    logs = os.path.join(sub_dir, "logs")
    os.makedirs(logs, exist_ok=True)
    job_sh = os.path.join(sub_dir, "job.sh")
    with open(job_sh, "w") as f:
        f.write(JOB_SH.format(cmssw=cmssw, script=os.path.abspath(__file__)))
    os.chmod(job_sh, 0o755)

    submit = shutil.which("condor_submit")
    to_submit = []
    for ds in datasets:
        ds = mini_dataset(ds)
        primary = ds.strip("/").split("/")[0]
        out_dir = os.path.join(args.bkg_out_base.rstrip("/"), f"{primary}_{NANO_TAG}")
        print(f"\n{ds}")
        try:
            plan = file_plan(ds, args)
        except RuntimeError as e:
            print(f"FAILED: {e}")
            continue
        jobs = []
        for lfn, nev in plan:
            final = os.path.join(out_dir, os.path.basename(lfn)[:-5] + f"_{NANO_TAG}.root")
            if os.path.exists(final):
                continue                                                  # already done
            jobs.append(f"{lfn} {final} {nev}")
        print(f"  {len(plan)} file(s), {len(jobs)} job(s) to submit -> {out_dir}")
        if not jobs:
            continue
        if not args.dry_run:
            os.makedirs(out_dir, exist_ok=True)
        jobs_txt = os.path.join(sub_dir, f"{primary}.jobs")
        sub = os.path.join(sub_dir, f"{primary}.sub")
        with open(jobs_txt, "w") as f:
            f.write("\n".join(jobs) + "\n")
        with open(sub, "w") as f:
            f.write(SUB.format(job_sh=job_sh, logs=logs, proxy=proxy_copy, flavour=args.job_flavour,
                               retries=args.max_retries, jobs=jobs_txt))
        to_submit.append(sub)

    print(f"\n{len(to_submit)} submit file(s) in {sub_dir}")
    for sub in to_submit:
        if args.dry_run or args.no_submit or not submit:
            print(f"  condor_submit {sub}")
        else:
            run([submit, sub], sub_dir)
    if to_submit and not submit and not (args.dry_run or args.no_submit):
        print("condor_submit not found here (inside cmssw-el8?): leave the container and run the lines above")
    print(f"check with: condor_q      logs in {logs}")


def run_job(args):
    """Inside a batch job: one LFN -> one output on EOS (work directory = the job's scratch area)."""
    final = args.job_out
    work = os.path.join(os.getcwd(), "work")
    try:
        produce(cms_driver([XROOTD + args.job_lfn], args.max_events), work, os.path.dirname(final), final, args)
    except (subprocess.CalledProcessError, OSError) as e:
        # the scratch area is not copied back: show the end of the cmsRun log in the job's .out file
        log = os.path.join(work, "cmsRun.log")
        if os.path.exists(log):
            with open(log) as f:
                print("---- last 40 lines of cmsRun.log ----\n" + "".join(f.readlines()[-40:]))
        sys.exit(f"FAILED: {e}")


def run_background(datasets, args):
    """One cmsRun per MiniAOD file, input read from DAS via xrootd."""
    done, skipped, failed = [], [], []
    for ds in datasets:
        ds = mini_dataset(ds)
        primary = ds.strip("/").split("/")[0]
        out_dir = os.path.join(args.bkg_out_base.rstrip("/"), f"{primary}_{NANO_TAG}")
        print(f"\n{ds}")
        try:
            plan = file_plan(ds, args)
        except RuntimeError as e:
            print(f"FAILED: {e}")
            failed.append(ds)
            continue
        print(f"  {len(plan)} file(s) -> {out_dir}")
        if not plan:
            print("  no file found in DAS (wrong name? check it on https://cmsweb.cern.ch/das)")
            failed.append(ds)
            continue
        for lfn, nev in plan:
            base = os.path.basename(lfn)
            final = os.path.join(out_dir, base[:-5] + f"_{NANO_TAG}.root")
            print(f"\n  input : {XROOTD}{lfn}   ({'all' if nev < 0 else nev} events)\n  output: {final}")
            if os.path.exists(final):
                print("  output exists, skipped")
                skipped.append(lfn)
                continue
            work = os.path.abspath(os.path.join(args.work_dir, primary, base[:-5]))
            try:
                if produce(cms_driver([XROOTD + lfn], nev), work, out_dir, final, args):
                    done.append(lfn)
            except (subprocess.CalledProcessError, OSError) as e:
                print(f"  FAILED: {e}  (see {work}/cmsRun.log)")
                failed.append(lfn)
    print(f"\nbackground: done {len(done)}, skipped {len(skipped)}, failed {len(failed)}")
    for f in failed:
        print("  failed:", f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in-base", default=IN_BASE)
    ap.add_argument("--work-dir", default="nano_work_disp", help="cfg files, logs and temporary outputs")
    ap.add_argument("--first", type=int, default=None, help="only the first N samples (for a test)")
    ap.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    ap.add_argument("--no-run", action="store_true", help="only write the cfg files, do not run cmsRun")
    ap.add_argument("--das", action="append", default=[], metavar="DATASET",
                    help="background dataset from DAS (MINIAODSIM, or NANOAODSIM which is converted); can be repeated")
    ap.add_argument("--bkg", action="store_true", help=f"run all background datasets in {os.path.basename(BKG_LIST)}")
    ap.add_argument("--das-list", default=None, help="text file with one DAS dataset per line (# = comment)")
    ap.add_argument("--only", default=None, help="keep only datasets whose name contains this text (e.g. QCD, TTto, Wto)")
    ap.add_argument("--das-files", type=int, default=5, help="files per background dataset (-1 = all)")
    ap.add_argument("--max-events", "--bkg-max-events", dest="max_events", type=int, default=-1,
                    help="events per background file (-1 = all)")
    ap.add_argument("--events-per-dataset", type=int, default=None,
                    help="background: N events per dataset from as few files as possible (largest files first); "
                         "replaces --das-files and --bkg-max-events")
    ap.add_argument("--sig-max-events", type=int, default=-1,
                    help="events per signal sample, over its input files together (-1 = all)")
    ap.add_argument("--bkg-out-base", default=BKG_OUT_BASE, help="output base for background")
    ap.add_argument("--condor", action="store_true", help="background: submit one HTCondor job per file instead of running here")
    ap.add_argument("--no-submit", action="store_true", help="with --condor: only write the submit files")
    ap.add_argument("--submit-dir", default="condor_bkg_disp", help="with --condor: submit files, job list and logs")
    ap.add_argument("--job-flavour", default="workday",
                    help="with --condor: espresso 20m, microcentury 1h, longlunch 2h, workday 8h, tomorrow 1d")
    ap.add_argument("--max-retries", type=int, default=5,
                    help="with --condor: rerun a job that ends with a non-zero exit code up to this many times")
    ap.add_argument("--cmssw-dir", default=None, help="with --condor: CMSSW area (default: $CMSSW_BASE)")
    ap.add_argument("--proxy", default=None, help="with --condor: grid proxy file (default: $X509_USER_PROXY or /tmp/x509up_u<uid>)")
    ap.add_argument("--job-lfn", help=argparse.SUPPRESS)       # used inside a batch job
    ap.add_argument("--job-out", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.job_lfn:                                      # running inside a batch job
        run_job(args)
        return

    datasets = list(args.das)
    lists = ([BKG_LIST] if args.bkg else []) + ([args.das_list] if args.das_list else [])
    for path in lists:
        with open(path) as f:
            datasets += [l.split("#")[0].strip() for l in f if l.split("#")[0].strip()]
    if args.only:
        datasets = [d for d in datasets if args.only in d]
        if not datasets:
            sys.exit(f"no dataset contains '{args.only}'")
    if datasets:                                          # background mode: signal part is not run
        if args.condor:
            submit_background(datasets, args)
        else:
            run_background(datasets, args)
        return

    in_base = args.in_base.rstrip("/")
    out_base = in_base.replace("/MiniAOD/", "/NanoAOD/")
    if out_base == in_base:
        sys.exit("cannot build the output path: '/MiniAOD/' is not in --in-base")

    samples = sorted(glob.glob(os.path.join(in_base, SAMPLE_GLOB)))
    print(f"{len(samples)} sample directories match {os.path.join(in_base, SAMPLE_GLOB)}")
    if not samples:
        sys.exit("nothing to do")

    done, skipped, failed = [], [], []
    for d in samples:
        sample = os.path.basename(d)
        files = sorted(glob.glob(os.path.join(d, "*.root")))
        if not files:
            print(f"{sample}: no .root file, skipped")
            skipped.append(sample)
            continue

        in_file = files[:5] # ONE file per directory: the first one
        mass = float(os.path.basename(in_file[0]).split('_')[2][1:])
        print('mass: ', mass)
        if mass != 2:
            continue
        out_dir = os.path.join(out_base, to_nano(sample))
        final = os.path.join(out_dir, to_nano(os.path.basename(in_file[0])))
        print(f"\n{sample}\n  input : {in_file}\n  output: {final}")
        '''
        if os.path.exists(final):
            print("  output exists, skipped")
            skipped.append(sample)
            continue
        '''
        work = os.path.abspath(os.path.join(args.work_dir, sample))
        try:
            if produce(cms_driver([f"file:{f}" for f in in_file], args.sig_max_events), work, out_dir, final, args,
                       gen_vertex=True):
                done.append(sample)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f"  FAILED: {e}  (see {work}/cmsRun.log)")
            failed.append(sample)
        #break
    #print(f"\ndone: {len(done)}, skipped: {len(skipped)}, failed: {len(failed)}")
    #for s in failed:
    #    print("  failed:", s)


if __name__ == "__main__":
    main()
