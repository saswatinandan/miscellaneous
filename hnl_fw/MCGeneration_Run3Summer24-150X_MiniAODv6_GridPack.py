#! /usr/bin/env python3

import os
import sys
import pwd
import getpass
import argparse
import subprocess

CMSSW1 = 'CMSSW_14_0_21_patch2'
CMSSW2 = 'CMSSW_14_0_21_patch4'
CMSSW3 = 'CMSSW_15_0_15'

# CMS Commands
CMSCommand1 = 'source /cvmfs/cms.cern.ch/cmsset_default.sh'
CMSCommand2 = 'export SCRAM_ARCH=el8_amd64_gcc12'
CMSCommand3 = 'eval `scram runtime -sh`'
CMSRel = 'scram project CMSSW'

# Remote-side templates which modify the Step1 and Step2 cmsRun configuration files right after cmsDriver.py generates them
# These templates will run inside the Bash job on the Condor worker node
# "__CONFIGFILE1__" / "__CONFIGFILE2__" / "__GRIDPACK__" are substituted with their literal values before being written into the Bash script
ModifyConfigFile1Template = r'''python3 - "__CONFIGFILE1__" "__GRIDPACK__" <<'PYEOF'
import sys, os
ConfigFile1 = sys.argv[1]
GridPack = sys.argv[2]
Inserted = False
with open(ConfigFile1) as INCFG1, open(ConfigFile1 + '.tmp', 'w') as TMPOUT1:
	for Line in INCFG1:
		InputLine1 = Line.rstrip('\n')
		if (not Inserted) and '# Output definition' in InputLine1:
			TMPOUT1.write('# This populates the random seeds differently each time\n')
			TMPOUT1.write('import os\n')
			TMPOUT1.write("JobID = int(os.environ.get('ClusterID', 0)) * 100000 + int(os.environ.get('ProcessID', 0))\n")
			TMPOUT1.write('from IOMC.RandomEngine.RandomServiceHelper import RandomNumberServiceHelper\n')
			TMPOUT1.write('randSvc = RandomNumberServiceHelper(process.RandomNumberGeneratorService)\n')
			TMPOUT1.write('randSvc.populate()\n')
			TMPOUT1.write('process.RandomNumberGeneratorService.generator.initialSeed = cms.untracked.uint32(1000 + (JobID % 900000000))\n')
			TMPOUT1.write('\n')
			TMPOUT1.write('# Getting the path to the current directory in order to add it to the GridPack name later\n')
			TMPOUT1.write('cwd = os.getcwd()\n')
			TMPOUT1.write("GPACK = os.path.join(cwd, '" + GridPack + "')\n")
			TMPOUT1.write('\n')
			Inserted = True
		if "args = cms.vstring('GridPack')," in InputLine1:
			InputLine1 = InputLine1.replace("'GridPack'", 'GPACK')
		TMPOUT1.write(InputLine1 + '\n')
if not Inserted:
	sys.exit('Error: Could not find the insertion point in ' + ConfigFile1 + '!')
os.replace(ConfigFile1 + '.tmp', ConfigFile1)
PYEOF'''

ModifyConfigFile2Template = r'''python3 - "__CONFIGFILE2__" <<'PYEOF'
import sys, os
ConfigFile2 = sys.argv[1]
with open(ConfigFile2) as INCFG2, open(ConfigFile2 + '.tmp', 'w') as TMPOUT2:
	for Line in INCFG2:
		InputLine2 = Line.rstrip('\n')
		if "process.mixData.input.fileNames = cms.untracked.vstring(['PileupFiles'])" in InputLine2:
			TMPOUT2.write('import subprocess\n')
			TMPOUT2.write('PileupFiles = subprocess.check_output([\n')
			TMPOUT2.write("\t'dasgoclient',\n")
			TMPOUT2.write("\t'-query=file dataset=/Neutrino_E-10_gun/RunIIISummer24PrePremix-Premixlib2024_140X_mcRun3_2024_realistic_v26-v1/PREMIX'\n")
			TMPOUT2.write('], universal_newlines=True).splitlines()\n')
			TMPOUT2.write('process.mixData.input.fileNames = cms.untracked.vstring(PileupFiles)\n\n')
		else:
			TMPOUT2.write(InputLine2 + '\n')
os.replace(ConfigFile2 + '.tmp', ConfigFile2)
PYEOF'''

