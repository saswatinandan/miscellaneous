"""Generic HTCondor helpers: submit, find failed jobs, find WHY they failed, resubmit them with more memory / time.

Works for any submit file that ends with
    queue <var1>, <var2>, ... from <items file>        (one job per line of the items file)
nothing in here knows about NanoAOD. Every submission is recorded in <submit file>.state.json:
    {"sub": ..., "output_col": N or null, "clusters": [{"id": 22091874, "sub": ..., "items": [line, ...]}, ...]}
so ProcId i of a cluster is line i of the items it was submitted with.

Use from python
    from fw import condor
    condor.submit("x.sub", output_col=2)        # instead of condor_submit; records the cluster
    condor.check("x.sub", resubmit=True)        # classify the jobs, resubmit the failed ones
or from the shell:  python3 scripts/condor_check.py x.sub [--resubmit] [--cluster ID] [--watch 1800]

A job counts as done when it finished with exit code 0, or (output_col given) when the file named in that column of
its item line exists. Failure categories and what a resubmission changes:
    memory    held/killed for memory, std::bad_alloc, cmsRun 8030/8031/50660, signal 9 at the memory limit
              -> request_memory x mem_factor (up to mem_max)
    time      held/removed for run time, cmsRun 8032/50664   -> next +JobFlavour (or +MaxRuntime x 2)
    transient xrootd / file open-read errors, input/output transfer errors, shadow / starter problems,
              job left no trace (not in condor_q, not in condor_history, no output)   -> resubmitted unchanged
    unknown   anything else (bug, bad config, ...): reported with the end of its log, resubmitted only with
              retry_unknown=True
An item is not resubmitted more than max_attempts times in total.
"""
import json
import os
import re
import shutil
import subprocess
import time

FLAVOURS = ["espresso", "microcentury", "longlunch", "workday", "tomorrow", "testmatch", "nextweek"]

ATTRS = ["ClusterId", "ProcId", "JobStatus", "ExitCode", "ExitBySignal", "ExitSignal", "HoldReason", "HoldReasonCode",
         "HoldReasonSubCode", "RemoveReason", "MemoryUsage", "RequestMemory", "RemoteWallClockTime", "MaxRuntime",
         "JobFlavour", "Out", "Err", "Iwd", "NumJobStarts"]
STATUS = {1: "idle", 2: "running", 3: "removed", 4: "completed", 5: "held", 6: "transferring", 7: "suspended"}

# cmsRun exit codes (FWCore/Utilities/interface/EDMException.h and the WMCore codes)
CMSRUN_CODES = {8020: "transient", 8021: "transient", 8028: "transient", 8030: "memory", 8031: "memory",
                8032: "time", 50660: "memory", 50661: "memory", 50664: "time", 8001: "unknown"}

PATTERNS = [   # (category, regex) checked in this order on the hold / remove reason and on the end of the job log
    ("memory", re.compile(r"memory|out of memory|oom.?kill|bad_alloc|exceeded.*(rss|vsize)|ExceededResource(RSS|VSize)",
                          re.I)),
    ("time", re.compile(r"run ?time|wall ?clock|walltime|time limit|MaxRuntime|JobFlavour|ExceededResourceTime|"
                        r"execute duration|exceeded.*(time|duration)", re.I)),
    ("transient", re.compile(r"xrootd|XrdCl|\[ERROR\] Server responded|Operation expired|FileOpenError|FileReadError|"
                             r"FallbackFileOpenError|Fatal Root Error|Connection (refused|reset)|redirect limit|"
                             r"Transfer(ring)? (input|output)|transfer (input|output)|SHADOW|starter|"
                             r"No such file or directory.*(x509|proxy)|Socket", re.I)),
]


def state_path(sub):
    return sub + ".state.json"


def load_state(sub):
    p = state_path(sub)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {"sub": os.path.abspath(sub), "output_col": None, "clusters": []}


def save_state(sub, st):
    p = state_path(sub)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, p)


# ---------------------------------------------------------------- submit files
def read_sub(sub):
    with open(sub) as f:
        return f.read().splitlines()


def queue_line(lines):
    """(index, variables, items file) of the 'queue ... from <file>' line."""
    for i, l in enumerate(lines):
        m = re.match(r"^\s*queue\s+(.+?)\s+from\s+(\S+)\s*$", l, re.I)
        if m:
            return i, m.group(1), m.group(2)
    raise SystemExit("only submit files with 'queue <vars> from <file>' are supported")


