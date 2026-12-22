###!/usr/bin/python

import optparse
import configparser
import os
import re
import shlex
import sys
import shutil
import subprocess
import platform
import tarfile
import warnings
import datetime
from math import ceil
# from process_pickler import pickler

import yaml

# Authentication line run before every monitor job in the generated child pipeline.
# Reference CI/CD variables rather than literal secrets: the generated
# monitor-pipeline.yml is a downloadable artifact.
MONITOR_BEFORE_SCRIPT = 'echo "$AUTO_DEVOPS_CERNBOX_PASS" | kinit "$AUTO_DEVOPS_CERNBOX_USER@CERN.CH"'
LOCAL_SITE = 'T2_CH_CERN'
GLOBAL_REDIRECTOR = 'root://cms-xrd-global.cern.ch/'


def retryIO(fn, *args, what='', tries=5, **kwargs):
    """Call fn(*args, **kwargs), retrying on OSError with a growing delay.

    Writes to an EOS FUSE mount occasionally fail with transient errors such as
    [Errno 121] Remote I/O error (often only reported when the file is closed)."""
    import time
    for attempt in range(1, tries + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as e:
            if attempt == tries:
                print('   ERROR: giving up on {} after {} attempts: {}'.format(what or fn.__name__, tries, e))
                raise
            delay = 2 ** attempt
            print('   WARNING: {} failed ({}), retrying in {}s ({}/{})'.format(
                what or fn.__name__, e, delay, attempt, tries - 1))
            time.sleep(delay)


# --- writing into EOS -----------------------------------------------------------------
# Files written through the EOS FUSE mount are flushed asynchronously: close() and a later
# stat() can both succeed on the local cache while the file on the EOS servers ends up empty.
# For paths under /eos we therefore upload with xrdcp (synchronous, reports failures) and
# verify the size on the EOS server itself with xrdfs stat, not through the mount.

def eosHost(path):
    path = os.path.abspath(path)
    if path.startswith('/eos/cms/'):
        return 'eoscms.cern.ch'
    if path.startswith('/eos/user/'):
        return 'eosuser.cern.ch'
    return None


def eosServerSize(path):
    """Size of a file as the EOS server reports it (None if it cannot be determined)."""
    host = eosHost(path)
    if host is None or shutil.which('xrdfs') is None:
        return None
    r = subprocess.run(['xrdfs', host, 'stat', os.path.abspath(path)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    m = re.search(r'^Size:\s+(\d+)', r.stdout, re.M)
    return int(m.group(1)) if (r.returncode == 0 and m) else None


def putFile(local, dst):
    """Copy a local file to dst. Under /eos: xrdcp + server-side size check."""
    expected = os.path.getsize(local)
    if expected == 0:
        print('   ERROR: refusing to write the empty file {}'.format(dst))
        sys.exit(14)
    host = eosHost(dst)
    use_xrd = host is not None and shutil.which('xrdcp') is not None

    def _put():
        if use_xrd:
            r = subprocess.run(['xrdcp', '--force', '--path', '--silent', local,
                                'root://{}/{}'.format(host, os.path.abspath(dst))],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            if r.returncode != 0:
                raise OSError(5, 'xrdcp failed for {}: {}'.format(dst, r.stderr.strip()))
        else:
            shutil.copy(local, dst)
        # the size must be right where it counts: on the server (poll briefly)
        import time
        for _ in range(6):
            size = eosServerSize(dst)
            if size is None:  # not on EOS, or no xrdfs: fall back to the local view
                size = os.path.getsize(dst)
            if size == expected:
                return
            time.sleep(5)
        raise OSError(5, 'size mismatch for {} (server has {} bytes, expected {})'.format(dst, size, expected))
    retryIO(_put, what='writing {}'.format(dst))


def writeText(path, text):
    """Write a text file (via a local temp file, then putFile)."""
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix=os.path.basename(path), delete=False) as f:
        f.write(text)
        tmp = f.name
    try:
        putFile(tmp, path)
    finally:
        os.remove(tmp)


def copyFile(src, dst):
    putFile(src, dst)


def chmodFile(path, mode):
    host = eosHost(path)
    if host is not None and shutil.which('xrdfs') is not None:
        perms = ''.join(c if mode & (1 << (8 - i)) else '-' for i, c in enumerate('rwxrwxrwx'))
        def _chmod():
            r = subprocess.run(['xrdfs', host, 'chmod', os.path.abspath(path), perms],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            if r.returncode != 0:
                raise OSError(5, 'xrdfs chmod failed for {}: {}'.format(path, r.stderr.strip()))
        retryIO(_chmod, what='chmod {}'.format(path))
    else:
        retryIO(os.chmod, path, mode, what='chmod {}'.format(path))


def checkTaskFiles(task_dir):
    """Final check: no file in conf/ may be empty on the EOS server."""
    bad = []
    conf = os.path.join(task_dir, 'conf')
    for name in sorted(os.listdir(conf)):
        p = os.path.join(conf, name)
        size = eosServerSize(p)
        if size is None:
            size = os.path.getsize(p)
        if size == 0:
            bad.append(p)
    if bad:
        print('   ERROR: empty files in the task configuration:\n     ' + '\n     '.join(bad))
        sys.exit(15)


def parse_yaml(filename):
    with open(filename, 'r') as stream:
        loader = getattr(yaml, 'FullLoader', None)
        if loader is not None:
            cfgfile = yaml.load(stream, Loader=loader)
        else:
            cfgfile = yaml.safe_load(stream)
    return cfgfile


class SandboxTarball(object):
    def __init__(self, name=None, mode='w:xz', params=None):
        self.params = params
        self.tarfile = tarfile.open(name=name, mode=mode, dereference=True)
        self.checksum = None
        self.content = None

    def addFiles(self, cfgOutputName=None):
        """
        Add the necessary files to the tarball
        """
        directories = ['python', 'cfipython', 'lib', 'biglib', 'module', 'bin']
        # Note that dataDirs are only looked-for and added under the src/ folder.
        # /data/ subdirs contain data files needed by the code
        # /interface/ subdirs contain C++ header files needed e.g. by ROOT6
        dataDirs = ['data', 'interface', 'python']

        # Tar up whole directories
        for directory in directories:
            fullPath = os.path.join(self.params['TEMPL_CMSSWBASE'], directory)
            print(("Checking directory %s" % fullPath))
            if os.path.exists(fullPath):
                print(("Adding directory %s to tarball" % fullPath))
                self.checkdirectory(fullPath)
                self.tarfile.add(fullPath, directory, recursive=True)

        # Search for and tar up "data" directories in src/
        srcPath = os.path.join(self.params['TEMPL_CMSSWBASE'], 'src')
        for root, _, _ in os.walk(srcPath):
            if os.path.basename(root) in dataDirs:
                directory = root.replace(srcPath, 'src')
                print(("Adding data directory %s to tarball" % root))
                self.checkdirectory(root)
                self.tarfile.add(root, directory, recursive=True)


    def writeContent(self):
        """Save the content of the tarball"""
        self.content = [(int(x.size), x.name) for x in self.tarfile.getmembers()]


    def close(self):
        """
        Calculate the checkum and close
        """
        self.writeContent()
        return self.tarfile.close()

    def printSortedContent(self):
        """
        To be used for diagnostic printouts
        returns a string containing tarball content as a list of files sorted by size
        already formatted for use in a print statement
        """
        sortedContent = sorted(self.content, reverse=True)
        biggestFileSize = sortedContent[0][0]
        ndigits = int(math.ceil(math.log(biggestFileSize+1, 10)))
        contentList = "\nsandbox content sorted by size[Bytes]:"
        for (size, name) in sortedContent:
            contentList += ("\n%" + str(ndigits) + "s\t%s") % (size, name)
        return contentList


    def checkdirectory(self, dir_):
        #checking for infinite symbolic link loop
        try:
            for root, _, files in os.walk(dir_, followlinks=True):
                for file_ in files:
                    os.stat(os.path.join(root, file_))
        except OSError as msg:
            err = '%sError%s: Infinite directory loop found in: %s \nStderr: %s' % \
                    (colors.RED, colors.NORMAL, dir_, msg)
            raise EnvironmentException(err)




class TaskConfig:
    def __init__(self, taskName, cfgfile, initialdir=None):
        # print('Task: {}'.format(taskName))
        common_config = cfgfile['Common']
        task_config = cfgfile[taskName]

        self.task_name = taskName
        self.version = common_config['version']
        self.cmssw_configs = cfgfile['Configuration']
        

        for key, value in list(task_config.items()):
            setattr(self, key, value)
        for key, value in list(common_config.items()):
            if key not in task_config.keys():
                setattr(self, key, value)

        # With --initialdir the whole task tree (conf, logs, sandbox, ...) lives under that
        # directory, so every path derived from task_dir/task_base_dir is absolute there
        rel_base_dir = '{}/{}/'.format(
            common_config['name'],
            common_config['version'])
        root = initialdir if initialdir else ''
        self.task_base_dir = os.path.join(
            root, common_config['name'], common_config['version']) + '/'
        self.task_dir = os.path.join(
            root, common_config['name'], common_config['version'], taskName)
        if 'output_dir_base' in common_config.keys():
            self.output_dir_base = common_config['output_dir_base']
            self.output_dir = '{}/{}/{}/{}'.format(
                common_config['output_dir_base'],
                self.task_name,
                common_config['mode'],
                self.version)
        else:
            self.output_dir_base = None
            self.output_dir = '{}/{}/{}/{}'.format(
                'userOutput',
                rel_base_dir,
                common_config['mode'],
                self.version)
        # absolute directory the jobs write their root files to (a relative output_dir is
        # relative to the job's initialdir)
        self.abs_output_dir = (self.output_dir if os.path.isabs(self.output_dir)
                               else os.path.join(root or os.getcwd(), self.output_dir))
        self.ncpu = common_config['ncpu']
        if 'max_memory' in common_config.keys():
            self.max_memory = common_config['max_memory']
        else:
            self.max_memory = 3000
        self.output_file_name = common_config['output_file_name']
        if 'storage_site' in common_config.keys():
            self.storage_site = common_config['storage_site']
        else:
            self.storage_site = 'T2_CH_CERN'

    def __str__(self):
        return 'task-name {}: version {}'.format(self.task_name, self.version)


def check_substitution_complete(template):
    if('TEMPL_' in template):
        for line in template.split('\n'):
            if 'TEMPL_' in line:
                raise RuntimeError(
                    'Templated argument below not addressed!\n{0}'.format(line))

def getLSs(file_name):
    from subprocess import Popen, PIPE
    lumis = []
    p = Popen('edmFileUtil --eventsInLumis {}'.format(file_name),
              stdout=PIPE,
              shell=True)
    pipe = p.stdout.read()
    lines = pipe.split('\n')
    for line in lines[4:-2]:
        lumis.append(line.split()[1])
    return lumis


def splitFiles(files, splitting_mode, splitting_granularity, max_events=None, max_njobs=None):
    split_files = []
    split_logic = []
    if splitting_mode == 'file_based':
        size = int(splitting_granularity)
        split_files = [files[i:i+size] for i in range(0, len(files), size)]
    elif splitting_mode == 'job_based':
        assert max_njobs is not None, "max_njobs must be provided for job_based splitting"
        njobs = int(min(max_njobs, ceil(len(files)/splitting_granularity)))
        split_files = [[] for _ in range(njobs)]
        for i, file in enumerate(files):
            split_files[i % njobs].append(file)
    elif splitting_mode == 'lumi_based':
        for file_name in files:
            # print file_name
            file_lss = getLSs(file_name)
            for ls in file_lss:
                split_files.append([file_name])
                logic = '1:{}-1:{}'.format(ls, ls)
                split_logic.append(logic)
    elif splitting_mode == 'event_ranges':
        njobs = int(max_events/splitting_granularity)
        for ij in range(0, njobs):
            split_files.append(files)
            split_logic.append(ij*int(splitting_granularity))
    
    # elif splitting_mode == 'EventAwareLumiBased' or splitting_mode == 'Automatic':
    #     pass
    else:
        print('[submission] Splitting-Mode: {} is not implemented! Exiting...'.format(splitting_mode))
        sys.exit(6)
    return split_files, split_logic


def getFilesForDataset(dataset, site=None):
    import time
    from subprocess import Popen, PIPE
    options = ''
    eC = 5
    count = 0
    site_query = ''
    if site is not None:
        site_query = ' and site={}'.format(site)
    query = 'dasgoclient {} --query "file dataset={} {}"'.format(options, dataset, site_query)

    # print query
    while (eC != 0 and count < 3):
        if count != 0:
            print('Sleeping, then retrying DAS')
            time.sleep(100)
        p = Popen(query,
                  stdout=PIPE,
                  universal_newlines=True,
                  shell=True)
        pipe = p.stdout.read()
        tupleP = os.waitpid(p.pid, 0)
        eC = tupleP[1]
        count = count+1
        if eC == 0:
            print("DAS succeeded after", count, "attempts", eC)
            return [filename for filename in pipe.split('\n') if '.root' in filename]
        else:
            print("DAS failed 3 times- I give up")
            return []



def getJobParams(mode, task_conf):
    params = {}
    # if mode in ['NTP', 'L1IN', 'SIMDIGI', 'INFP', 'FP', 'GENSIM']:
    if True:
        input_files = []
        if not task_conf.crab:
            if hasattr(task_conf, 'input_directory'):
                print(('Reading input files from directory: {}'.format(task_conf.input_directory)))
                if "/eos/cms" in task_conf.input_directory:
                    protocol = 'root://eoscms.cern.ch/'
                elif "/eos/user" in task_conf.input_directory:
                    protocol = 'root://eosuser.cern.ch/'
                else:
                    raise ValueError(f"Unknown eos protocol for {task_conf.input_directory}")
                input_files = [protocol+os.path.join(task_conf.input_directory, file_name) for file_name in os.listdir(task_conf.input_directory) if file_name.endswith('.root')]
            elif hasattr(task_conf, 'input_dataset'):
                print(('Reading input files from dataset: {}'.format(task_conf.input_dataset)))
                # input_site: DAS site whose files are used (default T2_CH_CERN); null = every site.
                site = getattr(task_conf, 'input_site', LOCAL_SITE)
                input_files = getFilesForDataset(task_conf.input_dataset, site=site)
                if site != LOCAL_SITE:
                    local_files = set(getFilesForDataset(task_conf.input_dataset, site=LOCAL_SITE))
                    input_files = [f if f in local_files else GLOBAL_REDIRECTOR + f for f in input_files]
            elif hasattr(task_conf, 'input_files'):
                print(('Reading input files : {}'.format(task_conf.input_files)))
                input_files = task_conf.input_files
            else:
                print(('ERROR: no input specified for task: {}'.format(task_conf.task_name)))
                sys.exit(1)
        # Optionally restrict the number of input files (applies to every input type).
        # Sorted first so the selection is reproducible between --create runs.
        if not task_conf.crab and hasattr(task_conf, 'max_files') and int(task_conf.max_files) >= 0:
            input_files = sorted(input_files)
            if len(input_files) > int(task_conf.max_files):
                print('  restricting input to the first {} of {} files (max_files)'.format(
                    int(task_conf.max_files), len(input_files)))
                input_files = input_files[:int(task_conf.max_files)]

        max_events = -1
        # NOTE: this is not considered when submitting tasks without crab...unless the splitting is event_ranges
        if(hasattr(task_conf, 'max_events')):
            max_events = task_conf.max_events

        if not task_conf.crab:
            split_files, split_logic = splitFiles(
                input_files, 
                task_conf.splitting_mode, 
                task_conf.splitting_granularity, 
                max_events,
                getattr(task_conf, 'max_njobs', None))
            n_jobs_max = len(split_files)
            n_jobs = n_jobs_max
            if(hasattr(task_conf, 'max_njobs')):
                n_jobs = min(n_jobs_max, task_conf.max_njobs)

            print('preparing batch submission:')
            print('  # of files: {}'.format(len(input_files)))
            print('  # of jobs: {}'.format(n_jobs))
            params['NJOBS'] = n_jobs
            params['TEMPL_JOBFLAVOR'] = task_conf.job_flavor
            params['INFILES'] = split_files
            params['SEEDS'] = list(range(1, n_jobs+1))
            params['SPLIT'] = split_logic
            if task_conf.splitting_mode == 'event_ranges':
                params['TEMPL_NEVENTS'] = task_conf.splitting_granularity
            elif task_conf.splitting_mode == 'job_based':
                params['TEMPL_NEVENTS'] = int(ceil(task_conf.max_events / n_jobs))
            else:
                params['TEMPL_NEVENTS'] = -1

        else:
            print('preparing crab submission')
            params['TEMPL_NEVENTS'] = max_events

        split_pu_files = []
        if(hasattr(task_conf, 'pu_dataset')):
            pu_files = getFilesForDataset(dataset=task_conf.pu_dataset, site=None)
            pu_splitting_granularity = min(100,  int(len(pu_files)/n_jobs))
            print("# of PU files: {}".format(len(pu_files)))
            print("# PU file per job: {}".format(pu_splitting_granularity))
            split_pu_files, split_pu_logic = splitFiles(files=pu_files,
                                                        splitting_mode='file_based',
                                                        splitting_granularity=pu_splitting_granularity)
            print(len(split_pu_files))
        # the first 2 are compulsory for all modes
        params['PUFILES'] = split_pu_files
        
        params['TEMPL_TASKBASEDIR'] = task_conf.task_base_dir
        params['TEMPL_ABSTASKBASEDIR'] = os.path.join(os.environ["PWD"], task_conf.task_base_dir)
        params['TEMPL_TASKDIR'] = task_conf.task_dir
        params['TEMPL_TASKCONFDIR'] = '{}/conf'.format(task_conf.task_dir)
        params['TEMPL_ABSTASKCONFDIR'] = os.path.join(os.environ["PWD"], params['TEMPL_TASKCONFDIR'])
        params['TEMPL_ABSTASKLOGDIR'] = os.path.join(os.environ["PWD"], params['TEMPL_TASKDIR'], 'logs')
        params['TEMPL_OUTFILE'] = task_conf.output_file_name
        params['TEMPL_OUTDIR'] = task_conf.output_dir
        params['TEMPL_NCPU'] = task_conf.ncpu

        params['TEMPL_MEMORY'] = task_conf.max_memory
        params['TEMPL_SPLITGRANULARITY'] = task_conf.splitting_granularity
        params['TEMPL_SPLITTINGMODE'] = task_conf.splitting_mode
        params['TEMPL_REQUESTNAME'] = task_conf.task_name
        if hasattr(task_conf, 'input_dataset'):
            params['TEMPL_INPUTDATASET'] = task_conf.input_dataset
        params['TEMPL_DATASETTAG'] = '{}_{}'.format(task_conf.task_name, task_conf.version)
        if task_conf.output_dir_base is not None:
            if task_conf.output_dir_base.startswith('/eos/cms'):
                params['TEMPL_CRABOUTDIR'] = task_conf.output_dir_base.split('/eos/cms')[1].replace('/cmst3/', '/group/cmst3/')
            else:
                warnings.warn('For crab submissions, setting the "output_dir_base" defines LFNDirBase which might be wrong!'
                              ' Make sure that the LFNDirBase looks reasonable. Default implementation for "/eos/cms"'
                              ' is defined.')
                params['TEMPL_CRABOUTDIR'] = task_conf.output_dir_base
        if hasattr(task_conf, 'inline_customize'):
            params['TEMPL_CUSTOMIZE'] = '\n'.join(task_conf.inline_customize)
        if hasattr(task_conf, 'storage_site'):
            params['TEMPL_STORAGE'] = task_conf.storage_site

        def get_from_env(variable):
            if variable in os.environ:
                return os.environ[variable]
            else:
                print(("ERROR: {} not found in shell enviroment!".format(variable)))
                sys.exit(11)

        if not task_conf.crab:
            params['TEMPL_SCRAMARCH'] = get_from_env('SCRAM_ARCH')
            params['TEMPL_CMSSWBASE'] = get_from_env('CMSSW_BASE')
            params['TEMPL_CMSSWVERSION'] = get_from_env('CMSSW_VERSION')


    else:
        print('Mode: {} is not implemented! Exiting...'.format(mode))
        sys.exit(4)
    return params


def formatFileList(input_files):
    input_file_names = ['\'{}\''.format(file_name) for file_name in input_files]
    return ',\n'.join(input_file_names)


def createJobSandbox(params):
    sb_tar_name = os.path.join(params['TEMPL_TASKBASEDIR'], 'sandbox.tgz')
    if not os.path.isfile(sb_tar_name):
        print(('--- Creating sandbox tar: {}'.format(sb_tar_name)))
        sb_tar = SandboxTarball(name=sb_tar_name, params=params)
        sb_tar.addFiles()
        sb_tar.close()
    else:
        print(('NOTE: Sandbox tar: {} already exists, reusing it!'.format(sb_tar_name)))

def createJobConfig(mode, params, step_name=None, in_file=None, out_file=None):
    step_name_str = ''
    if step_name:
        step_name_str = f'_{step_name}'
    custom_template_filename = 'templates/jobCustomization_{}_cfg.py'.format(mode)
    default_template_filename = 'templates/jobCustomization_{}_cfg.py'.format('DEFAULT')
    if not os.path.isfile(custom_template_filename):
        custom_template_filename = default_template_filename
    for job_idx in range(0, params['NJOBS']):
        custom_template_file = open(custom_template_filename)
        custom_template = custom_template_file.read()
        custom_template_file.close()
        # root cfg
        
        custom_template = custom_template.replace('TEMPL_ROOTCFG', f'input{step_name_str}_cfg')
        # input files
        file_list = formatFileList(params['INFILES'][job_idx])
        # we override the input file list for steps which are not the first one
        if in_file:
            file_list = formatFileList([in_file])
        custom_template = custom_template.replace('TEMPL_INFILES', file_list)
        if out_file:
            custom_template = custom_template.replace('TEMPL_OUTFILE', out_file)

        # pu files
        if len(params['PUFILES']) != 0:
            pu_file_list = formatFileList(params['PUFILES'][job_idx])
            custom_template = custom_template.replace('TEMPL_PUFILELIST', pu_file_list)

        if params['TEMPL_SPLITTINGMODE'] == 'lumi_based':
            if len(params['SPLIT']) != 0:
                job_logic = params['SPLIT'][job_idx]
                custom_template += 'process.source.lumisToProcess = cms.untracked.VLuminosityBlockRange("{}")\n'.format(job_logic)
        elif params['TEMPL_SPLITTINGMODE'] == 'event_ranges':
            params['TEMPL_FIRSTLUMI'] = 1000+job_idx
            params['TEMPL_SKIPENVETS'] = params['SPLIT'][job_idx]


        custom_template = custom_template.replace('TEMPL_SEED', str(params['SEEDS'][job_idx]*100))

        templs_keys = [key for key in list(params.keys()) if 'TEMPL_' in key]
        for key in templs_keys:
            custom_template = custom_template.replace(key, str(params[key]))

        # we now check that all templated arguments have been addressed
        if('TEMPL_') in custom_template:
            print("*** ERROR: not all the templated arguments of file {} have been addressed!".format(custom_template_filename))
            for line in custom_template.split('\n'):
                if 'TEMPL_' in line:
                    print(line)
            sys.exit(20)

        writeText(os.path.join(params['TEMPL_TASKCONFDIR'], f'job_config{step_name_str}_{job_idx}.py'), custom_template)


def createCondorConfig(mode, params, initialdir=None):
    condor_template_name = 'templates/condorSubmit_{}.sub'.format(mode)
    default_template_name = 'templates/condorSubmit_{}.sub'.format('DEFAULT')
    if not os.path.isfile(condor_template_name):
        condor_template_name = default_template_name
    condor_template_file = open(condor_template_name)
    condor_template = condor_template_file.read()
    condor_template_file.close()
    condor_template = condor_template.replace('TEMPL_NJOBS', str(params['NJOBS']))
    templs_keys = [key for key in list(params.keys()) if 'TEMPL_' in key]
    if "CMSSW_VERSION" in os.environ:
        el_version = os.environ["SCRAM_ARCH"].split('_')[0]
        if "MY.WantOS" in condor_template:
            condor_template = re.sub(r"MY.WantOS\s*=\s*\"el\d+\"", f"MY.WantOS = \"{el_version}\"", condor_template)
        else:
            print("Warning: Could not set MY.WantOS in condor template.")
    for key in templs_keys:
        condor_template = condor_template.replace(key, str(params[key]))

    if initialdir:
        # submit commands must come before 'queue', so put the line at the top
        # (or overwrite an initialdir the template already has)
        initialdir_line = 'initialdir = {}'.format(initialdir)
        if re.search(r'^\s*initialdir\s*=', condor_template, re.I | re.M):
            condor_template = re.sub(r'^\s*initialdir\s*=.*$', lambda m: initialdir_line,
                                     condor_template, flags=re.I | re.M)
        else:
            condor_template = initialdir_line + '\n' + condor_template

    check_substitution_complete(condor_template)
    writeText(os.path.join(params['TEMPL_TASKCONFDIR'], 'condorSubmit.sub'), condor_template)


def createJobExecutable(mode, params):
    run_template_name = 'templates/run_{}.sh'.format(mode)
    default_template_name = 'templates/run_{}.sh'.format('DEFAULT')
    if not os.path.isfile(run_template_name):
        run_template_name = default_template_name
    copyFile(run_template_name, '{}/run.sh'.format(params['TEMPL_TASKCONFDIR']))
    copyFile('templates/copy_files.sh', '{}/copy_files.sh'.format(params['TEMPL_TASKDIR']))
    chmodFile(os.path.join(params['TEMPL_TASKDIR'], 'copy_files.sh'),  0o754)
    copyFile('templates/cmssw_setup.sh', '{}/cmssw_setup.sh'.format(params['TEMPL_TASKBASEDIR']))
    chmodFile(os.path.join(params['TEMPL_TASKBASEDIR'], 'cmssw_setup.sh'),  0o754)
    templs_keys = [key for key in list(params.keys()) if 'TEMPL_' in key]
    params_text = ''
    for key in templs_keys:
        if(key != 'TEMPL_CUSTOMIZE'):
            params_text += '{}={}\n'.format(key.split('_')[1], str(params[key]).encode("unicode_escape").decode())
    writeText(os.path.join(params['TEMPL_TASKCONFDIR'], 'params.sh'), params_text)


def createCrabConfig(mode, params):
    crab_template_name = 'templates/crab_{}.py'.format(mode)
    default_template_name = 'templates/crab_{}.py'.format('DEFAULT')
    if not os.path.isfile(crab_template_name):
        crab_template_name = default_template_name
    crab_template_file = open(crab_template_name)
    crab_template = crab_template_file.read()
    crab_template_file.close()
    templs_keys = [key for key in list(params.keys()) if 'TEMPL_' in key]
    for key in templs_keys:
        crab_template = crab_template.replace(key, str(params[key]))

    if 'TEMPL_CRABOUTDIR' not in templs_keys:
        crab_template_lines = crab_template.split('\n')
        crab_template_lines = [line for line in crab_template_lines if 'outLFNDirBase' not in line]
        crab_template = '\n'.join(crab_template_lines)

    check_substitution_complete(crab_template)
    writeText(os.path.join(params['TEMPL_TASKCONFDIR'], 'crab.py'), crab_template)


def createTaskSetup(task_config, config_file, initialdir=None):
    mode = config_file['Common']['mode']
    pwd = os.environ["PWD"]
    if not os.path.exists(task_config.task_dir):
        print("   creating task directory {}".format(task_config.task_dir))
        retryIO(os.makedirs, task_config.task_dir, what='creating {}'.format(task_config.task_dir))
        retryIO(os.makedirs, task_config.task_dir+'/conf/', exist_ok=True, what='creating conf/')
        retryIO(os.makedirs, task_config.task_dir+'/logs/', exist_ok=True, what='creating logs/')

    if not os.path.exists(task_config.output_dir):
        try:
            os.makedirs(task_config.output_dir)
        except:
            print('   ERROR: output dir {} doesn\'t exist: please create it first!'.format(task_config.output_dir))
            print("Unexpected error:", sys.exc_info()[0])
            print(sys.exit(2))

    # shutil.copy(task_config.cmssw_config, '{}/conf/input_cfg.py'.format(task_config.task_dir))
    
    params = getJobParams(mode, task_config)
    if not task_config.crab:
        # pickler(task_config.cmssw_config, 'input_cfg.py')
        # shutil.move("input_cfg.py", '{}/conf/input_cfg.py'.format(task_config.task_dir))
        # shutil.move("input_cfg.pkl", '{}/conf/input_cfg.pkl'.format(task_config.task_dir))
        previous_step_out_file = None
        out_file = None
        for ic,config in enumerate(task_config.cmssw_configs):
            lastc = (ic == len(task_config.cmssw_configs) - 1)
            step_name = None
            step_name_str_ = ''

            if len(task_config.cmssw_configs) > 1:
                step_name = f'step{ic+1}'
                step_name_str_ = f'_{step_name}'
            
            if not lastc:
                out_file = f'out{step_name_str_}.root'
            else:
                out_file = None

            copyFile(config['cmssw_config'], f'{task_config.task_dir}/conf/input{step_name_str_}_cfg.py')
            createJobConfig(config['mode'], params, step_name, previous_step_out_file, out_file)
            previous_step_out_file = f'file:{out_file}'

        createJobSandbox(params)
        createCondorConfig(mode, params, initialdir)
        createJobExecutable(mode, params)
        checkTaskFiles(task_config.task_dir)
    else:
        # FIXME: should throw an error if more than 1 step used with crab
        copyFile(task_config.cmssw_configs[0]['cmssw_config'], '{}/conf/input_cfg.py'.format(task_config.task_dir))
        createCrabConfig(mode, params)
    return


def safeJobName(task_name):
    """Plain identifier, used for GitLab job names"""
    return re.sub(r'[^A-Za-z0-9_]', '_', task_name)


def getCondorLogDir(task_config):
    """Directory holding the condor user logs (condor.<cluster>.log) of a task."""
    return os.path.abspath(os.path.join(task_config.task_dir, 'logs'))


def condorCommand(args, ssh_host=None, ssh_key=None):
    """
    Run a command (list of arguments) and return (return code, output).
    With ssh_host the command runs on that host (e.g. lxplus.cern.ch) after
    'module load lxbatch/eossubmit': the ssh login uses the Kerberos ticket of this shell
    (GSSAPI, with the ticket delegated so that the remote session has credentials of its own).
    """
    if not ssh_host:
        cmd = args
    else:
        remote = ('if [[ $(type -t module) != function ]]; then . /etc/profile.d/modules.sh; fi; '
                  'module load lxbatch/eossubmit; '
                  + ' '.join(shlex.quote(a) for a in args))
        cmd = ['ssh',
               '-o', 'BatchMode=yes',
               '-o', 'ConnectTimeout=30',
               '-o', 'StrictHostKeyChecking=accept-new',
               '-o', 'GSSAPIAuthentication=yes',
               '-o', 'GSSAPIDelegateCredentials=yes']
        if ssh_key:
            cmd += ['-i', ssh_key, '-o', 'IdentitiesOnly=yes']
        cmd += [ssh_host, 'bash -c ' + shlex.quote(remote)]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)
    return proc.returncode, proc.stdout


def requireEos(path, ssh_host):
    """With ssh the remote host must see the files: they have to be on EOS"""
    if ssh_host and not os.path.abspath(path).startswith('/eos/'):
        print('ERROR: with --ssh-host the task tree must be on EOS (use --initialdir /eos/...), '
              'but {} is not'.format(os.path.abspath(path)))
        sys.exit(13)


def submitTask(sub_name, task_config, schedd=None, ssh_host=None, ssh_key=None):
    """Returns True if the submission succeeded"""
    if task_config.crab:
        # crab is always run locally
        rc, output = condorCommand(['crab', 'submit', '{}/conf/crab.py'.format(task_config.task_dir)])
    else:
        sub_file = os.path.abspath(os.path.join(task_config.task_dir, 'conf', 'condorSubmit.sub'))
        requireEos(sub_file, ssh_host)
        args = ['condor_submit']
        if schedd:
            args += ['-name', schedd]
        args += [sub_file, '-batch-name',
                 '{}_{}_{}'.format(sub_name, task_config.version, task_config.task_name)]
        rc, output = condorCommand(args, ssh_host, ssh_key)
    print(output)
    if rc != 0:
        print('Submission of {} FAILED (exit code {})!'.format(task_config.task_name, rc))
        return False
    return True


def writeMonitorPipeline(task_configs, filename, merge_dir=None, keep_parts=True, cleanup=True,
                         merge_image=None, merge_tags=None, monitor_image=None):
    """Write a GitLab child-pipeline file with one monitor job per submitted task.

    With merge_dir, every task also gets a separate 'merge-<task>' job in a later stage. It runs
    whether the monitor job succeeded or failed (when: always), on its own image/tags (merge_image,
    merge_tags) since hadd is not available on the monitor image. It hadds the task's output into
    <merge_dir>/<version>/<task>.root and (cleanup) removes the task's conf/ and logs/ directories."""
    # Image strings are written to the YAML as-is, so '$MY_IMAGE_VAR' is expanded by GitLab
    # (project/group CI variable) when the child pipeline runs.
    monitor_image = (monitor_image or os.environ.get('MONITOR_IMAGE')
                     or 'gitlab-registry.cern.ch/cms-cloud/cmssw-docker/al8-cms:latest')
    merge_image = merge_image or os.environ.get('MERGE_IMAGE')
    jobs = {'default': {'before_script': [MONITOR_BEFORE_SCRIPT]}}
    if merge_dir:
        jobs['stages'] = ['monitor', 'merge']
    n_jobs = 0
    for task in task_configs:
        if task.crab:
            continue  # monitored differently (crab status)
        job = {
            'tags': ['k8s-cvmfs'],
            'image': monitor_image,
            'timeout': '5d',
            'variables': {
                'TASK': task.task_name,
                'CONDOR_LOG_DIR': getCondorLogDir(task),
            },
            'script': ['bash scripts/monitor_condor.sh "$CONDOR_LOG_DIR"'],
            # exit code 1 = some condor jobs failed/aborted: show the job as a warning (orange),
            # not as an error. Any other failure (e.g. the 1h timeout) is still an error.
            'allow_failure': {'exit_codes': [1]},
        }
        if merge_dir:
            job['stage'] = 'monitor'
        jobs['monitor-{}'.format(safeJobName(task.task_name))] = job
        if merge_dir:
            stem = os.path.splitext(os.path.basename(task.output_file_name))[0]
            jobs['merge-{}'.format(safeJobName(task.task_name))] = {
                'stage': 'merge',
                'needs': ['monitor-{}'.format(safeJobName(task.task_name))],
                'when': 'always',  # also after a failed/timed-out monitor job
                'tags': merge_tags or ['cern-nextgen-gpu'],
                'image': merge_image or monitor_image,
                'timeout': '3h',
                'variables': {
                    'TASK': task.task_name,
                    'CONDOR_LOG_DIR': getCondorLogDir(task),
                    'TASK_DIR': os.path.abspath(task.task_dir),
                    'OUTPUT_DIR': task.abs_output_dir,
                    'OUTPUT_PATTERN': '{}*.root'.format(stem),
                    'MERGED_FILE': os.path.join(merge_dir, task.version, '{}.root'.format(task.task_name)),
                    'KEEP_PARTS': '1' if keep_parts else '0',
                    'CLEANUP': '1' if cleanup else '0',
                },
                'script': ['bash scripts/postprocess_condor.sh'],
                # exit code 10 = partial merge because some condor jobs failed: warning only
                'allow_failure': {'exit_codes': [10]},
            }
        n_jobs += 1
    if n_jobs == 0:  # a child pipeline with no jobs is an error
        jobs['nothing-to-monitor'] = {'script': ['echo "no condor tasks submitted"']}
        if merge_dir:
            jobs['nothing-to-monitor']['stage'] = 'monitor'
    with open(filename, 'w') as f:
        yaml.safe_dump(jobs, f, default_flow_style=False, sort_keys=False)
    print('   wrote {} with {} monitor job(s)'.format(filename, n_jobs))


def getCondorCluster(task_config):
    # clusterId = 529700
    condorLogs = [x for x in os.listdir(os.path.join(task_config.task_dir, 'logs')) if x.endswith('.log')]
    condorLogs.sort()
    clusterId = condorLogs[-1].split('.')[1]
    # print condorLogs
    return clusterId


def printStatus(clusterId, schedd=None, ssh_host=None, ssh_key=None):
    args = ['condor_q']
    if schedd:
        args += ['-name', schedd]
    args.append(str(clusterId))
    rc, output = condorCommand(args, ssh_host, ssh_key)
    print(output)
    if rc != 0:
        print('Command: {} FAILED!'.format(' '.join(args)))


def printWait(task_conf, clusterId, ssh_host=None, ssh_key=None):
    args = ['condor_wait', '-wait', '30', '-status',
            '{}/condor.{}.log'.format(getCondorLogDir(task_conf), clusterId)]
    rc, output = condorCommand(args, ssh_host, ssh_key)
    print(output)
    if rc != 0:
        print('Command: {} FAILED!'.format(' '.join(args)))


def _parse_condor_timestamp(timestamp_text):
    parsed = datetime.datetime.strptime(timestamp_text, '%m/%d %H:%M:%S')
    return parsed.replace(year=datetime.datetime.now().year)


def _format_duration(seconds):
    if seconds is None:
        return 'n/a'
    total_seconds = int(round(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f'{hours:d}:{minutes:02d}:{secs:02d}'


def _render_runtime_plot(job_runtimes, nbins=10, height=10):
    if not job_runtimes:
        return ['      no per-job runtime information available']

    runtimes = [runtime for _, runtime in job_runtimes]
    min_runtime = min(runtimes)
    max_runtime = max(runtimes)

    if min_runtime == max_runtime:
        return [
            '      all jobs fall in a single runtime bin: {} ({} jobs)'.format(
                _format_duration(min_runtime), len(runtimes))
        ]

    bin_width = float(max_runtime - min_runtime) / nbins
    counts = [0] * nbins
    for runtime in runtimes:
        if runtime == max_runtime:
            bin_index = nbins - 1
        else:
            bin_index = int((runtime - min_runtime) / bin_width)
        counts[bin_index] += 1

    max_count = max(counts)
    if max_count == 0:
        return ['      no per-job runtime information available']

    plot_lines = []

    scaled_counts = []
    for count in counts:
        scaled = int(round((float(count) / max_count) * height)) if count > 0 else 0
        scaled_counts.append(max(1, scaled) if count > 0 else 0)

    for level in range(height, 0, -1):
        row = []
        for scaled in scaled_counts:
            row.append('##' if scaled >= level else '  ')
        plot_lines.append('      {:>3} | {}'.format(
            int(round((float(level) / height) * max_count)), ' '.join(row)))

    plot_lines.append('          +' + '-' * (3 * nbins - 1))

    label_row = []
    for index in range(nbins):
        low_edge = min_runtime + index * bin_width
        high_edge = min_runtime + (index + 1) * bin_width
        label_row.append('{:>2}'.format(int(round(high_edge / 60.0))))
    plot_lines.append('           ' + '  '.join(label_row) + '  min')
    plot_lines.append('      bins: each column is a runtime bin from {} to {}'.format(
        _format_duration(min_runtime), _format_duration(max_runtime)))
    return plot_lines


def parse_condor_log_stats(task_config):
    logs_dir = os.path.join(task_config.task_dir, 'logs')
    condor_logs = sorted(glob.glob(os.path.join(logs_dir, 'condor.*.log')))
    if not condor_logs:
        return {
            'task_name': task_config.task_name,
            'cluster_id': None,
            'total_jobs': 0,
            'successful_jobs': 0,
            'failed_jobs': 0,
            'running_jobs': 0,
            'unknown_jobs': 0,
            'completion_time_seconds': None,
            'average_runtime_seconds': None,
            'max_runtime_seconds': None,
            'log_file': None,
        }

    log_file = condor_logs[-1]
    cluster_id = os.path.basename(log_file).split('.')[1]
    jobs = {}
    current_job = None

    with open(log_file, 'r') as handle:
        for raw_line in handle:
            stripped = raw_line.strip()

            event_match = re.match(r'^(\d{3}) \((\d+)\.(\d+)\.\d+\) (\d{2}/\d{2} \d{2}:\d{2}:\d{2})', stripped)
            if event_match:
                event_code = event_match.group(1)
                proc_id = int(event_match.group(3))
                event_time = _parse_condor_timestamp(event_match.group(4))
                current_job = jobs.setdefault(
                    proc_id,
                    {
                        'submitted_at': None,
                        'terminated_at': None,
                        'return_value': None,
                        'runtime_seconds': None,
                        'status': 'running',
                    },
                )
                if event_code == '000' and current_job['submitted_at'] is None:
                    current_job['submitted_at'] = event_time
                elif event_code == '005':
                    current_job['terminated_at'] = event_time
                    current_job['status'] = 'terminated'
                elif event_code == '012':
                    current_job['status'] = 'held'
                elif event_code == '009':
                    current_job['status'] = 'removed'
                continue

            if current_job is None:
                continue

            return_match = re.match(r'^\((\d+)\) (Normal|Abnormal) termination \(return value ([-\d]+)\)$', stripped)
            if return_match:
                current_job['return_value'] = int(return_match.group(3))
                continue

            runtime_match = re.match(r'^TimeExecute \(s\)\s+:\s+(\d+)', stripped)
            if runtime_match:
                current_job['runtime_seconds'] = int(runtime_match.group(1))

    successful_jobs = 0
    failed_jobs = 0
    running_jobs = 0
    unknown_jobs = 0
    submitted_times = []
    completed_times = []
    runtimes = []

    for job in jobs.values():
        if job['submitted_at'] is not None:
            submitted_times.append(job['submitted_at'])
        if job['terminated_at'] is not None:
            completed_times.append(job['terminated_at'])
        if job['runtime_seconds'] is not None:
            runtimes.append(job['runtime_seconds'])

        if job['return_value'] == 0:
            successful_jobs += 1
        elif job['return_value'] is not None:
            failed_jobs += 1
        elif job['status'] in ('running', 'held'):
            running_jobs += 1
        else:
            unknown_jobs += 1

    completion_time_seconds = None
    if submitted_times and completed_times:
        completion_time_seconds = (max(completed_times) - min(submitted_times)).total_seconds()

    average_runtime_seconds = None
    max_runtime_seconds = None
    if runtimes:
        average_runtime_seconds = sum(runtimes) / float(len(runtimes))
        max_runtime_seconds = max(runtimes)

    runtime_by_job = []
    for job_id, job in sorted(jobs.items()):
        if job['runtime_seconds'] is not None:
            runtime_by_job.append((job_id, job['runtime_seconds']))

    return {
        'task_name': task_config.task_name,
        'cluster_id': cluster_id,
        'total_jobs': len(jobs),
        'successful_jobs': successful_jobs,
        'failed_jobs': failed_jobs,
        'running_jobs': running_jobs,
        'unknown_jobs': unknown_jobs,
        'completion_time_seconds': completion_time_seconds,
        'average_runtime_seconds': average_runtime_seconds,
        'max_runtime_seconds': max_runtime_seconds,
        'runtime_by_job': runtime_by_job,
        'log_file': log_file,
    }


def printTaskStats(task_configs):
    for task_conf in task_configs:
        stats = parse_condor_log_stats(task_conf)
        print('-- Stats for task {}'.format(task_conf.task_name))
        if stats['log_file'] is None:
            print('   no condor log found')
            continue
        print('   cluster id: {}'.format(stats['cluster_id']))
        print('   jobs total/success/failure/running/unknown: {}/{}/{}/{}/{}'.format(
            stats['total_jobs'],
            stats['successful_jobs'],
            stats['failed_jobs'],
            stats['running_jobs'],
            stats['unknown_jobs']))
        print('   completion time: {}'.format(_format_duration(stats['completion_time_seconds'])))
        print('   average job runtime: {}'.format(_format_duration(stats['average_runtime_seconds'])))
        print('   max job runtime: {}'.format(_format_duration(stats['max_runtime_seconds'])))
        print('   runtime by job:')
        for line in _render_runtime_plot(stats['runtime_by_job']):
            print(line)
        print('   log file: {}'.format(stats['log_file']))


def printDoc(task_configs, output_file=None, to_stdout=True):
    import git

    lines = []  # Collect all output lines here
    task_lines = []

    cmssw_src = os.path.join(os.environ['CMSSW_BASE'], 'src')
    cmssw_repo = git.Repo(cmssw_src)

    # Get the short commit hash of HEAD
    cmssw_commit_sha = cmssw_repo.head.commit.hexsha[:7]
    # Check if the working directory is dirty
    is_dirty = cmssw_repo.is_dirty(untracked_files=False)
    describe_like = f"{cmssw_commit_sha}-dirty" if is_dirty else cmssw_commit_sha

    lines.append('\n\n\n')
    lines.append(f'## {task_configs[0].version}')
    lines.append(f'   * directory: `{os.environ["PWD"]}`')
    lines.append(f'   * CMSSW version: `{os.environ["CMSSW_VERSION"]}`')
    lines.append(f'   * CMSSW git branch: `{cmssw_repo.active_branch.name}` (`{describe_like}`)')

    for pkg in ['Phase2EGTriggerAnalysis', 'FastPUPPI']:
        ntp_src = os.path.join(cmssw_src, pkg)
        if os.path.exists(ntp_src):
            ntp_repo = git.Repo(ntp_src)
            lines.append(f'   * `{pkg}` git branch: `{ntp_repo.active_branch.name}`')

    if len(task_configs[0].cmssw_configs) > 1:
        lines.append(f'   * config files:')
        for ic, conf in enumerate(task_configs[0].cmssw_configs):
            lines.append(f'       - step{ic}: `{conf["cmssw_config"]}`, mode: `{conf["mode"]}`')
    else:
        conf = task_configs[0].cmssw_configs[0]
        lines.append(f'   * config file: `{conf["cmssw_config"]}` mode: `{conf["mode"]}`')

    task_lines.append(f'   * tasks:')
    for task in task_configs:
        task_lines.append(f'      * `{task.task_name}`')
        if hasattr(task, 'input_dataset'):
            task_lines.append(f'          * dataset: `{task.input_dataset}`')
        if hasattr(task, 'input_directory'):
            task_lines.append(f'          * dataset: `{task.input_directory}`')

    output_text = '\n'.join(lines)
    task_text = '\n'.join(task_lines)

    if output_file:
        with open(output_file, 'w') as f:
            f.write(output_text)

    if to_stdout:
        print(output_text)
        print(task_text)


import multiprocessing
import time
import glob

class TaskManager:
    def __init__(self, sub_name, tasks, num_processes, local_dir_base):
        self.tasks = tasks
        self.num_processes = num_processes
        self.sub_name = sub_name
        self.local_dir_base = local_dir_base

    def configure(self, task_config, cluster, job_id):
        # Simulate configuration step
        print(f"Configuring task {task_config}")
        job_dir = os.path.join(self.local_dir_base, f'{self.sub_name}_{task_config.version}_{task_config.task_name}_{cluster}_{job_id}')
        os.mkdir(job_dir)
        shutil.copy(f'{task_config.task_base_dir}/sandbox.tgz' , job_dir)
        shutil.copy(f'{task_config.task_base_dir}/cmssw_setup.sh' , job_dir)
        shutil.copy(f'{task_config.task_dir}/copy_files.sh' , job_dir)
        shutil.copy(f'{task_config.task_dir}/conf/params.sh' , job_dir)
        shutil.copy(f'{task_config.task_dir}/conf/run.sh' , job_dir)
        shutil.copy(f'{task_config.task_dir}/conf/input_cfg.py' , job_dir)
        shutil.copy(f'{task_config.task_dir}/conf/job_config_{job_id}.py' , job_dir)
        return job_dir

    def execute(self, task):
        def execute_script_in_dir(directory, command, stdout_file, stderr_file):
            print(f'dir: {directory}')
            print(f'command: {command}')
            print(f'std out: {stdout_file}')
            print(f'std err: {stderr_file}')
            # Execute the script
            with open(stdout_file, "a") as stdout_f:
                with open(stderr_file, "a") as stderr_f:
                    # Execute the script in the subprocess
                    proc = subprocess.Popen(command, cwd=directory, stdout=stdout_f, stderr=stderr_f, env={})
                    proc.wait()
            print(f'process return code: {proc.returncode}')
            return proc.returncode

        # execute_script_in_dir(job_dir, 'cmssw_setup.sh')
        print (task)
        task_config = task[0]
        cluster = task[1]
        job = task[2]
        # Simulate execution step
        print(f"Executing task {task_config}, cluster: {cluster}, job: {job}")
        job_dir = self.configure(task_config, cluster, job)
        stdout_file = f'{job_dir}/local_{cluster}_{job}.out'
        stderr_file = f'{job_dir}/local_{cluster}_{job}.err'
        cmsRunRet = 1
        copyRet = 1
        cmsRunRet = execute_script_in_dir(job_dir, ['sh', 'run.sh', str(cluster), str(job)], stdout_file, stderr_file)
        if cmsRunRet == 0:
            copyRet = execute_script_in_dir(job_dir, ['./copy_files.sh'], stdout_file, stderr_file)
        shutil.copy(stdout_file , f'{task_config.task_dir}/logs/')
        shutil.copy(stderr_file , f'{task_config.task_dir}/logs/')
        if copyRet == 0:
            shutil.rmtree(job_dir)


    def count_exec_files(self, task_config):
        file_pattern = "job_config_*.py"
        # Use glob to find files matching the pattern
        matching_files = glob.glob(f'{task_config.task_dir}/conf/job_config_*.py')
        return len(matching_files)

    def run(self):
        with multiprocessing.Pool(processes=self.num_processes) as pool:
            args_list = []
            for task in self.tasks:
                n_jobs = self.count_exec_files(task)
                # n_jobs = 2
                print(f"task: {task} # of jobs: {n_jobs}")
                for job in range(0, n_jobs):
                    args_list.append((task, 0, job))
                    # self.execute((task, 0, job))
            pool.map(self.execute, args_list)

def main():
    usage = ('usage: %prog [options]\n'
             + '%prog -h for help')
    parser = optparse.OptionParser(usage)
    parser.add_option('-f', '--file', dest='CONFIGFILE', help='specify the yaml configuration file')
    parser.add_option("--create", action="store_true", dest="CREATE", default=False, help="create the job configuration")
    parser.add_option("--submit", action="store_true", dest="SUBMIT", default=False, help="submit the jobs to condor")
    parser.add_option("--status", action="store_true", dest="STATUS", default=False, help="check the status of the condor tasks")
    parser.add_option("--stats", action="store_true", dest="STATS", default=False, help="gather success/failure counts and timing stats from task logs")
    parser.add_option("--run-local", action="store_true", dest="RUN", default=False, help="run the tasks on the local host")
    parser.add_option("--doc", action="store_true", dest="DOC", default=False, help="print setup for documentation")
    parser.add_option('-j', '--jobs', dest='NJOBS', help='specify the # of parallel jobs for local processing', default=4)
    parser.add_option('-d', '--dir', dest='LOCALDIR', help='specify the top local directory for local jobs')
    parser.add_option('-t', '--task', dest='TASK', help='select specific tasks by name (comma-separated list). Run only these tasks instead of all', default=None)
    parser.add_option('-v', '--version', dest='VERSION', help='override campaign version (used by --stats to choose task directory)', default=None)
    parser.add_option("--monitor-yaml", dest="MONITOR_YAML", default=None,
                      help="write a GitLab child pipeline with one monitor job per task to this file")
    parser.add_option("--schedd", dest="SCHEDD", default=None,
                      help="submit to / query this schedd explicitly (condor_submit/condor_q -name), e.g. bigbird24.cern.ch")
    parser.add_option("--ssh-host", dest="SSH_HOST", default=None,
                      help="run condor_submit/condor_q/condor_wait on this host over ssh (e.g. lxplus.cern.ch) "
                           "after 'module load lxbatch/eossubmit'; needs --initialdir on EOS")
    parser.add_option("--ssh-key", dest="SSH_KEY", default=None,
                      help="ssh identity file (default: Kerberos/GSSAPI login with the ticket of this shell)")
    parser.add_option("--merge-dir", dest="MERGE_DIR", default=None,
                      help="with --monitor-yaml: after the jobs finish, hadd each task's output into "
                           "<merge-dir>/<version>/<task>.root and clean up its conf/ and logs/")
    parser.add_option("--merge-image", dest="MERGE_IMAGE", default=None,
                      help="docker image for the merge jobs; must provide hadd (default: $MERGE_IMAGE from the "
                           "environment, else the monitor image). A literal '$VAR' is expanded by GitLab at run time")
    parser.add_option("--monitor-image", dest="MONITOR_IMAGE", default=None,
                      help="docker image for the monitor jobs (default: $MONITOR_IMAGE from the environment, "
                           "else the al8-cms image). A literal '$VAR' is expanded by GitLab at run time")
    parser.add_option("--merge-tags", dest="MERGE_TAGS", default=None,
                      help="comma-separated runner tags for the merge jobs (default: k8s-cvmfs)")
    parser.add_option("--delete-parts", dest="DELETE_PARTS", action="store_true", default=False,
                      help="with --merge-dir: also delete the per-job root files after a verified merge")
    parser.add_option("--no-cleanup", dest="NO_CLEANUP", action="store_true", default=False,
                      help="with --merge-dir: keep the task's conf/ and logs/ directories")
    parser.add_option("--initialdir", dest="INITIALDIR", default=None,
                      help="directory (e.g. on EOS) that holds the whole task tree and is written as 'initialdir =' in the condor sub files")

    global opt, args
    (opt, args) = parser.parse_args()

    # cfgfile = ConfigParser.ConfigParser()
    # cfgfile.optionxform = str
    # 
    # cfgfile.read(opt.CONFIGFILE)
    
    
    cfgfile = {}
    cfgfile.update(parse_yaml(opt.CONFIGFILE))

    # For stats, allow overriding the configured version from the CLI.
    if opt.STATS and opt.VERSION:
        cfgfile['Common']['version'] = opt.VERSION
    
    sub_name = cfgfile['Common']['name']
    tasks = cfgfile['Common']['tasks']
    
    # Filter tasks if --task option is specified
    if opt.TASK:
        requested_tasks = [t.strip() for t in opt.TASK.split(',')]
        invalid_tasks = [t for t in requested_tasks if t not in tasks]
        if invalid_tasks:
            print(f"Error: task(s) {invalid_tasks} not found in configuration.")
            print(f"Available tasks: {', '.join(tasks)}")
            sys.exit(1)
        tasks = requested_tasks
    
    task_configs = []
    print(tasks)
    for task in tasks:
        task_configs.append(TaskConfig(task, cfgfile, opt.INITIALDIR))

    for task_conf in task_configs:
        print(task_conf)

    if opt.CREATE:
        for task_conf in task_configs:
            print('-- Creating task {}'.format(task_conf.task_name))
            # 1 create local dir
            createTaskSetup(task_conf, cfgfile, opt.INITIALDIR)
        readme_file = os.path.join(task_configs[0].task_base_dir, 'README.md')
        printDoc(task_configs, output_file=readme_file, to_stdout=False)
    elif opt.SUBMIT:
        failed = []
        for task_conf in task_configs:
            print('-- Submitting task {}'.format(task_conf.task_name))
            if not submitTask(sub_name, task_conf, opt.SCHEDD, opt.SSH_HOST, opt.SSH_KEY):
                failed.append(task_conf.task_name)
        if failed:
            print('ERROR: submission failed for: {}'.format(failed))
            sys.exit(1)
    elif opt.RUN:
        if not opt.LOCALDIR:
            print("Error: LOCALDIR not specified. Please use the -d option to specify the top local directory for local jobs.")
            parser.print_help()
            exit(1)
        tm = TaskManager(sub_name, task_configs, int(opt.NJOBS), opt.LOCALDIR)
        tm.run()
    elif opt.STATUS:
        for task_conf in task_configs:
            print('-- Status of task {}'.format(task_conf.task_name))
            clusterId = getCondorCluster(task_conf)
            printStatus(clusterId, opt.SCHEDD, opt.SSH_HOST, opt.SSH_KEY)
            printWait(task_conf, clusterId, opt.SSH_HOST, opt.SSH_KEY)
            print('   out dir: {}'.format(task_conf.output_dir))
    elif opt.STATS:
        printTaskStats(task_configs)
    elif opt.DOC:
        printDoc(task_configs)
    elif opt.MONITOR_YAML:
        writeMonitorPipeline(task_configs, opt.MONITOR_YAML, opt.MERGE_DIR,
                             keep_parts=not opt.DELETE_PARTS, cleanup=not opt.NO_CLEANUP,
                             merge_image=opt.MERGE_IMAGE, monitor_image=opt.MONITOR_IMAGE,
                             merge_tags=opt.MERGE_TAGS.split(',') if opt.MERGE_TAGS else None)

if __name__ == "__main__":
    main()
