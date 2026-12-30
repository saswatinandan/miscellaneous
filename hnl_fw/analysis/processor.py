"""coffea processor for the HNL -> mu + displaced vertex selection on the NanoAOD made by produce_nano.py.

Objects (all cuts in CUTS below, change them there):
  prompt muon    : Muon, tight ID, isolated, small |dxy| / |dz|, pT above the trigger threshold
  displaced muon : Muon, loose ID, |dxy| > 0.02 cm (as the displaced-lepton ID of AN-2018/018), not the prompt one
  SV             : DispJetMuonVtx (EXO displaced IVF vertices linked to muons) linked to the displaced muon;
                   if several, the one with most tracks. Link: DispJetMuonVtx.IVF_muid is a position in the
                   DispJetMuon table, and DispJetMuon.idx is the index in the Muon table. The producer only links
                   PF muons with pT > 5 GeV and an inner track, so softer displaced muons never get an SV.
Output (summed over chunks by coffea):
  sumw[dataset]          sum of genWeight of ALL processed events (for the normalisation)
  cutflow[dataset][cut]  weighted number of events after each cut
  hists[name]            hist.Hist with a "dataset" category axis, filled with genWeight (unnormalised)
"""
import awkward as ak
import hist
import numpy as np
from coffea import processor
from coffea.nanoevents.methods import vector

CUTS = {
    "prompt_mu": {"pt": 25.0, "eta": 2.4, "iso": 0.10, "dxy": 0.005, "dz": 0.1},
    "disp_mu": {"pt": 3.0, "eta": 2.4, "dxy_min": 0.02},
    "sv": {"ntracks_min": 2},
}
CUT_ORDER = ["all", "trigger", "1 prompt mu", ">=1 displaced mu", "SV with displaced mu"]


def _axes():
    return hist.axis.StrCategory([], growth=True, name="dataset", label="dataset")


HISTS = {                                   # name: builder of the variable axis
    "prompt_mu_pt": (lambda: hist.axis.Regular(50, 0, 200, name="x", label=r"prompt $\mu$ $p_T$ [GeV]")),
    "disp_mu_pt": (lambda: hist.axis.Regular(50, 0, 100, name="x", label=r"displaced $\mu$ $p_T$ [GeV]")),
    "disp_mu_dxy": (lambda: hist.axis.Regular(50, -3, 2, name="x", label=r"displaced $\mu$ $\log_{10}|d_{xy}|$ [cm]")),
    "n_sv": (lambda: hist.axis.Integer(0, 6, name="x", label="SVs linked to the displaced muon")),
    "sv_lxy": (lambda: hist.axis.Regular(50, -3, 2.5, name="x", label=r"SV $\log_{10} L_{xy}$ [cm]")),
    "sv_mass": (lambda: hist.axis.Regular(40, 0, 20, name="x", label="SV mass [GeV]")),
    "sv_ntracks": (lambda: hist.axis.Integer(0, 15, name="x", label="SV tracks")),
    "m_l1_sv": (lambda: hist.axis.Regular(50, 0, 200, name="x", label=r"$m(\mu_1, SV)$ [GeV]")),
}