def read_items(path, base_dir):
    path = path if os.path.isabs(path) else os.path.join(base_dir, path)
    with open(path) as f:
        return [l.rstrip("\n") for l in f if l.strip() and not l.lstrip().startswith("#")]


def get_value(lines, key):
    for l in lines:
        m = re.match(r"^\s*\+?(MY\.)?" + re.escape(key.lstrip("+")) + r"\s*=\s*(.+?)\s*$", l, re.I)
        if m:
            return m.group(2).strip('"')
    return None


def set_value(lines, key, value, quote=False):
    """Replace 'key = ...' (a leading + / MY. is ignored when matching), or add it before the queue line."""
    v = f'"{value}"' if quote else str(value)
    bare = key.lstrip("+")
    for i, l in enumerate(lines):
        if re.match(r"^\s*\+?(MY\.)?" + re.escape(bare) + r"\s*=", l, re.I):
            lines[i] = f"{key:24s}= {v}"
            return lines
    qi = queue_line(lines)[0]
    lines.insert(qi, f"{key:24s}= {v}")
    return lines


# ---------------------------------------------------------------- condor commands
def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def submit(sub, output_col=None, dry_run=False):
    """condor_submit <sub>, and record the cluster and its items in <sub>.state.json. Returns the cluster id."""
    lines = read_sub(sub)
    _, _, items_file = queue_line(lines)
    items = read_items(items_file, os.path.dirname(os.path.abspath(sub)))
    if dry_run:
        print(f"  condor_submit {sub}      # {len(items)} job(s)")
        return None
    exe = shutil.which("condor_submit")
    if not exe:
        raise SystemExit("condor_submit not found here (inside cmssw-el8?): leave the container")
    r = _run([exe, sub])
    print(r.stdout.strip())
    m = re.search(r"submitted to cluster (\d+)", r.stdout)
    if r.returncode != 0 or not m:
        raise SystemExit(f"condor_submit failed:\n{r.stderr}")
    st = load_state(sub)
    if output_col is not None:
        st["output_col"] = output_col
    st["clusters"].append({"id": int(m.group(1)), "sub": os.path.abspath(sub), "items": items,
                           "submitted": time.strftime("%Y-%m-%d %H:%M:%S")})
    save_state(sub, st)
    return int(m.group(1))


def add_cluster(sub, cluster):
    """Record a cluster submitted by hand with condor_submit <sub> (its items = the current items file)."""
    st = load_state(sub)
    if any(c["id"] == cluster for c in st["clusters"]):
        return
    lines = read_sub(sub)
    items = read_items(queue_line(lines)[2], os.path.dirname(os.path.abspath(sub)))
    st["clusters"].append({"id": cluster, "sub": os.path.abspath(sub), "items": items, "submitted": "by hand"})
    save_state(sub, st)


def job_ads(cluster):
    """{ProcId: ad} from condor_q (jobs still in the queue) and condor_history (finished / removed)."""
    ads = {}
    for tool in ("condor_history", "condor_q"):       # condor_q last: a job still in the queue wins
        exe = shutil.which(tool)
        if not exe:
            continue
        r = _run([exe, str(cluster), "-json", "-attributes", ",".join(ATTRS)])
        if r.returncode != 0 or not r.stdout.strip():
            continue
        try:
            for ad in json.loads(r.stdout):
                if ad.get("ClusterId") == cluster:
                    ads[ad["ProcId"]] = ad
        except json.JSONDecodeError:
            pass
    return ads


# ---------------------------------------------------------------- classification
def log_tail(ad, n=80):
    text = []
    for key in ("Out", "Err"):
        p = ad.get(key)
        if not p:
            continue
        if not os.path.isabs(p):
            p = os.path.join(ad.get("Iwd", ""), p)
        try:
            with open(p, errors="replace") as f:
                text += f.read().splitlines()[-n:]
        except OSError:
            pass
    return "\n".join(text)


