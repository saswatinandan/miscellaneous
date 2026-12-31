# hnl_fw: MiniAOD → NanoAOD (displaced ID + SV) → coffea analysis, 2024

Five steps. Each step reads only the output of the previous one, and each can run **locally in parallel** or on
**HTCondor** (lxplus). Re-running a step only redoes what is missing.

```
config/<era>/<channel>/samples.yaml ──1 make_metadata.py──> metadata/<era>/<channel>/bkg.json, signal.json (DAS / EOS)
                         ──2 produce_nano.py───> /eos/.../NanoAOD/<era>/<sample>/<MiniAOD file name> (NanoAOD + DispMuon + EXO SV)
                         ──3 make_fileset.py───> filesets/<era>/<channel>.json              (coffea fileset + metadata)
                         ──4 run_analysis.py───> outputs/*.coffea                           (cutflow, histograms)
                         ──5 plot.py───────────> plots/*.png + yields                       (normalised to xsec x lumi)
```

| file | role |
|---|---|
| `config/fw.yaml` | output locations, xrootd, analysis environment; per era: DAS campaign, GlobalTag, cmsDriver era, luminosity, triggers |
| `config/<era>/<channel>/samples.yaml` | samples of one era and channel (mumu, ee, emu = e mu and mu e); now: `config/2024/mumu`. Background: SV analysis note (Table 8) mapped to 2024 (DAS pattern, process, cross section); signal: `eos` path, process `M<mass>_ctau<ctau>mm` |
| `fw/common.py` | config, DAS and metadata helpers (standard library + PyYAML) |
| `scripts/make_metadata.py` | step 1 |
| `scripts/produce_nano.py` | step 2; uses `../produce_nanoaod.py` for the NanoAOD content |
| `scripts/make_fileset.py` | step 3 |
| `analysis/processor.py` | coffea processor (selection, histograms) |
| `scripts/run_analysis.py` | step 4 (local parallel, or condor split / resubmit / merge) |
| `scripts/condor_check.py`, `fw/condor.py` | any condor submission: why jobs failed, resubmit with more memory / time |
| `scripts/plot.py` | step 5 |

## Before the first production: CHECK these
* `config/fw.yaml`, era 2024: GlobalTag `150X_mcRun3_2024_realistic_v2` and `--era Run3_2024`, the same as
  `produce_nanoaod.py`. (The 2022 eras are kept in fw.yaml for later; their GlobalTag / era still need checking:
  MiniAOD made before CMSSW 14_2 needs the `run3_nanoAOD_pre142X` modifier.) Run `--local --test` on one file first.
* `lumi_fb` of each era (LUM POG recommendation) and the triggers.
* `config/2024/mumu/samples.yaml`: the processes are those of the SV analysis note (Table 8, 2018). The Run 3 names
  marked CHECK are not verified: `make_metadata.py --list` shows what DAS finds; fix the pattern of every sample
  reported as `NOTHING in DAS`. The cross sections are the note's **13 TeV** values (W and DY divided by 3 for
  the per-flavour 2024 datasets); replace them with 13.6 TeV values. s-channel and tW single top are `null`
  (the note gives one number for samples that 2024 splits). The electron-channel QCD (EMEnriched, bcToE) is
  commented out. FastSim datasets (`FS_`) are excluded.

## Environments on lxplus
* **Steps 1–3** (DAS, cmsDriver/cmsRun): a CMSSW ≥ 16_0_9 area (el8, contains the EXO SV code):
  ```bash
  cmssw-el8
  cd <CMSSW_16_0_X>/src && cmsenv && cd -
  voms-proxy-init -voms cms -rfc -valid 192:00
  ```
  `condor_submit` is not available inside `cmssw-el8`: write the submit files there (`--no-submit`), then leave the
  container and submit the printed `.sub` files.
* **NanoAOD condor jobs** set up CMSSW themselves on the worker node (`scram project <release>`, cmsDriver +
  `EXTRA_CFG` of `produce_nanoaod.py`, cmsRun, copy to EOS); no CMSSW area or cmsenv is needed to submit. The
  release is `eras.<era>.cmssw` in `fw.yaml` (`CMSSW_16_0_9`). `--local` still needs cmsenv in your shell.
* **Steps 4–5** (coffea): a python with coffea, hist, pyyaml, matplotlib, once:
  ```bash
  python3 -m venv ~/hnlvenv && source ~/hnlvenv/bin/activate && pip install coffea hist pyyaml matplotlib
  ```
  The analysis condor jobs run `settings.analysis_env` of `fw.yaml` (default: this venv).

