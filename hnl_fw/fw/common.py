"""Shared helpers: configuration, DAS queries, metadata files, small utilities. Standard library + PyYAML only
(both come with cmsenv, so every script that runs next to CMSSW can import this)."""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

FW_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))      # .../hnl_fw
REPO_DIR = os.path.dirname(FW_DIR)                                         # repository root (produce_nanoaod.py)
CONFIG_DIR = os.path.join(FW_DIR, "config")
METADATA_DIR = os.path.join(FW_DIR, "metadata")


def load_yaml(path):
    try:
        import yaml
    except ImportError:
        sys.exit("PyYAML is needed: do cmsenv first, or pip install pyyaml")
    with open(path) as f:
        return yaml.safe_load(f)


def load_fw_config(path=None):
    cfg = load_yaml(path or os.path.join(CONFIG_DIR, "fw.yaml"))
    cfg["eras"] = {str(k): v for k, v in cfg["eras"].items()}               # YAML may read 2022 as an int
    return cfg


# One directory per era and, inside it, per channel (emu = e mu and mu e):
#   config/<era>/<channel>/samples.yaml   metadata/<era>/<channel>/{bkg,signal}.json   filesets/<era>/<channel>.json
CHANNELS = ("mumu", "ee", "emu")


def samples_file(era, channel):
    return os.path.join(CONFIG_DIR, str(era), channel, "samples.yaml")


def fileset_file(era, channel):
    return os.path.join(FW_DIR, "filesets", str(era), f"{channel}.json")


def check_era_channel(fw, era, channel):
    if str(era) not in fw["eras"]:
        sys.exit(f"era {era} is not defined in fw.yaml (known: {', '.join(fw['eras'])})")
    if channel not in CHANNELS:
        sys.exit(f"channel must be one of {', '.join(CHANNELS)}")


def load_samples(path):
    if not os.path.exists(path):
        sys.exit(f"no samples file {path}: make it (copy config/2024/mumu/samples.yaml and adapt it)")
    return load_yaml(path)


# ----------------------------------------------------------------------------------------------- HNL signal
C_MM_PER_S = 299792458e3
# Gronau's lifetime formulas (Dirac): tau = A * (M / 1 GeV)^(-p) * |V|^(-2); Majorana: 0.5 x Dirac
GRONAU = {"e": (4.15e-12, 5.17), "mu": (4.49e-12, 5.19)}


def hnl_ctau_mm(mass, v, flavour="mu", hnl_type="majorana"):
    """c*tau [mm] of the HNL from its mass [GeV] and mixing |V| (not |V|^2), Gronau's formula."""
    a, p = GRONAU[flavour]
    tau = a * mass ** (-p) / v ** 2 * (0.5 if hnl_type == "majorana" else 1.0)
    return tau * C_MM_PER_S


def sample_coupling(name):
    """|V| from a signal sample name (..._V0p001_... -> 0.001); None if there is none."""
    m = re.search(r"_V-?(\d+(?:p\d+)?(?:e-?\d+)?)(?:_|$)", name)
    return float(m.group(1).replace("p", ".")) if m else None


def sample_flavour(name):
    """Mixing flavour from a signal sample name (..._mu_... -> mu, ..._e_... -> e); default mu."""
    m = re.search(r"_(mu|e|tau)_", name)
    return m.group(1) if m else "mu"


def num_tag(x):
    """Number for a name, 3 significant digits, '.' -> 'p':
    5.0 -> 5, 2.5 -> 2p5, 0.1594 -> 0p159, 1234 -> 1230, 6.73e9 -> 6p73e9, 1.2e-5 -> 1p2em5."""
    s = f"{x:.3g}"
    if "e" in s:
        mant, exp = s.split("e")
        if 0 < int(exp) < 6:
            return str(int(float(s)))
        s = f"{mant}e{int(exp)}".replace("e-", "em")
    return s.replace(".", "p")


def signal_process(name, hnl_type="majorana"):
    """Process name of a signal sample: M<mass>_ctau<ctau>mm, e.g. M5_ctau0p159mm; None if mass / |V| not in name."""
    mass, v = sample_mass(name), sample_coupling(name)
    if mass is None or v is None:
        return None
    return f"M{num_tag(mass)}_ctau{num_tag(hnl_ctau_mm(mass, v, sample_flavour(name), hnl_type))}mm"