def classify(ad):
    """(category, short reason) of a job that did not finish with exit code 0."""
    reason = ad.get("HoldReason") or ad.get("RemoveReason") or ""
    for cat, rx in PATTERNS:
        if reason and rx.search(reason):
            return cat, reason[:150]
    if ad.get("HoldReasonCode") in (12, 13):                     # output / input file transfer failed
        return "transient", reason[:150] or "file transfer"
    if ad.get("HoldReasonCode") == 34:                           # job used more memory than it requested
        return "memory", reason[:150] or "memory limit"
    if ad.get("HoldReasonCode") in (46, 47):                     # allowed execute / total duration exceeded
        return "time", reason[:150] or "run time limit"
    tail = log_tail(ad)
    m = re.findall(r"cmsRun exit code (\d+)|exit status (\d+)|failed with exit code (\d+)", tail)
    for groups in reversed(m):
        code = int(next(g for g in groups if g))
        if code in CMSRUN_CODES:
            return CMSRUN_CODES[code], f"cmsRun exit code {code}"
    if ad.get("ExitBySignal") and ad.get("ExitSignal") == 9:
        used, req = ad.get("MemoryUsage") or 0, ad.get("RequestMemory") or 0
        if req and used >= 0.9 * req:
            return "memory", f"killed (signal 9), memory {used}/{req} MB"
        return "unknown", "killed (signal 9)"
    for cat, rx in PATTERNS:
        hit = rx.search(tail)
        if hit:
            line = next((l for l in tail.splitlines() if rx.search(l)), hit.group(0))
            return cat, line.strip()[:150]
    if ad.get("JobStatus") == 3:
        return "unknown", reason[:150] or "removed"
    code = ad.get("ExitCode")
    return "unknown", (f"exit code {code}" if code is not None else reason[:150] or "no reason found")


def output_exists(item, col):
    parts = item.split()
    return col is not None and len(parts) >= col and os.path.exists(parts[col - 1])


def job_table(sub):
    """One row per item (latest cluster that ran it): (item, cluster, procid, state, category, reason, ad)."""
    st = load_state(sub)
    latest, sub_of = {}, {}
    for c in st["clusters"]:
        sub_of[c["id"]] = c["sub"]
        for i, item in enumerate(c["items"]):
            latest[item] = (c["id"], i)
    ads = {cid: job_ads(cid) for cid in {cid for cid, _ in latest.values()}}
    attempts = {}
    for c in st["clusters"]:
        for item in c["items"]:
            attempts[item] = attempts.get(item, 0) + 1
    rows = []
    for item, (cid, pid) in latest.items():
        ad = ads[cid].get(pid)
        if output_exists(item, st.get("output_col")):
            rows.append((item, cid, pid, "done", "", "", ad))
            continue
        if ad is None:
            rows.append((item, cid, pid, "failed", "transient", "not in condor_q / condor_history, no output", ad))
            continue
        status = STATUS.get(ad.get("JobStatus"), "?")
        if status in ("idle", "running", "transferring", "suspended"):
            rows.append((item, cid, pid, status, "", "", ad))
        elif status == "completed" and ad.get("ExitCode") == 0 and not ad.get("ExitBySignal"):
            if st.get("output_col") is not None:          # exit 0 but no output: treat as a failure
                rows.append((item, cid, pid, "failed", "transient", "exit code 0 but no output", ad))
            else:
                rows.append((item, cid, pid, "done", "", "", ad))
        else:
            cat, why = classify(ad)
            rows.append((item, cid, pid, "held" if status == "held" else "failed", cat, why, ad))
    return st, rows, attempts, sub_of


# ---------------------------------------------------------------- resubmission
def new_resources(lines, failed_ads, category, mem_factor, mem_max):
    """Change the submit lines for a resubmission of `category` jobs."""
    if category == "memory":
        old = int(float(get_value(lines, "request_memory") or 0)) or max(
            [a.get("RequestMemory") or 2000 for a in failed_ads] or [2000])
        used = max([a.get("MemoryUsage") or 0 for a in failed_ads] or [0])
        new = min(mem_max, max(int(old * mem_factor), int(used * 1.3)))
        if new <= old:
            return None, f"request_memory already {old} MB (max {mem_max})"
        return set_value(lines, "request_memory", new), f"request_memory {old} -> {new} MB"
    if category == "time":
        rt = get_value(lines, "+MaxRuntime")
        if rt:
            new = int(float(rt)) * 2
            return set_value(lines, "+MaxRuntime", new), f"+MaxRuntime {rt} -> {new} s"
        fl = get_value(lines, "+JobFlavour") or "espresso"
        i = FLAVOURS.index(fl) if fl in FLAVOURS else 0
        if i + 1 >= len(FLAVOURS):
            return None, f"+JobFlavour already {fl}"
        return set_value(lines, "+JobFlavour", FLAVOURS[i + 1], quote=True), f"+JobFlavour {fl} -> {FLAVOURS[i + 1]}"
    return lines, "unchanged"


