#!/usr/bin/env python3
"""Gen-level charged particles from the HNL decay, before any vertexing: how many charged tracks does the HNL decay
give, and what is their pT? Compared with the IVF track cuts (minPt = 0.8 GeV, tracker |eta| < 2.5).

Reads the signal MiniAOD (packedGenParticles = all final-state gen particles, each linked to its ancestors in
prunedGenParticles). A charged final-state particle counts as an HNL decay product if one of its ancestors is the HNL
(pdgId 9900012). The displaced muon (HNL -> mu q q') is counted separately, the plots show the OTHER charged particles
(pions, kaons, protons, electrons, ... from the q q' hadronisation and from hadron decays).

Reco part: each of these gen tracks with pT > 0.8 GeV and |eta| < 2.5, and the displaced muon, is matched (dR < 0.02,
|dpT|/pT < 0.1) to a charged reco candidate in packedPFCandidates or lostTracks. Reported: matched or not, hasTrackDetails
(only candidates with track details become IVF tracks, TrackAndVertexUnpacker.cc), numberOfHits (IVF minHits = 6) and
numberOfPixelHits. Per-event efficiency vs the HNL decay distance L_xyz (gen, HNL production -> decay point): the displaced
muon and at least one other HNL track are reco-matched (or usable), for events with the gen muon pT > 5 GeV, |eta| < 2.4.

Run with FWLite, after cmsenv (any CMSSW that reads the MiniAOD, e.g. 15_0 or 16_0, el8):
    python3 hnl_decay_tracks.py                      # one sample per mass, 2000 events each
    python3 hnl_decay_tracks.py --masses 2 5 --max-events 5000
Plots and a summary table go to --out (default hnl_decay_tracks/).
"""
import argparse
import glob
import os
import re

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import ROOT

IN_BASE = "/eos/cms/store/group/phys_exotica/HNL/Run3/Results/MiniAOD/NLO"
SAMPLE_GLOB = "M-HeavyNeutrino_lljj_M*_V*_mu_NLO_Run3Summer24-150X_MiniAODv6"
EOS_XROOTD = "root://eoscms.cern.ch/"
HNL_PDGID = 9900012
MUON_PDGID = 13
ETA_MAX = 2.5            # tracker acceptance
PT_CUTS = (0.5, 0.8)     # 0.8 = IVF minPt (displacedInclusiveVertexFinder), 0.5 for comparison
IVF_MIN_PT = 0.8         # displacedInclusiveVertexFinder minPt (applied on the reco track pT)
GEN_MATCH_PT_MIN = 0.5   # gen partners matched down to this pT, so a reco track just above IVF_MIN_PT is not missed
IVF_MIN_HITS = 6         # displacedInclusiveVertexFinder minHits
MATCH_DR, MATCH_DPT = 0.02, 0.1                        # gen track <-> reco candidate: dR and |dpT|/pT
B_FIELD = 3.8            # T, CMS solenoid
HELIX = True             # match with the gen phi propagated to the closest approach (--no-helix: raw gen phi)
L_BINS = np.array([0., 5., 12., 24., 60.])   # gen L_xyz bins [cm], as the notebook SV efficiency (SV_L3D_BINS)
MU_PT_MIN, MU_ETA_MAX = 5.0, 2.4             # denominator: gen displaced muon pT > 5 GeV, |eta| < 2.4 (as the notebook)


def stat_label(m, x):
    """Legend text: mass, number of entries and mean of the plotted values."""
    return f"M = {m:g} GeV (N = {len(x)}, mean = {np.mean(x):.2f})" if len(x) else f"M = {m:g} GeV (N = 0)"


def from_hnl(p):
    """True if one of the ancestors of p is the HNL (follows the first mother up the decay chain)."""
    m = p.mother(0) if p.numberOfMothers() > 0 else None
    for _ in range(200):                                   # protection against loops
        if not m:
            return False
        if abs(m.pdgId()) == HNL_PDGID:
            return True
        m = m.mother(0) if m.numberOfMothers() > 0 else None
    return False


def sample_mass(name):
    """HNL mass in GeV from a sample directory name (..._M5_V..., ..._M2p5_V...)."""
    m = re.search(r"_M(\d+(?:p\d+)?)_V", name)
    return float(m.group(1).replace("p", ".")) if m else None


