# 在第二台机器复现 256 / 576 卡训练实验

这个分支同步 SimAI 源码、拓扑、工作负载、路由和校验脚本。ns-3 是独立的子模块，主仓库记录了配套提交。无需为这组实验下载其他子模块。不包含历史仿真输出、编译缓存或正在运行的任务。

## 首次部署

使用有权读取两个 GitHub 仓库的账号。推荐 Linux 普通用户、无空格的目录、GCC/G++ 11、CMake、GNU Make、OpenSSL 3 开发库和 Python 3.10。Ubuntu 22.04 可用 `build-essential cmake pkg-config libssl-dev python3-venv git`。在已准备好这些依赖的机器上：

```bash
git clone --single-branch -b research/mix-bibd-routing --recurse-submodules=ns-3-alibabacloud git@github.com:TyKuro9/SimAI.git SimAI-mix
cd SimAI-mix
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install numpy==2.2.6 pandas==2.3.3
BUILD_JOBS=8 bash scripts/setup_mix_bibd.sh
```

也可使用已有的 Python 环境。若使用 HTTPS，将克隆地址换为 `https://github.com/TyKuro9/SimAI.git`。不要使用 GitHub 的 Download ZIP，里面没有配套的子模块源码。

准备脚本会核对输入、编译 ns-3、生成 220 组快速容量估计并运行工作负载测试，最后构建 ECMP、Adaptive 和 DiffR 对照所需的程序。内存有限可降低 BUILD_JOBS。脚本不会发起长时间的包级批次。快速估计在 `experiments/latency/kit/short/estimates.csv` 和 `summary.csv`，不是 ns-3 实测值。

## 两台机器如何分工

在两台机器的仓库根目录分别执行以下命令，先确认两个提交号都一致。子模块应与主仓库锁定的提交一致，不能有前缀 `+` 或 `-`。

```bash
git rev-parse HEAD
git submodule status ns-3-alibabacloud
cd experiments/latency/kit/short
python3 -B network.py status
```

先按规模、拓扑、模型、路由和种子分工。例如，以下命令只在被分配到该任务的机器上执行一次，运行 256 卡 Mix、Dense、4-QP ECMP、种子 17 的单步包级实验。它可能运行很久。不要同时在两边执行 `network.py start`，该命令会启动全批次。

```bash
python3 -B -c 'import network as n; print(n.worker((256, "Mix", "Dense", "E4", 17)))'
python3 -B network.py collect
```

让同一配置的 ECMP 和依赖它的路由对照留在同一台机器上。路由脚本会核对本地编译清单、ECMP 输入和候选路径，部分配对批次还需要完整的基线集。不要把别的机器的缓存或不完整的任务目录当成已验证基线。汇总时保留机器名、两个提交号和任务参数，分别收集输出，不要互相覆盖。

## 后续更新

所有任务结束并保存好结果后，在仓库根目录更新。不要在运行期间重编译或更新源码，也不要用 `git submodule update --remote` 绕过版本锁定。

```bash
git pull --ff-only
git submodule sync -- ns-3-alibabacloud
git submodule update --init -- ns-3-alibabacloud
```

有输入或源码变更时，建议用新目录重新部署，以免覆盖旧的校验清单。GitHub 不会自动同步任何机器上未提交的修改。