def check(sub, resubmit=False, retry_unknown=False, max_attempts=4, mem_factor=1.5, mem_max=16000,
          dry_run=False, verbose=False):
    """Print the state of every job of <sub>; with resubmit=True resubmit the failed ones.
    Returns ({state[:category]: number of jobs}, number of jobs resubmitted)."""
    st, rows, attempts, sub_of = job_table(sub)
    if not st["clusters"]:
        raise SystemExit(f"no cluster recorded for {sub}: submit with fw.condor.submit / condor_check.py --cluster ID")
    counts = {}
    for r in rows:
        k = r[3] + (f":{r[4]}" if r[4] else "")
        counts[k] = counts.get(k, 0) + 1
    print(f"{sub}: {len(rows)} job(s), clusters {', '.join(str(c['id']) for c in st['clusters'])}")
    for k in sorted(counts):
        print(f"  {k:22s} {counts[k]}")
    bad = [r for r in rows if r[3] in ("failed", "held")]
    for r in bad[: (len(bad) if verbose else 10)]:
        print(f"    {r[1]}.{r[2]} [{r[4]}] {r[5]}")
    if len(bad) > 10 and not verbose:
        print(f"    ... {len(bad) - 10} more (--verbose)")
    if not resubmit or not bad:
        return counts, 0

    sub_dir = os.path.dirname(os.path.abspath(sub))
    by_cat = {}
    for r in bad:
        if r[4] == "unknown" and not retry_unknown:
            continue
        if attempts.get(r[0], 0) >= max_attempts:
            print(f"    not resubmitted (already {attempts[r[0]]} attempts): {r[1]}.{r[2]}")
            continue
        # a retry starts from the submit file the job last ran with (it has the earlier memory / time increases)
        by_cat.setdefault((r[4], sub_of[r[1]]), []).append(r)
    n_unknown = sum(1 for r in bad if r[4] == "unknown")
    if n_unknown and not retry_unknown:
        print(f"  {n_unknown} 'unknown' failure(s) not resubmitted: look at their logs (--verbose), fix, then "
              "--retry-unknown")
    held = [f"{r[1]}.{r[2]}" for rs in by_cat.values() for r in rs if r[3] == "held"]
    if held and not dry_run and shutil.which("condor_rm"):
        _run(["condor_rm"] + held)                      # held jobs would otherwise stay in the queue
        print(f"  removed {len(held)} held job(s) from the queue")
    n, n_resub = len(st["clusters"]), 0
    for (cat, from_sub), rs in sorted(by_cat.items()):
        base_lines = read_sub(from_sub if os.path.exists(from_sub) else sub)
        qvars = queue_line(base_lines)[1]
        lines, what = new_resources(list(base_lines), [r[6] for r in rs if r[6]], cat, mem_factor, mem_max)
        if lines is None:
            print(f"  {len(rs)} {cat} failure(s) NOT resubmitted: {what}")
            continue
        tag = f"retry{n}_{cat}"
        n += 1
        items_file = os.path.join(sub_dir, f"{os.path.basename(sub)[:-4]}.{tag}.jobs")
        with open(items_file, "w") as f:
            f.write("\n".join(r[0] for r in rs) + "\n")
        lines[queue_line(lines)[0]] = f"queue {qvars} from {items_file}"
        new_sub = os.path.join(sub_dir, f"{os.path.basename(sub)[:-4]}.{tag}.sub")
        with open(new_sub, "w") as f:
            f.write("\n".join(lines) + "\n")
        print(f"  resubmit {len(rs)} {cat} job(s), {what}: {new_sub}")
        cid = submit(new_sub, dry_run=dry_run)
        n_resub += len(rs)
        if cid is not None:                              # keep the record in the state file of the ORIGINAL sub
            st = load_state(sub)
            st["clusters"].append({"id": cid, "sub": new_sub, "items": [r[0] for r in rs],
                                   "submitted": time.strftime("%Y-%m-%d %H:%M:%S"), "category": cat})
            save_state(sub, st)
            os.remove(state_path(new_sub))
    return counts, n_resub


def watch(sub, interval=1800, **kw):
    """check(resubmit=True) every `interval` seconds until no job is idle or running and nothing was resubmitted."""
    while True:
        counts, n_resub = check(sub, resubmit=True, **kw)
        if n_resub == 0 and not any(k.split(":")[0] in ("idle", "running", "transferring", "suspended") for k in counts):
            print("finished: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
            return
        print(f"next check in {interval} s ({time.strftime('%H:%M')})")
        time.sleep(interval)
