#!/bin/bash
uname -a

env

CLUSTERID=$1
PROCID=$2

source ./params.sh


BATCH_DIR=${PWD}


echo "CLUSTER:" ${CLUSTERID}
echo "PROC-ID" ${PROCID}
echo 'TASKCONFDIR' ${ABSTASKCONFDIR}
echo 'OUT-DIR' ${OUTDIR}
echo 'OUTPUT-FILE' ${OUTFILE}

#dump job info
echo 'PROCID='${PROCID} >> job_info.sh
echo 'CLUSTERID='${CLUSTERID} >> job_info.sh

# Copy a file from EOS, retrying until the copy exists and is not empty.
# A plain `cp` from EOS can return an empty file (or fail) under load.
fetch() {   # fetch <src> <dst>
    for i in 1 2 3 4 5; do
        if cp "$1" "$2" && [ -s "$2" ]; then
            return 0
        fi
        echo "WARNING: fetching $1 failed or file empty (attempt $i), retrying"
        rm -f "$2"
        sleep $((i * 10))
    done
    echo "ERROR: could not fetch $1"
    return 1
}

source /cvmfs/cms.cern.ch/cmsset_default.sh
export SCRAM_ARCH=${SCRAMARCH}
scram proj CMSSW ${CMSSWVERSION}
cd ${CMSSWVERSION}
cp ../sandbox.tgz .
# cp ${ABSTASKBASEDIR}/sandbox.tgz .
tar xvf sandbox.tgz
eval `scram runtime -sh`
echo "SCRAM arch: ${SCRAM_ARCH} CMSSW version: ${CMSSWVERSION}"
#cd ${ABSTASKCONFDIR}
# cp ${ABSTASKCONFDIR}/input_cfg.pkl ${BATCH_DIR}/
fetch ${ABSTASKCONFDIR}/input_cfg.py ${BATCH_DIR}/input_cfg.py || exit 13
fetch ${ABSTASKCONFDIR}/job_config_${PROCID}.py ${BATCH_DIR}/job_config_${PROCID}.py || exit 13
# python process_pickler.py job_config_${PROCID}.py ${BATCH_DIR}/job_config.py
cd ${BATCH_DIR}
ls -lrt
echo 'now we run it...fasten your seatbelt: '
cmsRun job_config_${PROCID}.py 2>&1 | tee cmsRun_${PROCID}.${CLUSTERID}.log > /dev/null
# must be read directly after the pipeline: any command in between (e.g. `ls`) replaces PIPESTATUS
EXIT_CODE=${PIPESTATUS[0]}
ls -l *.root
gzip cmsRun_${PROCID}.${CLUSTERID}.log && cp -v cmsRun_${PROCID}.${CLUSTERID}.log.gz ${ABSTASKLOGDIR} || { echo 'cmsRun log handling failed!'; exit 12; }
if [ $EXIT_CODE -ne 0 ]; then
    echo "cmsRun failed with exit code $EXIT_CODE"
    exit 11
fi
echo '...done'