def hnl_decay_length(pruned):
    """Gen HNL decay: L_xyz [cm] (production vertex -> decay vertex = vertex of its first daughter) and the decay point
    in x, y relative to the production vertex (dx, dy) [cm]. nan if not found."""
    for p in pruned:
        if abs(p.pdgId()) == HNL_PDGID and p.numberOfDaughters() > 0 and abs(p.daughter(0).pdgId()) != HNL_PDGID:
            d = p.daughter(0)
            dx, dy, dz = d.vx() - p.vx(), d.vy() - p.vy(), d.vz() - p.vz()
            return float(np.sqrt(dx**2 + dy**2 + dz**2)), float(dx), float(dy)
    return float("nan"), 0.0, 0.0


def phi_at_pca(dx, dy, phi, pt, q):
    """Gen phi propagated along the helix (x-y circle in B_FIELD) from the production point (dx, dy) [cm], relative to
    the primary vertex, to the point of closest approach to the primary vertex, where the reco track phi is given."""
    if not HELIX or q == 0 or (dx == 0 and dy == 0):
        return phi
    R = pt / (0.3 * B_FIELD) * 100.0                               # curvature radius [cm]
    cx, cy = dx + q * R * np.sin(phi), dy - q * R * np.cos(phi)    # circle centre
    n = np.hypot(cx, cy)
    return float(np.arctan2(q * cx / n, -q * cy / n))


def reco_candidates(pf, lost):
    """Charged reco candidates (packedPFCandidates + lostTracks) as numpy arrays."""
    rows = [(c.pt(), c.eta(), c.phi(), c.hasTrackDetails(), c.numberOfHits(), c.numberOfPixelHits())
            for coll in (pf, lost) for c in coll if c.charge() != 0 and c.pt() > 0.5 * IVF_MIN_PT]
    a = np.array(rows, dtype=float).reshape(-1, 6)
    return {"pt": a[:, 0], "eta": a[:, 1], "phi": a[:, 2], "details": a[:, 3].astype(bool),
            "hits": a[:, 4].astype(int), "pix": a[:, 5].astype(int)}


def match(gpt, geta, gphi, reco):
    """Index of the reco candidate matched to a gen track (smallest dR with dR < MATCH_DR, |dpT|/pT < MATCH_DPT), or -1."""
    if len(reco["pt"]) == 0:
        return -1
    dphi = np.abs(reco["phi"] - gphi)
    dphi = np.where(dphi > np.pi, 2 * np.pi - dphi, dphi)
    dr = np.hypot(reco["eta"] - geta, dphi)
    ok = (dr < MATCH_DR) & (np.abs(reco["pt"] - gpt) / gpt < MATCH_DPT)
    return int(np.argmin(np.where(ok, dr, np.inf))) if ok.any() else -1


