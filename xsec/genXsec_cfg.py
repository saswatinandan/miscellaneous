# Copied from https://github.com/cms-sw/xsecdb/blob/master/scripts/xsec_calc_auto/genXsec_cfg.py
# Usage: cmsRun genXsec_cfg.py inputFiles=file:a.root,file:b.root maxEvents=-1
#    or: cmsRun genXsec_cfg.py inputFiles_load=files.txt maxEvents=-1
import FWCore.ParameterSet.Config as cms
from FWCore.ParameterSet.VarParsing import VarParsing
options = VarParsing ('analysis')
options.parseArguments()
process = cms.Process('XSec')

process.maxEvents = cms.untracked.PSet(
    input = cms.untracked.int32(options.maxEvents)
)

process.load('FWCore.MessageService.MessageLogger_cfi')
process.MessageLogger.cerr.FwkReport.reportEvery = 100000

secFiles = cms.untracked.vstring() 
process.source = cms.Source ("PoolSource",
    fileNames = cms.untracked.vstring(options.inputFiles), 
    secondaryFileNames = secFiles)
process.xsec = cms.EDAnalyzer("GenXSecAnalyzer")
# private samples reuse run/lumi/event numbers: without this, cmsRun skips most events as duplicates
process.source.duplicateCheckMode = cms.untracked.string('noDuplicateCheck')

process.ana = cms.Path(process.xsec)
process.schedule = cms.Schedule(process.ana)