## Running (from the hnl_fw directory)
```bash
# 1) metadata from DAS
python3 scripts/make_metadata.py --list                 # see what DAS returns, write nothing
python3 scripts/make_metadata.py                        # era 2024, channel mumu -> metadata/2024/mumu/{bkg,signal}.json
# every script takes --era 2024 --channel mumu (the defaults); another channel: add config/2024/<channel>/samples.yaml
python3 scripts/make_metadata.py --only WGtoLNuG --force # after fixing one pattern: redo only that sample

# 2) NanoAOD
python3 scripts/produce_nano.py --local --test --only TTto2L2Nu             # 1 file, 200 events, here
python3 scripts/produce_nano.py --local --workers 4 --only DYto2Mu # 4 cmsRun at a time, here
python3 scripts/produce_nano.py --condor --no-submit    # one job per MiniAOD file, all samples
python3 scripts/produce_nano.py --status                # done / missing per sample
python3 scripts/produce_nano.py --condor                # again: resubmits only missing outputs
python3 scripts/produce_nano.py --condor --signal       # only signal (private MiniAOD on EOS), all masses
python3 scripts/produce_nano.py --condor --mass 3 5     # only signal with M = 3 and 5 GeV
python3 scripts/produce_nano.py --condor --bkg          # only background (--bkg --mass 3: background + M = 3 GeV)
# same options in make_metadata.py and make_fileset.py; none of --signal / --bkg / --mass = signal + background
python3 scripts/condor_check.py work_nano/condor/*.sub   # failed jobs and why (memory / time / transient / unknown)
python3 scripts/condor_check.py work_nano/condor/*.sub --resubmit   # memory x1.5, next JobFlavour, or unchanged
python3 scripts/condor_check.py work_nano/condor/X.sub --cluster 22091874 --output-col 2   # submitted by hand

# 3) fileset
python3 scripts/make_fileset.py                         # -> filesets/2024/mumu.json

# 4) analysis
python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --only TTto2L2Nu --maxchunks 2   # quick test
python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --workers 8                     # local, 8 processes
python3 scripts/run_analysis.py --fileset filesets/2024/mumu.json --condor --files-per-job 10     # condor
python3 scripts/run_analysis.py --resubmit work_ana/condor_2024_mumu                              # missing jobs
python3 scripts/run_analysis.py --merge work_ana/condor_2024_mumu

# 5) plots and yields
python3 scripts/plot.py --input work_ana/condor_2024_mumu/merged.coffea --fileset filesets/2024/mumu.json --log
```

## Notes
* NanoAOD content = `produce_nanoaod.py` of the repository (cmsDriver options and `EXTRA_CFG`: relaxed Muon
  mediumId, `DispMuon` table, EXO displaced SV tables `DispJetMuon/Vtx/Trk` and `DispJetElectron/Vtx/Trk`,
  `GenPart_vx/vy/vz` for signal). Only GlobalTag and era are replaced per era. One config per era /
  signal-or-background; inputs, output, events and threads are set at run time.
* SV ↔ muon link in the analysis: `DispJetMuonVtx.IVF_muid` is a position in `DispJetMuon`, and `DispJetMuon.idx`
  is the index in `Muon`. The producer only links PF muons with pT > 5 GeV.
* Normalisation: weight = genWeight × xsec × lumi / Σ genWeight (Σ over all NanoAOD events processed).
* `metadata/2024/mumu/bkg.json` / `signal.json` store, per sample, the dataset names, events, number of files and the `dasgoclient`
  commands (`das_search`, and `das_files` per dataset), not the file lists. Step 2 runs `das_files` itself when it
  makes the jobs, locally or for condor, and keeps the lists of all samples in one file, `work_nano/filelists.json`,
  so the jobs stay the same for `--status` and resubmission (`--refresh-filelists` asks DAS again).
* Several datasets for one sample (main, `_ext1`, ...): only the one with the most events is used
  (`dataset_choice: largest` in the samples file; `all` adds them all). The others are listed in the metadata
  under `not_used_datasets`.
* Outputs that already exist are never redone; delete a file to redo it. `--test` outputs go to `<nano_out_base>/test/<sample>/`.
* NanoAOD file = same name as its MiniAOD input, in `<nano_out_base>/<nano_out_layout>/` (layout `{era}/{sample}`, e.g.
  `.../NanoAOD/2024/ZZto4L/0021fe87-5dde-4f84-9bc3-e4bf18c20e97.root`). Not per channel: a NanoAOD file is the same
  for mumu, ee and emu (the channel is chosen in the analysis).
* Signal: entries with `eos` instead of `das`; a `*` gives one sample per matching EOS directory. Process
  `M<mass>_ctau<ctau>mm`: cτ from the mass and |V| in the name with Gronau's formula, τ(μ) = 4.49e-12 s (M/GeV)^-5.19
  |V|^-2 (τ(e): 4.15e-12, 5.17), × 0.5 for Majorana (`hnl_type: majorana`, the default).
