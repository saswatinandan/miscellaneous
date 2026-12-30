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


def load_samples(path):
    cfg = load_yaml(path)
    cfg["eras"] = [str(e) for e in cfg.get("eras", [])]
    return cfg


def tag_of(samples_yaml):
    """'config/samples_2024.yaml' -> '2024' (used for default metadata/fileset names)."""
    base = os.path.splitext(os.path.basename(samples_yaml))[0]
    return base[len("samples_"):] if base.startswith("samples_") else base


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
def metadata_file(tag):
    return os.path.join(METADATA_DIR, f"{tag}.json")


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


def read_metadata(path, only=None, eras=None, masses=None, kind=None):
    """Entries of a metadata file passing select() (only some samples / eras / signal masses / signal or bkg)."""
    if not os.path.exists(path):
        sys.exit(f"no metadata file {path}: run scripts/make_metadata.py first")
    out = [m for m in load_metadata_file(path)["samples"].values() if select(m, only, eras, masses, kind)]
    if not out:
        sys.exit(f"no metadata selected in {path}")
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