# ----------------------------------------------------------------------------------------------- DAS
def das(query):
    """Run one dasgoclient query, return the output lines (raises RuntimeError on failure)."""
    exe = shutil.which("dasgoclient")
    if not exe:
        raise RuntimeError("dasgoclient not found: do cmsenv (and have a grid proxy: voms-proxy-init -voms cms -rfc)")
    out = subprocess.run([exe, "-query", query], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"dasgoclient failed for '{query}':\n{out.stderr.strip()}")
    return [l.strip() for l in out.stdout.splitlines() if l.strip()]


def das_datasets(pattern):
    """Datasets matching a pattern; of names that differ only by the final -vN, the highest N is kept."""
    names = [l for l in das(f"dataset dataset={pattern}") if l.startswith("/")]
    best = {}
    for n in names:
        m = re.match(r"^(.*)-v(\d+)(/[^/]+)$", n)
        key, ver = ((m.group(1) + m.group(3)), int(m.group(2))) if m else (n, 0)
        if key not in best or ver > best[key][0]:
            best[key] = (ver, n)
    return sorted(v[1] for v in best.values())


def das_files_nevents(dataset):
    """[(LFN, nevents), ...] for all files of a dataset, sorted by LFN."""
    files = []
    for line in das(f"file dataset={dataset} | grep file.name, file.nevents"):
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("/store/") and parts[1].isdigit():
            files.append((parts[0], int(parts[1])))
    return sorted(files)


# ----------------------------------------------------------------------------------------------- metadata
# One JSON per samples file: metadata/<tag>.json = {"tag", "created", "samples": {"<sample>__<era>": entry}}.
# An entry holds the DAS dataset names with their event / file counts and the dasgoclient commands, not the
# file lists: those are asked from DAS when jobs are made (das_file_list) and cached in the work directory.
def metadata_file(era, channel, kind):
    """metadata/<era>/<channel>/bkg.json or .../signal.json"""
    return os.path.join(METADATA_DIR, str(era), channel, f"{kind}.json")


def metadata_files(era, channel):
    return [metadata_file(era, channel, k) for k in ("bkg", "signal")]


def load_metadata_file(path):
    if not os.path.exists(path):
        return {"samples": {}}
    with open(path) as f:
        return json.load(f)


def sample_mass(name):
    """HNL mass in GeV from a signal sample name (..._M5_V..., ..._M2p5_V... -> 5.0, 2.5); None if there is none."""
    m = re.search(r"_M-?(\d+(?:p\d+)?)_V", name)
    return float(m.group(1).replace("p", ".")) if m else None


def select(m, only=None, eras=None, masses=None, kind=None):
    """True if metadata entry m passes the selection. kind: None (all), "signal" or "bkg". masses: list of GeV;
    if given, signal samples pass only with one of these masses (background is decided by kind alone)."""
    if only and not any(o in m["sample"] for o in only):
        return False
    if eras and m["era"] not in eras:
        return False
    sig = bool(m.get("is_signal"))
    if kind == "signal" and not sig or kind == "bkg" and sig:
        return False
    if masses and sig:
        mass = m.get("mass")
        return mass is not None and any(abs(mass - x) < 1e-6 for x in masses)
    return True


def sample_kind(signal=False, bkg=False, masses=None):
    """Which samples to run from the --signal / --bkg / --mass options:
    none given -> both; --signal or --mass -> signal only; --bkg -> background only; --bkg with --signal or --mass
    -> both (signal with the given masses). Returns None (both), "signal" or "bkg"."""
    want_sig = bool(signal or masses) or not bkg
    want_bkg = bool(bkg) or not (signal or masses)
    return None if (want_sig and want_bkg) else "signal" if want_sig else "bkg"


