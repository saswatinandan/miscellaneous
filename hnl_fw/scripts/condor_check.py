#!/usr/bin/env python3
"""
Check HTCondor jobs, find why the failed ones failed, and resubmit them with the fix for that reason.
Works for ANY submit file that ends with  'queue <vars> from <items file>'  (not only the NanoAOD jobs).

    python3 scripts/condor_check.py work_nano/condor/*.sub                  # state of every job, failure reasons
    python3 scripts/condor_check.py work_nano/condor/*.sub --resubmit       # + resubmit the failed jobs
    python3 scripts/condor_check.py x.sub --cluster 22091874                # a cluster submitted by hand with condor_submit
    python3 scripts/condor_check.py x.sub --cluster 22091874 --output-col 2 # done = file in column 2 of the item exists
    python3 scripts/condor_check.py work_nano/condor/*.sub --watch 1800     # check + resubmit every 30 min until finished

What a resubmission changes, by failure reason (details in fw/condor.py):
    memory     request_memory x --mem-factor (1.5), at most --mem-max MB (16000)
    time       next +JobFlavour (espresso -> microcentury -> longlunch -> workday -> tomorrow -> ...)
               or +MaxRuntime x 2 if the submit file uses +MaxRuntime
    transient  (xrootd / transfer / lost job) unchanged
    unknown    not resubmitted (look at the log with --verbose, fix the cause, then --retry-unknown)
Held jobs are removed from the queue (condor_rm) before they are resubmitted. The retry submit files are written next
to the original one (<name>.retryN_<reason>.sub); everything is recorded in <name>.sub.state.json.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fw import condor  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("subs", nargs="+", help="submit file(s); retry files (*.retry*.sub) are skipped")
    ap.add_argument("--cluster", type=int, action="append", default=[],
                    help="record a cluster submitted by hand with condor_submit <sub> (only with one sub file)")
    ap.add_argument("--output-col", type=int, default=None,
                    help="column (1 = first) of the queue item that is the output file: done = it exists")
    ap.add_argument("--resubmit", action="store_true", help="resubmit the failed / held jobs")
    ap.add_argument("--retry-unknown", action="store_true", help="also resubmit failures of unknown reason (unchanged)")
    ap.add_argument("--max-attempts", type=int, default=4, help="at most this many submissions per job")
    ap.add_argument("--mem-factor", type=float, default=1.5)
    ap.add_argument("--mem-max", type=int, default=16000, help="MB")
    ap.add_argument("--watch", type=int, default=None, metavar="SECONDS",
                    help="check and resubmit every SECONDS until all jobs are finished")
    ap.add_argument("--dry-run", action="store_true", help="write the retry submit files but do not submit")
    ap.add_argument("--verbose", action="store_true", help="list every failed job")
    args = ap.parse_args()

    subs = [s for s in args.subs if ".retry" not in os.path.basename(s)]
    if args.cluster and len(subs) != 1:
        sys.exit("--cluster needs exactly one submit file")
    for s in subs:
        for c in args.cluster:
            condor.add_cluster(s, c)
        if args.output_col is not None:
            st = condor.load_state(s)
            st["output_col"] = args.output_col
            condor.save_state(s, st)
    kw = dict(retry_unknown=args.retry_unknown, max_attempts=args.max_attempts, mem_factor=args.mem_factor,
              mem_max=args.mem_max, dry_run=args.dry_run, verbose=args.verbose)
    missing = [s for s in subs if not os.path.exists(condor.state_path(s))]
    for s in missing:
        print(f"{s}: no cluster recorded (submitted by hand? add --cluster ID)")
    subs = [s for s in subs if s not in missing]
    if args.watch:                            # one round over all submit files, then wait
        while True:
            busy = False
            for s in subs:
                counts, n = condor.check(s, resubmit=True, **kw)
                busy |= n > 0 or any(k.split(":")[0] in ("idle", "running", "transferring", "suspended") for k in counts)
            if not busy:
                print("all submissions finished")
                return
            print(f"next check in {args.watch} s")
            condor.time.sleep(args.watch)
    for s in subs:
        condor.check(s, resubmit=args.resubmit, **kw)


if __name__ == "__main__":
    main()
