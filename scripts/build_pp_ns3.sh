#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SIM="$ROOT/ns-3-alibabacloud/simulation"
ASTRA="$ROOT/astra-sim-alibabacloud/astra-sim"
cp -a "$ASTRA" "$SIM/src/applications/"
cp "$ASTRA/network_frontend/ns3/AstraSimNetwork.cc" "$SIM/scratch/"
cp "$ASTRA/network_frontend/ns3/"*.h "$SIM/scratch/"
cd "$SIM"
./ns3 configure -d debug --enable-mtp --disable-examples --disable-tests
./ns3 build AstraSimNetwork -j "${BUILD_JOBS:-8}"
mkdir -p "$ROOT/bin"
ln -sfn "$SIM/build/scratch/ns3.36.1-AstraSimNetwork-debug" "$ROOT/bin/SimAI_simulator"