def read_metadata(paths, only=None, eras=None, masses=None, kind=None):
    """Entries of the metadata files passing select(); a file that does not exist is skipped."""
    out = [m for p in paths if os.path.exists(p)
           for m in load_metadata_file(p)["samples"].values() if select(m, only, eras, masses, kind)]
    if not out:
        sys.exit(f"nothing selected in {' '.join(paths)} (run scripts/make_metadata.py first?)")
    return sorted(out, key=lambda m: (m["sample"], m["era"]))


_FILELISTS = {}          # path -> contents of a file-list JSON already read in this run


def eos_root_files(directory):
    """Full paths of the .root files in an EOS directory (through the /eos mount, else xrdfs ls)."""
    if os.path.isdir(directory):
        return sorted(os.path.join(directory, f) for f in os.listdir(directory) if f.endswith(".root"))
    r = subprocess.run(["xrdfs", "root://eoscms.cern.ch", "ls", directory], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"cannot list {directory}: {r.stderr.strip()}")
    return sorted(l.strip() for l in r.stdout.splitlines() if l.strip().endswith(".root"))


def input_url(path, fw):
    """What cmsRun reads: /store/... (DAS) -> global redirector; /eos/... (signal on EOS) -> eoscms; URLs unchanged."""
    if path.startswith("root://") or path.startswith("file:"):
        return path
    if path.startswith("/eos/"):
        return fw["settings"]["eos_xrootd"] + path
    return fw["settings"]["xrootd_in"] + path


def sample_file_list(meta, path, refresh=False):
    """Input files (LFNs) of one sample / era. All samples share ONE file, `path` (work_nano/filelists.json):
        {"<sample>__<era>": {"datasets": [...], "nfiles": N, "created": ..., "files": [LFN, ...]}, ...}
    DAS is asked only for a sample that is not in the file yet, whose datasets changed in the metadata, or with
    refresh=True; so the job list stays the same between submission, --status and resubmission."""
    if path not in _FILELISTS:
        _FILELISTS[path] = load_metadata_file(path).get("samples", {}) if os.path.exists(path) else {}
    lists = _FILELISTS[path]
    key = f"{meta['sample']}__{meta['era']}"
    names = [ds["name"] for ds in meta["datasets"]]
    entry = lists.get(key)
    if entry and entry.get("datasets") == names and not refresh:
        return entry["files"]
    files = []
    for ds in names:
        got = eos_root_files(ds) if meta.get("source") == "eos" else [lfn for lfn, _ in das_files_nevents(ds)]
        if not got:
            raise RuntimeError(f"no files for {ds}")
        files += got
    lists[key] = {"datasets": names, "nfiles": len(files),
                  "created": datetime.datetime.now().isoformat(timespec="seconds"), "files": files}
    write_json(path, {"samples": dict(sorted(lists.items()))})
    return files


def write_json(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


# ----------------------------------------------------------------------------------------------- misc
def nano_dir(fw, base, sample, era, test=False):
    """Folder of a sample's NanoAOD: <base>/<nano_out_layout>; --test outputs go to <base>/test/... so that they
    are never taken for finished files."""
    layout = fw["settings"].get("nano_out_layout", "{sample}")
    sub = layout.format(sample=sample, era=era)
    return os.path.join(base.rstrip("/"), "test", sub) if test else os.path.join(base.rstrip("/"), sub)


def find_proxy(path=None):
    """Grid proxy: --proxy, else $X509_USER_PROXY, else /tmp/x509up_u<uid>. A copy in ~/private is returned
    (condor jobs read it from there; /tmp is not visible to them)."""
    path = path or os.environ.get("X509_USER_PROXY") or f"/tmp/x509up_u{os.getuid()}"
    if not os.path.exists(path):
        sys.exit(f"no grid proxy at {path}: run  voms-proxy-init -voms cms -rfc -valid 192:00")
    private = os.path.expanduser("~/private")
    os.makedirs(private, exist_ok=True)
    copy = os.path.join(private, "x509up_hnl_fw")
    shutil.copy(path, copy)
    os.chmod(copy, 0o600)
    return copy


def chunks(seq, n):
    """Split seq into consecutive pieces of length n (n <= 0: one piece)."""
    if n <= 0:
        return [list(seq)]
    return [list(seq[i:i + n]) for i in range(0, len(seq), n)]