# HNL in Exotica
EOSURL = 'root://eoscms.cern.ch'
ExoEOS = '/eos/cms/store/group/phys_exotica/HNL/Run3'

# All GridPacks currently use the same hadronizer fragment
Fragment = 'PythiaFragment_LHEProducer_ConcurrentHadronizer.py'

# Where GridPack tarballs live on EOS, organized into order-specific subdirectories (LO, NLO, ...),
# each of which in turn contains a "displaced" subdirectory holding the actual tarballs
GridPacksRoot = f'{ExoEOS}/gridpacks'

# Name of the subdirectory inside each order-specific directory that holds the GridPack tarballs
GridPackSubdir = 'displaced'

# Proxies with less than this much validity left get renewed
MinProxyValidityDays = 3
RenewedProxyValidity = '192:00'

def outputfileexist(outputfile):

    command = (
        f'xrdfs {EOSURL} stat '
        f'{outputfile}*'
    )

    result = subprocess.run(
        command,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return result.returncode == 0

def GetUserHomeDir(UserName):
	try:
		return pwd.getpwnam(UserName).pw_dir
	except KeyError:
		sys.exit(f'Error: No such user "{UserName}"; cannot locate their home directory.')

def GetDefaultProxyDir(UserName):
	# Jobs submitted from an lxplus login node are actually handled by a remote HTCondor access point.
	# That access point's SHADOW does not have access to login node's local /tmp (e.g. /tmp/x509up_u<uid>) so requiring the access point to read from /tmp results in "No such file or directory".
	# AFS (such as the conventional "private" subdirectory of the user's home) is visible from every CERN host, including the access point, so the proxy is kept there instead.
	return os.path.join(GetUserHomeDir(UserName), 'private')

def FindUserProxy(UserName, ProxyDir):
	# Locating UserName's x509 proxy inside ProxyDir.
	try:
		TargetUID = pwd.getpwnam(UserName).pw_uid
	except KeyError:
		sys.exit(f'Error: No such user "{UserName}"; cannot locate their x509 proxy.')

	try:
		Entries = os.listdir(ProxyDir)
	except OSError:
		return None  # ProxyDir doesn't exist (yet) or isn't readable; treat as "no proxy found".

	Candidates = []
	for FileName in Entries:
		if not FileName.startswith('x509up'):
			continue
		FullPath = os.path.join(ProxyDir, FileName)
		try:
			if os.stat(FullPath).st_uid == TargetUID:
				Candidates.append(FullPath)
		except OSError:
			continue

	if not Candidates:
		return None

	# If more than one proxy is owned by this user (unusual), use the most recently created/renewed one
	Candidates.sort(key=os.path.getmtime, reverse=True)
	return Candidates[0]

def GetProxyRemainingSeconds(ProxyPath):
	# Return how many seconds of validity ProxyPath has left
	try:
		TimeLeft = subprocess.check_output(
			['voms-proxy-info', '-file', ProxyPath, '-timeleft'],
			universal_newlines=True, stderr=subprocess.DEVNULL
		).strip()
		return int(TimeLeft)
	except (subprocess.CalledProcessError, OSError, ValueError):
		return None

def EnsureValidProxy(UserName):
	# Making sure UserName has an x509 proxy valid for at least MinProxyValidityDays, renewing (or creating) it with voms-proxy-init otherwise
	ProxyDir = GetDefaultProxyDir(UserName)
	if not os.path.isdir(ProxyDir):
		os.makedirs(ProxyDir, mode=0o700, exist_ok=True)

	ProxyPath = FindUserProxy(UserName, ProxyDir)
	RemainingSeconds = GetProxyRemainingSeconds(ProxyPath) if ProxyPath else None
	MinRemainingSeconds = MinProxyValidityDays * 24 * 3600

	if ProxyPath and RemainingSeconds is not None and RemainingSeconds >= MinRemainingSeconds:
		return ProxyPath  # Already valid for long enough; nothing to do

	if ProxyPath and RemainingSeconds is not None:
		RemainingDays = RemainingSeconds / 86400
		print(f'Your x509 proxy is only valid for {RemainingDays:.1f} more day(s) '
				f'(less than the {MinProxyValidityDays}-day minimum); renewing it now.')
	elif ProxyPath:
		print(f'Could not determine the remaining validity of your x509 proxy ({ProxyPath}); renewing it now.')
	else:
		print(f'No x509 proxy found for "{UserName}" in {ProxyDir}; creating one now.')

	RenewCmd = ['voms-proxy-init', '--rfc', '--voms', 'cms', '-valid', RenewedProxyValidity,
				'--out', ProxyPath or os.path.join(ProxyDir, 'x509up')]
	try:
		subprocess.run(RenewCmd, check=True)
	except subprocess.CalledProcessError as Err:
		sys.exit(f'Error: Failed to generate/renew the x509 proxy for "{UserName}" ({Err}).')

	NewProxyPath = ProxyPath or FindUserProxy(UserName, ProxyDir)
	if not NewProxyPath:
		sys.exit(f'Error: voms-proxy-init reported success, but no proxy could be found for '
					f'"{UserName}" in {ProxyDir} afterwards.')
	return NewProxyPath

def ParseGridPackList(ListFile):
	# Reading the GridPack list file: one entry per line, with 4 whitespace-separated fields each: GridPack NumberofJobs NumberofEvents EventContent
	Entries = []
	try:
		with open(ListFile) as LIST:
			for LineNumber, Line in enumerate(LIST, start=1):
				Stripped = Line.strip()
				if not Stripped or Stripped.startswith('#'):
					continue

				Fields = Stripped.split()
				if len(Fields) != 4:
					sys.exit(f'Error: {ListFile}:{LineNumber}: expected 4 fields '
								f'(GridPack NumberofJobs NumberofEvents EventContent), got {len(Fields)}: "{Stripped}"')

				GridPack, NumberofJobsStr, NumberofEventsStr, EventContent = Fields
				try:
					NumberofJobs = int(NumberofJobsStr)
					NumberofEvents = int(NumberofEventsStr)
				except ValueError:
					sys.exit(f'Error: {ListFile}:{LineNumber}: NumberofJobs and NumberofEvents must be integers: "{Stripped}"')

				Entries.append((GridPack, NumberofJobs, NumberofEvents, EventContent))
	except OSError as Err:
		sys.exit(f'Error: Could not read GridPack list file {ListFile} ({Err})')

	return Entries

def DetermineOrder(GridPack):
	# The perturbative order is taken from the GridPack's own name
	Fields = GridPack.split('_')
	if 'NLO' in Fields:
		return 'NLO'
	elif 'LO' in Fields:
		return 'LO'
	return None

def GridPackExistsOnEOS(Order, GridPack):
	# Checking that GridPack actually exists under its order-specific EOS subdirectory before doing anything else
	GPFullPath = f'{GridPacksRoot}/{Order}/{GridPackSubdir}/{GridPack}'
	try:
		subprocess.run(['xrdfs', EOSURL, 'stat', GPFullPath], check=True,
						stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		return True
	except (subprocess.CalledProcessError, OSError):
		return False

def Process(NumberofJobs, NumberofEvents, Fragment, GridPack, Order, EventContent, UserProxy):
	print('Running:', NumberofJobs, NumberofEvents, Order, GridPack)

	if NumberofJobs <= 0 or NumberofEvents <= 0:
		sys.exit('Error: NumberofJobs and NumberofEvents must be positive!')

	# HNL subdirectories in Exotica
	Results = f'{ExoEOS}/Results'
	GridPacks = f'{GridPacksRoot}/{Order}/{GridPackSubdir}'
	GPFullPath = f'{GridPacks}/{GridPack}'

	# Number of events per job (used in cmsDriver command)
	NEpJ = NumberofEvents // NumberofJobs
	if NEpJ <= 0:
		sys.exit('Error: NumberofEvents must be greater than or equal to NumberofJobs!')

	Parts = GridPack.split('_')
	Mass = Parts[2].replace('-', '')
	Coupling = Parts[3].replace('V-', 'V')
	Flavour = Parts[4]
	Name = f'M-HeavyNeutrino_lljj_{Mass}_{Coupling}_{Flavour}_{Order}'

	if EventContent == 'MiniAOD':
		Name = f'{Name}_Run3Summer24-150X_MiniAODv6'
		Results = f'{Results}/MiniAOD/{Order}/{Name}'
	elif EventContent == 'NanoGEN':
		Name = f'{Name}_Run3Summer24-140X_NanoGEN'
		Results = f'{Results}/NanoGen/{Order}/{Name}'
	else:
		print('Error: Wrong EventContent, try again! (MiniAOD or NanoGEN)')
		return
		
	if ( outputfileexist(os.path.join(Results,Name)) ):
		print(f"Output already exists: {Name} in {Results}")
		return

        # Relative local paths
	TopDir = os.getcwd()
	Fragments = f'{TopDir}/Fragments'
	FragmentFullPath = f'{Fragments}/{Fragment}'

	# Subdirectories
	LogDir = f'{TopDir}/{Name}/LogFiles'
	Logs = f'{LogDir}/Logs'
	Errors = f'{LogDir}/Errors'
	Outs = f'{LogDir}/Outs'

	# Create needed directories
	def mkpath(path):
		if not os.path.exists(path):
			os.makedirs(path, mode=0o755, exist_ok=True)

	mkpath(Name)
	mkpath(LogDir)
	mkpath(Logs)
	mkpath(Errors)
	mkpath(Outs)

	# Check that needed subdirectories exist
	if not all(os.path.exists(iP) for iP in [Name, LogDir, Logs, Errors, Outs]):
		sys.exit('Error: A required directory is missing! (Exiting ...)')

	# The CMSSW release areas and cmsRun configuration files are created on the remote Condor worker node
	# The generator fragment needs to be checked locally, since it must be shipped to the worker node
	if not os.path.exists(FragmentFullPath):
		sys.exit(f'Error: Fragment {Fragment} not found in {Fragments}!')

	ConfigFile1 = f'{Name}_Step1_cfg.py'
	ConfigFile2 = f'{Name}_Step2_cfg.py'
	ConfigFile3 = f'{Name}_Step3_cfg.py'
	ConfigFile4 = f'{Name}_Step4_cfg.py'

	PileUpInput = 'PileupFiles'

	# cmsDriver.py commands that create the cmsRun Configuration Files (run remotely, inside the Bash script)
	if EventContent == 'MiniAOD':
		CmsDriverCfg1 = f'cmsDriver.py Configuration/GenProduction/python/{Fragment} --fileout file:Output1 --mc --eventcontent RAWSIM,LHE --datatier GEN-SIM,LHE --conditions 140X_mcRun3_2024_realistic_v26 --beamspot DBrealistic --step LHE,GEN,SIM --nThreads 8 --geometry DB:Extended --era Run3_2024 --python_filename {ConfigFile1} --no_exec --customise Configuration/DataProcessing/Utils.addMonitoring -n {NEpJ}'
		CmsDriverCfg2 = f'cmsDriver.py --filein file:Output1 --fileout file:Output2 --mc --eventcontent PREMIXRAW --datatier GEN-SIM-RAW --conditions 140X_mcRun3_2024_realistic_v26 --step DIGI,DATAMIX,L1,DIGI2RAW,HLT:2024v14 --procModifiers premix_stage2 --nThreads 8 --geometry DB:Extended --pileup_input {PileUpInput} --datamix PreMix --era Run3_2024 --python_filename {ConfigFile2} --no_exec --customise Configuration/DataProcessing/Utils.addMonitoring -n -1'
		CmsDriverCfg3 = f'cmsDriver.py --filein file:Output2 --fileout file:Output3 --mc --eventcontent AODSIM --datatier AODSIM --conditions 140X_mcRun3_2024_realistic_v26 --step RAW2DIGI,L1Reco,RECO,RECOSIM --nThreads 8 --geometry DB:Extended --era Run3_2024 --python_filename {ConfigFile3} --no_exec --customise Configuration/DataProcessing/Utils.addMonitoring -n -1'
		CmsDriverCfg4 = f'cmsDriver.py --filein file:Output3 --fileout file:Output4 --mc --eventcontent MINIAODSIM1 --datatier MINIAODSIM --conditions 150X_mcRun3_2024_realistic_v2 --step PAT --nThreads 8 --geometry DB:Extended --era Run3_2024 --python_filename {ConfigFile4} --no_exec --customise Configuration/DataProcessing/Utils.addMonitoring -n -1'
	elif EventContent == 'NanoGEN':
		CmsDriverCfg1 = f'cmsDriver.py Configuration/GenProduction/python/{Fragment} --fileout file:NanoGen.root --mc --eventcontent NANOAODGEN --datatier NANOAOD --conditions 140X_mcRun3_2024_realistic_v26 --beamspot DBrealistic --step LHE,GEN,NANOGEN --nThreads 8 --geometry DB:Extended --era Run3_2024 --python_filename {ConfigFile1} --no_exec --customise Configuration/DataProcessing/Utils.addMonitoring -n {NEpJ}'

	ModifyConfigFile1Cmd = ModifyConfigFile1Template.replace('__CONFIGFILE1__', ConfigFile1).replace('__GRIDPACK__', GridPack)
	if EventContent == 'MiniAOD':
		ModifyConfigFile2Cmd = ModifyConfigFile2Template.replace('__CONFIGFILE2__', ConfigFile2)

	MyJob = f'{Name}.sh'
	MyHTCondor = f'{Name}.jdl'

	# Bash script
	BashLines = []
	BashLines.append('#! /bin/bash')
	BashLines.append('set -e')
	BashLines.append('date')

	if EventContent == 'MiniAOD':
		# Setting up CMS ennvironent and creating CMSSW directories
		BashLines.append(CMSCommand1)
		BashLines.append(CMSCommand2)
		BashLines.append(f'{CMSRel} {CMSSW1}')
		BashLines.append(f'{CMSRel} {CMSSW2}')
		BashLines.append(f'{CMSRel} {CMSSW3}')

		BashLines.append(f'cd {CMSSW1}/src')
		BashLines.append(CMSCommand3)

		# Placing the generator fragment and building
		BashLines.append('mkdir -p Configuration/GenProduction/python')
		BashLines.append(f'cp ../../{Fragment} Configuration/GenProduction/python/')
		BashLines.append('scram b')

		# Creating cmsRun Configuration Files
		BashLines.append(CmsDriverCfg1)

		# Modify Step1 config
		BashLines.append(ModifyConfigFile1Cmd)

		# Transferring gridpack from Exotica
		BashLines.append(f'if xrdfs {EOSURL} stat {GPFullPath} >/dev/null 2>&1; then')
		BashLines.append(f"  echo 'GridPack found: {GridPack}'")
		BashLines.append("  echo 'Copying GridPack to the current directory...'")
		BashLines.append(f"  if ! xrdcp '{EOSURL}/{GPFullPath}' .; then")
		BashLines.append("    echo 'ERROR: Failed to copy GridPack!'")
		BashLines.append('    exit 1')
		BashLines.append('  fi')
		BashLines.append("  echo 'GridPack copied successfully.'")
		BashLines.append('else')
		BashLines.append(f"  echo 'ERROR: GridPack \"{GridPack}\" not found in {GridPacks}'")
		BashLines.append('  exit 1')
		BashLines.append('fi')

		# Starting the generation
		BashLines.append(f'time cmsRun {ConfigFile1}')
		BashLines.append(f'mv Output1 ../../{CMSSW2}/src')
		BashLines.append(f'cd ../../{CMSSW2}/src')
		BashLines.append(CMSCommand3)

		# Creating cmsRun Configuration Files
		BashLines.append(CmsDriverCfg2)

		# Modify Step2 config
		BashLines.append(ModifyConfigFile2Cmd)

		BashLines.append(CmsDriverCfg3)

		BashLines.append(f'time cmsRun {ConfigFile2}')
		BashLines.append('rm -rf Output1')
		BashLines.append(f'time cmsRun {ConfigFile3}')
		BashLines.append('rm -rf Output2')
		BashLines.append(f'mv Output3 ../../{CMSSW3}/src')
		BashLines.append(f'cd ../../{CMSSW3}/src')
		BashLines.append(CMSCommand3)

		# Creating cmsRun Configuration Files
		BashLines.append(CmsDriverCfg4)

		BashLines.append(f'time cmsRun {ConfigFile4}')
		BashLines.append('rm -rf Output3')
		BashLines.append(f'OutputName="{Name}_${{ClusterID}}_${{ProcessID}}.root"')
		BashLines.append('mv Output4 "$OutputName"')

		# Transferring the results to Exotica
		BashLines.append(f'xrdfs {EOSURL} mkdir -p {Results}')
		BashLines.append(f'if ! xrdcp "$OutputName" "{EOSURL}/{Results}/$OutputName"; then')
		BashLines.append("  echo 'ERROR: Failed to copy output ROOT file to EOS Results directory!'")
		BashLines.append('  exit 1')
		BashLines.append('fi')
		BashLines.append("echo 'Output copied successfully to EOS Results directory.'")
		BashLines.append('echo "exit code $1 $(date)"')

	elif EventContent == 'NanoGEN':
		# Setting up CMS ennvironent and creating CMSSW directories
		BashLines.append(CMSCommand1)
		BashLines.append(CMSCommand2)
		BashLines.append(f'{CMSRel} {CMSSW1}')
		BashLines.append(f'cd {CMSSW1}/src')
		BashLines.append(CMSCommand3)

		# Placing the generator fragment and building
		BashLines.append('mkdir -p Configuration/GenProduction/python')
		BashLines.append(f'cp ../../{Fragment} Configuration/GenProduction/python/')
		BashLines.append('scram b')

		# Creating cmsRun Configuration Files
		BashLines.append(CmsDriverCfg1)

		# Modify Step1 config
		BashLines.append(ModifyConfigFile1Cmd)

		# Transferring gridpack from Exotica
		BashLines.append(f'if xrdfs {EOSURL} stat {GPFullPath} >/dev/null 2>&1; then')
		BashLines.append(f"  echo 'GridPack found: {GridPack}'")
		BashLines.append("  echo 'Copying GridPack to the current directory...'")
		BashLines.append(f"  if ! xrdcp '{EOSURL}/{GPFullPath}' .; then")
		BashLines.append("    echo 'ERROR: Failed to copy GridPack!'")
		BashLines.append('    exit 1')
		BashLines.append('  fi')
		BashLines.append("  echo 'GridPack copied successfully.'")
		BashLines.append('else')
		BashLines.append(f"  echo 'ERROR: GridPack \"{GridPack}\" not found in {GridPacks}'")
		BashLines.append('  exit 1')
		BashLines.append('fi')

		# Starting the generation
		BashLines.append(f'time cmsRun {ConfigFile1}')
		BashLines.append(f'OutputName="{Name}_${{ClusterID}}_${{ProcessID}}.root"')
		BashLines.append('mv NanoGen.root "$OutputName"')

		# Transferring the results to Exotica
		BashLines.append(f'xrdfs {EOSURL} mkdir -p {Results}')
		BashLines.append(f'if ! xrdcp "$OutputName" "{EOSURL}/{Results}/$OutputName"; then')
		BashLines.append("  echo 'ERROR: Failed to copy output ROOT file to EOS Results directory!'")
		BashLines.append('  exit 1')
		BashLines.append('fi')
		BashLines.append("echo 'Output copied successfully to EOS Results directory.'")
		BashLines.append('date')

	with open(f'{TopDir}/{Name}/{MyJob}', 'w') as BASH:
		BASH.write('\n'.join(BashLines) + '\n')

	# Condor file
	CondorLines = []
	CondorLines.append('Universe = vanilla')
	CondorLines.append(f'Executable = {Name}.sh')
	CondorLines.append('use_x509userproxy = True')
	CondorLines.append(f'x509userproxy = {UserProxy}')

	# Delegate the proxy once, with its full remaining lifetime
	# Setting this to 0 prevents the schedd/shadow on the access point from re-reading/refreshing HTCondor's default short-lived delegation.
	# This is also why UserProxy must point somewhere network-visible (AFS, via GetDefaultProxyDir) rather than a login node's local /tmp
	CondorLines.append('delegate_job_GSI_credentials_lifetime = 0')
	CondorLines.append('+SingularityImage = "/cvmfs/unpacked.cern.ch/registry.hub.docker.com/cmssw/el8:x86_64"')
	CondorLines.append('Requirements = HasSingularity')
	CondorLines.append('environment = "ClusterID=$(Cluster) ProcessID=$(Process)"')
	CondorLines.append(f'Log = {LogDir}/Logs/$(Cluster)_$(Process).log')
	CondorLines.append(f'Error = {LogDir}/Errors/$(Cluster)_$(Process).err')
	CondorLines.append(f'Output = {LogDir}/Outs/$(Cluster)_$(Process).out')
	CondorLines.append('should_transfer_files = YES')
	CondorLines.append('when_to_transfer_output = ON_EXIT_OR_EVICT')
	CondorLines.append(f'transfer_input_files = {FragmentFullPath}')
	CondorLines.append('request_cpus = 8')
	CondorLines.append('request_memory = 4000')
	CondorLines.append('max_retries = 5')
	CondorLines.append('success_exit_code = 0')
	CondorLines.append('+MaxRuntime = 54000')
	CondorLines.append(f'Queue {NumberofJobs}')

	with open(f'{TopDir}/{Name}/{MyHTCondor}', 'w') as CONDOR:
		CONDOR.write('\n'.join(CondorLines) + '\n')

	# Submitting the jobs
	subprocess.call(f'chmod +x {TopDir}/{Name}/{MyJob}', shell=True)
	subprocess.call(f'chmod +x {TopDir}/{Name}/{MyHTCondor}', shell=True)
	subprocess.call(f'cd {TopDir}/{Name} && condor_submit {MyHTCondor}', shell=True)

# Input arguments
parser = argparse.ArgumentParser()
parser.add_argument('-l', '--list', type=str, dest='ListFile', required=True, help='Text file with one GridPack per line: GridPack NumberofJobs NumberofEvents EventContent')
args = parser.parse_args()

# Username & UserProxy
UserName = getpass.getuser()
UserProxy = EnsureValidProxy(UserName)

Entries = ParseGridPackList(args.ListFile)
if not Entries:
	sys.exit(f'Error: No GridPack entries found in {args.ListFile}!')

for GridPack, NumberofJobs, NumberofEvents, EventContent in Entries:
	# The expected naming convention requires at least 5 underscore-separated fields (see README)
	if len(GridPack.split('_')) < 5:
		print(f'Warning: GridPack "{GridPack}" does not follow the expected naming convention; skipping.')
		continue

	# The perturbative order (LO/NLO) is determined from the GridPack's own name
	Order = DetermineOrder(GridPack)
	if Order is None:
		print(f'Warning: Could not determine the perturbative order (LO/NLO) for GridPack "{GridPack}" from its name; skipping.')
		continue

	# Proceeding only if the GridPack actually exists in its order-specific EOS subdirectory
	if not GridPackExistsOnEOS(Order, GridPack):
		print(f'Warning: GridPack "{GridPack}" not found under {GridPacksRoot}/{Order}/{GridPackSubdir}; skipping.')
		continue

	Process(
		NumberofJobs,
		NumberofEvents,
		Fragment,
		GridPack,
		Order,
		EventContent,
		UserProxy
	)