class HNLProcessor(processor.ProcessorABC):
    def __init__(self, triggers=None):
        self.triggers = triggers or {}            # era -> list of HLT paths (from fw.yaml); default HLT_IsoMu24

    def _new_hists(self):
        return {n: hist.Hist(_axes(), build(), storage=hist.storage.Weight()) for n, build in HISTS.items()}

    def process(self, events):
        ds = events.metadata["dataset"]
        era = events.metadata.get("era", "")
        is_mc = "genWeight" in events.fields
        w = events.genWeight if is_mc else ak.ones_like(events.event, dtype=np.float64)
        out = {"sumw": {ds: float(ak.sum(w))}, "cutflow": {ds: {c: 0.0 for c in CUT_ORDER}},
               "hists": self._new_hists()}
        cf = out["cutflow"][ds]
        cf["all"] = float(ak.sum(w))

        # ---- trigger
        paths = [p[4:] for p in self.triggers.get(era, ["HLT_IsoMu24"]) if p[4:] in events.HLT.fields]
        trig = np.zeros(len(events), dtype=bool)
        for p in paths:
            trig = trig | ak.to_numpy(events.HLT[p])
        events, w = events[trig], w[trig]
        cf["trigger"] = float(ak.sum(w))

        # ---- prompt muon
        mu = events.Muon
        mu = ak.with_field(mu, ak.local_index(mu), "idx")
        c = CUTS["prompt_mu"]
        prompt = mu[(mu.pt > c["pt"]) & (abs(mu.eta) < c["eta"]) & mu.tightId & (mu.pfRelIso04_all < c["iso"])
                    & (abs(mu.dxy) < c["dxy"]) & (abs(mu.dz) < c["dz"])]
        sel = ak.num(prompt) == 1
        events, w, mu, prompt = events[sel], w[sel], mu[sel], prompt[sel]
        cf["1 prompt mu"] = float(ak.sum(w))
        l1 = prompt[:, 0]

        # ---- displaced muon (highest pT)
        c = CUTS["disp_mu"]
        disp = mu[(mu.pt > c["pt"]) & (abs(mu.eta) < c["eta"]) & mu.looseId & (abs(mu.dxy) > c["dxy_min"])
                  & (mu.idx != l1.idx)]
        sel = ak.num(disp) >= 1
        events, w, l1, disp = events[sel], w[sel], l1[sel], disp[sel]
        cf[">=1 displaced mu"] = float(ak.sum(w))
        l2 = disp[ak.argmax(disp.pt, axis=1, keepdims=True)][:, 0]

        # ---- SV linked to the displaced muon
        djm = events.DispJetMuon                                    # muons the SV producer considered
        pos = ak.local_index(djm)
        l2_pos = ak.fill_none(ak.firsts(pos[djm.idx == l2.idx]), -1)  # position of l2 in DispJetMuon, -1 if absent
        vtx = events.DispJetMuonVtx
        vtx = vtx[(vtx.IVF_muid == l2_pos) & (vtx.IVF_ntracks >= CUTS["sv"]["ntracks_min"])]
        n_sv = ak.num(vtx)
        h = out["hists"]
        h["n_sv"].fill(dataset=ds, x=ak.to_numpy(n_sv), weight=ak.to_numpy(w))
        sel = n_sv >= 1
        events, w, l1, l2, vtx = events[sel], w[sel], l1[sel], l2[sel], vtx[sel]
        cf["SV with displaced mu"] = float(ak.sum(w))
        sv = vtx[ak.argmax(vtx.IVF_ntracks, axis=1, keepdims=True)][:, 0]

        lxy = np.hypot(sv.IVF_x - events.PV.x, sv.IVF_y - events.PV.y)
        p4_l1 = ak.zip({"pt": l1.pt, "eta": l1.eta, "phi": l1.phi, "mass": l1.mass},
                       with_name="PtEtaPhiMLorentzVector", behavior=vector.behavior)
        p4_sv = ak.zip({"pt": sv.IVF_pt, "eta": sv.IVF_eta, "phi": sv.IVF_phi, "mass": sv.IVF_mass},
                       with_name="PtEtaPhiMLorentzVector", behavior=vector.behavior)
        m_l1_sv = (p4_l1 + p4_sv).mass

        wn = ak.to_numpy(w)
        fill = {"prompt_mu_pt": l1.pt, "disp_mu_pt": l2.pt, "disp_mu_dxy": np.log10(abs(l2.dxy)),
                "sv_lxy": np.log10(np.maximum(lxy, 1e-6)), "sv_mass": sv.IVF_mass, "sv_ntracks": sv.IVF_ntracks,
                "m_l1_sv": m_l1_sv}
        for name, values in fill.items():
            h[name].fill(dataset=ds, x=ak.to_numpy(values), weight=wn)
        return out

    def postprocess(self, accumulator):
        return accumulator
