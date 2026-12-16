#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -x ns-3-alibabacloud/simulation/ns3 ]]; then
    echo 'Run: git submodule update --init -- ns-3-alibabacloud' >&2
    exit 1
fi
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
# The experiment link steps read CMake's per-target link.txt.
export CMAKE_GENERATOR="Unix Makefiles"
python3 -B -c 'import numpy, pandas'
(cd experiments/latency/kit/source && sha256sum --quiet -c checksums.sha256)
bash scripts/build_pp_ns3.sh
cd experiments/latency/kit/short
mkdir -p build
g++ -O3 -std=c++17 -DAIDC_REPLAY_HASH ../screen.cpp -o build/native_screen -l:libcrypto.so.3
python3 -B quick.py
python3 -B -m unittest -q test_short
python3 -B ../packet/compile.py short
python3 -B routing/compile_study.py
python3 -B routing/build_paired.py
echo 'Setup complete. No packet-level batch was started.'