def read_sample(files, max_events):
    """Per event: the charged HNL decay products other than the displaced muon (gen pT, eta), the HNL decay length,
    and for each gen track with pT > IVF_MIN_PT and |eta| < ETA_MAX its reco match (matched, details, hits, pixel hits)."""
    from DataFormats.FWLite import Events, Handle
    h_gen, h_pruned = Handle("std::vector<pat::PackedGenParticle>"), Handle("std::vector<reco::GenParticle>")
    h_pf, h_lost = Handle("std::vector<pat::PackedCandidate>"), Handle("std::vector<pat::PackedCandidate>")
    events_out, n_events = [], 0
    for ev in Events([EOS_XROOTD + f for f in files]):
        if 0 <= max_events <= n_events:
            break
        ev.getByLabel("packedGenParticles", h_gen)
        ev.getByLabel("prunedGenParticles", h_pruned)
        ev.getByLabel("packedPFCandidates", h_pf)
        ev.getByLabel("lostTracks", h_lost)
        L, dx, dy = hnl_decay_length(h_pruned.product())   # HNL decay point: production point of its decay products
        gen, has_mu, mu = [], False, (np.nan, np.nan, np.nan, 0)
        for p in h_gen.product():
            if p.charge() == 0 or not from_hnl(p):
                continue
            if abs(p.pdgId()) == MUON_PDGID and not has_mu:
                m = p.mother(0) if p.numberOfMothers() > 0 else None
                while m and m.pdgId() == p.pdgId():       # skip copies of the same muon (radiation, record copies)
                    m = m.mother(0) if m.numberOfMothers() > 0 else None
                if m and abs(m.pdgId()) == HNL_PDGID:
                    has_mu = True                          # the displaced muon: kept apart from the other tracks
                    mu = (p.pt(), p.eta(), p.phi(), p.charge())
                    continue
            gen.append((p.pt(), p.eta(), p.phi(), p.charge()))
        gen = np.array(gen, dtype=float).reshape(-1, 4)
        reco = reco_candidates(h_pf.product(), h_lost.product())
        trk, trk_all = [], []                              # per gen track: matched? details? hits? pixel hits? (+ gen pT, reco pT)
        for gpt, geta, gphi, gq in gen:
            if gpt > GEN_MATCH_PT_MIN and abs(geta) < ETA_MAX:
                i = match(gpt, geta, phi_at_pca(dx, dy, gphi, gpt, gq), reco)
                row = (i >= 0, i >= 0 and reco["details"][i], reco["hits"][i] if i >= 0 else -1,
                       reco["pix"][i] if i >= 0 else -1)
                trk_all.append(row + (gpt, reco["pt"][i] if i >= 0 else -1))
                if gpt > IVF_MIN_PT:
                    trk.append(row)                        # gen pT > 0.8: as before, used by all plots except the last cutflow step
        i = match(mu[0], mu[1], phi_at_pca(dx, dy, mu[2], mu[0], mu[3]), reco) if np.isfinite(mu[0]) else -1  # displaced muon
        mu_trk = (i >= 0, i >= 0 and reco["details"][i], reco["hits"][i] if i >= 0 else -1, reco["pix"][i] if i >= 0 else -1)
        events_out.append({"pt": gen[:, 0], "eta": gen[:, 1], "mu_pt": mu[0], "mu_eta": mu[1],
                           "mu_trk": np.array(mu_trk, dtype=float),
                           "L": L,
                           "trk": np.array(trk, dtype=float).reshape(-1, 4),
                           "trk_all": np.array(trk_all, dtype=float).reshape(-1, 6)})
        n_events += 1
    return events_out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in-base", default=IN_BASE)
    ap.add_argument("--masses", type=float, nargs="*", default=None, help="HNL masses in GeV (default: all)")
    ap.add_argument("--files", type=int, default=2, help="MiniAOD files per sample")
    ap.add_argument("--max-events", type=int, default=2000, help="events per mass (-1 = all in --files)")
    ap.add_argument("--out", default="hnl_decay_tracks")
    ap.add_argument("--no-helix", action="store_true", help="match with the raw gen phi (no helix propagation)")
    args = ap.parse_args()
    global HELIX
    HELIX = not args.no_helix

    ROOT.gSystem.Load("libFWCoreFWLite.so")
    ROOT.FWLiteEnabler.enable()
    os.makedirs(args.out, exist_ok=True)

    # one sample per mass: the decay kinematics in the HNL frame do not depend on the coupling
    samples = {}
    for d in sorted(glob.glob(os.path.join(args.in_base, SAMPLE_GLOB))):
        m = sample_mass(os.path.basename(d))
        if m is not None and m not in samples and (args.masses is None or m in args.masses):
            samples[m] = d
    if not samples:
        raise SystemExit(f"no sample found in {args.in_base}")

    results = {}
    for m, d in sorted(samples.items()):
        files = sorted(glob.glob(os.path.join(d, "*.root")))[:args.files]
        print(f"M = {m:g} GeV: {os.path.basename(d)}, {len(files)} file(s)")
        results[m] = read_sample(files, args.max_events)

    # summary table
    lines = ["charged HNL decay products other than the displaced muon, per event",
             f"{'M [GeV]':>8} {'events':>7} {'<N> all':>8} {'<N> |eta|<2.5':>14}"
             + "".join(f" {'<N> pT>' + str(c):>10}" for c in PT_CUTS)
             + "".join(f" {'>=1 pT>' + str(c):>10} {'>=2 pT>' + str(c):>10}" for c in PT_CUTS)]
    for m, evs in sorted(results.items()):
        pts, etas = [e["pt"] for e in evs], [e["eta"] for e in evs]
        acc = [abs(e) < ETA_MAX for e in etas]
        n_all = np.array([len(p) for p in pts])
        n_acc = np.array([a.sum() for a in acc])
        row = f"{m:8g} {len(pts):7d} {n_all.mean():8.2f} {n_acc.mean():14.2f}"
        n_cut = {c: np.array([((p > c) & a).sum() for p, a in zip(pts, acc)]) for c in PT_CUTS}
        row += "".join(f" {n_cut[c].mean():10.2f}" for c in PT_CUTS)
        row += "".join(f" {(n_cut[c] >= 1).mean():10.1%} {(n_cut[c] >= 2).mean():10.1%}" for c in PT_CUTS)
        lines.append(row)
    lines.append("(>=1 pT>0.8: the displaced muon has at least one partner track for a 2-track vertex)")
    lines.append("")
    lines.append("gen displaced muon (HNL daughter)")
    lines.append(f"{'M [GeV]':>8} {'found':>7} {'|eta|<2.5':>10} {'+pT>0.8':>8} {'mean pT':>8}")
    for m, evs in sorted(results.items()):
        mpt = np.array([e["mu_pt"] for e in evs]); meta = np.array([e["mu_eta"] for e in evs])
        found = np.isfinite(mpt); acc = found & (np.abs(meta) < ETA_MAX)
        lines.append(f"{m:8g} {found.mean():7.1%} {acc.mean():10.1%} {(acc & (mpt > IVF_MIN_PT)).mean():8.1%}"
                     f" {np.nanmean(mpt):8.2f}")
    print("\n" + "\n".join(lines))
    with open(os.path.join(args.out, "summary.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")

    # 1) pT of the charged decay products in the tracker acceptance
    fig, ax = plt.subplots()
    for m, evs in sorted(results.items()):
        pts, etas = [e["pt"] for e in evs], [e["eta"] for e in evs]
        pt = np.concatenate([p[abs(e) < ETA_MAX] for p, e in zip(pts, etas)])
        h = ax.hist(pt, bins=np.linspace(0, 10, 51), histtype="step", density=True, label="other tracks, " + stat_label(m, pt))
        mpt = np.array([e["mu_pt"] for e in evs if np.isfinite(e["mu_pt"]) and abs(e["mu_eta"]) < ETA_MAX])
        ax.hist(mpt, bins=np.linspace(0, 10, 51), histtype="step", density=True, ls="--", color=h[2][0].get_edgecolor(),
                label="displaced μ, " + stat_label(m, mpt))
    for c in PT_CUTS:
        ax.axvline(c, ls="--", color="grey")
    ax.set_yscale("log")
    ax.set_xlabel(r"gen $p_T$ of charged HNL decay products, $|\eta| < 2.5$ [GeV]")
    ax.set_ylabel("normalised")
    ax.set_title("solid: other charged tracks, dashed: displaced μ; grey lines: 0.5 and 0.8 GeV (IVF minPt)", fontsize=9)
    ax.legend()
    fig.savefig(os.path.join(args.out, "track_pt.png"), dpi=120, bbox_inches="tight")

    # 2) number of charged decay products per event: all, in acceptance, and in acceptance with pT > 0.8
    for tag, sel, xlabel in (("n_all", lambda p, e: np.ones(len(p), bool), "all"),
                             ("n_acc", lambda p, e: abs(e) < ETA_MAX, r"$|\eta| < 2.5$"),
                             ("n_acc_pt08", lambda p, e: (abs(e) < ETA_MAX) & (p > 0.8), r"$|\eta| < 2.5$, $p_T > 0.8$ GeV")):
        fig, ax = plt.subplots()
        for m, evs in sorted(results.items()):
            pts, etas = [e["pt"] for e in evs], [e["eta"] for e in evs]
            n = np.array([sel(p, e).sum() for p, e in zip(pts, etas)])
            ax.hist(n, bins=np.arange(-0.5, 30.5, 1), histtype="step", density=True, label=stat_label(m, n))
        ax.set_xlabel(f"charged HNL decay products per event (no displaced muon), {xlabel}")
        ax.set_ylabel("fraction of events")
        ax.legend()
        fig.savefig(os.path.join(args.out, f"{tag}.png"), dpi=120, bbox_inches="tight")
    reco_plots(results, args.out)
    print(f"plots and summary.txt / summary_reco.txt in {args.out}/")


def reco_plots(results, out):
    """Reco side of the gen tracks with pT > IVF_MIN_PT, |eta| < ETA_MAX: matched, with track details, >= IVF_MIN_HITS hits."""
    lines = [f"gen tracks with pT > {IVF_MIN_PT} GeV, |eta| < {ETA_MAX} (HNL decay products, not the displaced muon)",
             f"{'M [GeV]':>8} {'tracks':>7} {'matched':>8} {'+details':>9} {'+hits>=' + str(IVF_MIN_HITS):>10}"
             f" {'events >=1 usable':>18}",
             ]
    for m, evs in sorted(results.items()):
        trk = np.concatenate([e["trk"] for e in evs]) if evs else np.zeros((0, 4))
        usable = lambda t: (t[:, 0] > 0) & (t[:, 1] > 0) & (t[:, 2] >= IVF_MIN_HITS)
        n = max(len(trk), 1)
        ev_ok = np.mean([usable(e["trk"]).any() for e in evs]) if evs else 0
        lines.append(f"{m:8g} {len(trk):7d} {(trk[:, 0] > 0).sum() / n:8.1%} {((trk[:, 0] > 0) & (trk[:, 1] > 0)).sum() / n:9.1%}"
                     f" {usable(trk).sum() / n:10.1%} {ev_ok:18.1%}")
    lines.append("usable = reco-matched, with track details, >= 6 hits: the IVF can use it (if its 3D IP passes the seed/cluster cuts)")
    lines.append("events >=1 usable: the displaced muon has at least one partner track for a 2-track vertex")
    print("\n" + "\n".join(lines))
    with open(os.path.join(out, "summary_reco.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")

    # per-event efficiency vs the HNL decay length: the displaced muon AND at least one other HNL track are matched
    # denominator: gen displaced muon with pT > MU_PT_MIN, |eta| < MU_ETA_MAX
    matched = lambda t: t[..., 0] > 0
    usable = lambda t: (t[..., 0] > 0) & (t[..., 1] > 0) & (t[..., 2] >= IVF_MIN_HITS)
    centers = 0.5 * (L_BINS[1:] + L_BINS[:-1])
    for tag, ylabel, fn in (("event_eff_matched_vs_L", "fraction of events: μ and ≥ 1 other track reco-matched", matched),
                            ("event_eff_usable_vs_L",
                             f"fraction of events: μ and ≥ 1 other track usable\n(matched, details, hits ≥ {IVF_MIN_HITS})", usable)):
        fig, ax = plt.subplots()
        for m, evs in sorted(results.items()):
            den = [e for e in evs if np.isfinite(e["mu_pt"]) and e["mu_pt"] > MU_PT_MIN and abs(e["mu_eta"]) < MU_ETA_MAX]
            L = np.array([e["L"] for e in den])
            ok = np.array([bool(fn(e["mu_trk"])) and bool(fn(e["trk"]).any()) for e in den])
            idx = np.digitize(L, L_BINS) - 1
            n = np.array([(idx == b).sum() for b in range(len(centers))])
            frac = np.array([ok[idx == b].mean() if n[b] else np.nan for b in range(len(centers))])
            err = np.sqrt(frac * (1 - frac) / np.maximum(n, 1))            # binomial error
            ax.errorbar(centers, frac, xerr=0.5 * np.diff(L_BINS), yerr=err, fmt="o",
                        label=f"M = {m:g} GeV (N = {len(den)}, total = {ok.mean() if len(ok) else 0:.2f})")
        ax.set_xlabel(r"gen HNL $L_{xyz}$ [cm]")
        ax.set_ylabel(ylabel)
        ax.set_ylim(0, 1.05)
        ax.set_title(f"denominator: gen displaced μ with pT > {MU_PT_MIN:g} GeV, |η| < {MU_ETA_MAX}", fontsize=10)
        ax.legend()
        fig.savefig(os.path.join(out, f"{tag}.png"), dpi=120, bbox_inches="tight")

    # cutflow vs the HNL decay length, one plot per mass: each step is applied on top of the previous ones
    # denominator as the notebook SV efficiency: gen displaced muon with pT > MU_PT_MIN, |eta| < MU_ETA_MAX, reco-matched
    steps = [("≥ 1 gen partner: pT > 0.8, |η| < 2.5", lambda e: len(e["trk"]) > 0),
             ("+ ≥ 1 partner reco-matched", lambda e: bool(matched(e["trk"]).any())),
             (f"+ μ and partner usable (reco pT > {IVF_MIN_PT}, details, hits ≥ {IVF_MIN_HITS})",
              lambda e: bool(usable(e["mu_trk"])) and bool((usable(e["trk_all"]) & (e["trk_all"][:, 5] > IVF_MIN_PT)).any()))]
    cut_lines = ["cutflow (events, cumulative), denominator: gen displaced muon pT > "
                 f"{MU_PT_MIN:g} GeV, |eta| < {MU_ETA_MAX}, reco-matched, L_xyz < {L_BINS[-1]:g} cm"]
    for m, evs in sorted(results.items()):
        den = [e for e in evs if np.isfinite(e["mu_pt"]) and e["mu_pt"] > MU_PT_MIN and abs(e["mu_eta"]) < MU_ETA_MAX
               and bool(matched(e["mu_trk"])) and e["L"] < L_BINS[-1]]
        L = np.array([e["L"] for e in den])
        idx = np.digitize(L, L_BINS) - 1
        n = np.array([(idx == b).sum() for b in range(len(centers))])
        passed = np.ones(len(den), bool)
        fig, ax = plt.subplots()
        cut_lines.append(f"M = {m:g} GeV: denominator {len(den)} events")
        for k, (name, cut) in enumerate(steps):
            passed = passed & np.array([cut(e) for e in den], dtype=bool)
            frac = np.array([passed[idx == b].mean() if n[b] else np.nan for b in range(len(centers))])
            err = np.sqrt(frac * (1 - frac) / np.maximum(n, 1))
            ax.errorbar(centers + (k - 1) * 0.4, frac, xerr=0.5 * np.diff(L_BINS), yerr=err, fmt="o",
                        label=f"{name} ({passed.mean() if len(den) else 0:.2f})")
            cut_lines.append(f"   {name:<48s} {passed.mean() if len(den) else 0:6.1%}   per bin: "
                             + "  ".join(f"{x:5.1%}" if np.isfinite(x) else "  -  " for x in frac))
        ax.set_xlabel(r"gen HNL $L_{xyz}$ [cm]")
        ax.set_ylabel("fraction of events (cumulative)")
        ax.set_ylim(0, 1.05)
        ax.set_title(f"M = {m:g} GeV, N = {len(den)}; denominator: gen μ pT > {MU_PT_MIN:g} GeV, |η| < {MU_ETA_MAX}, "
                     "reco-matched", fontsize=9)
        ax.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.15), ncol=1)   # below the axes: no overlap
        fig.savefig(os.path.join(out, f"cutflow_M{m:g}.png"), dpi=120, bbox_inches="tight")
    cut_lines.append("per bin: L_xyz bins " + ", ".join(f"{a:g}-{b:g}" for a, b in zip(L_BINS[:-1], L_BINS[1:])) + " cm")
    print("\n" + "\n".join(cut_lines))
    with open(os.path.join(out, "summary_reco.txt"), "a") as f:
        f.write("\n" + "\n".join(cut_lines) + "\n")

    # number of hits and pixel hits of the matched tracks
    for col, tag, xlabel, line in ((2, "track_hits", "number of tracker hits (matched reco track)", IVF_MIN_HITS),
                                   (3, "track_pixel_hits", "number of pixel hits (matched reco track)", None)):
        fig, ax = plt.subplots()
        for m, evs in sorted(results.items()):
            trk = np.concatenate([e["trk"] for e in evs])
            x = trk[trk[:, 0] > 0, col]
            ax.hist(x, bins=np.arange(-0.5, 35.5, 1), histtype="step", density=True, label=stat_label(m, x))
        if line is not None:
            ax.axvline(line - 0.5, ls="--", color="grey")
        ax.set_xlabel(xlabel)
        ax.set_ylabel("normalised")
        if line is not None:
            ax.set_title(f"dashed: IVF minHits = {line}", fontsize=10)
        ax.legend()
        fig.savefig(os.path.join(out, f"{tag}.png"), dpi=120, bbox_inches="tight")


if __name__ == "__main__":
    main()
