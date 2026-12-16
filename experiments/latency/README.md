# BST 风格 Latency 预实验

正式输入和新版结果见 kit/README.md、kit/REPORT.md。本层为收到压缩包之前按文字描述重建的历史预实验。两轮使用的种子、分组和端口选路不同，不能合并计算。两轮都只选了部分单元。

## 输入

- fabric.py 用本仓库 TopoGenerator 出图，逐边回读并验证 NIC、Leaf 预算、BIBD 的 r/k/lambda、Rail 覆盖、共现、连通性。inputs/<规模>/*.topo 和 *.ports.csv 是物理输入、逐台交换机端口表。hardware.csv 是实际交换机、链路、400G 等效端口利用率。每台服务器 8 GPU、1 台 NVSwitch。GPU 到 NVSwitch 1600 Gbps、25 ns；外部链路 1 us。机内交换机不计入网络交换机数，不把 ZCube 的两组交换机解释为普通 Leaf 和 Spine。
- 一张网卡总计 400 Gbps。HPN 为两个独立平面，单口 200G、交换机间 200G。ZCube 的 GPU g 接组一 floor(g/d) 和组二 g mod d，d 为 GPU 数的平方根，组间完全二分，各链路 200G，两组均按 Leaf 容量核对。RO 的每条 Rail 物理隔离；ROFT 的每台 Leaf 接所有 Spine，均为 400G。双口设备每个可用 400G 端口允许拆分。
- Mix 没有复制，h=x=mu=1，Full Leaf Selection，单个 SSC 的所有 Leaf 共终止在一台 Spine。256、1024、4096 使用全 Module 覆盖，每轮一个 XOR Rail 匹配，delta 在 1 至 7 循环；这使部分 Rail Pair 重复，并非所有 Rail Pair 严格等重。576 的 9 个 Module 块按编号各漏掉一个 Family。每个块按 parity(rail & delta) 划分成两组四轨，delta 同样循环。MixFull 是额外重建的候选对照：仍 9 个 Family、每个 8 台服务器，8 轮每轮全部 9 个 Family。对应 72+16 台交换机，而非强制和 72+18 等数量。
- patterns.py 生成 DP16/64/256 MiB、PP1/8/32 MiB 和每对 8 MiB 的通信矩阵。PP-only 采用本地 PP8、GA12 的 1F1B 模板，清零所有计算。DP-only 按 TP8、PP2 做 Ring AllReduce，单逻辑 Channel，计时从 DP 触发至全体完成。每个 rank 的下一跳是 (g+16) mod G。DP-first 把 (d,p) 放在 p*D+d 号服务器；PP-first 使用 d*P+p；固定随机方案只打乱整台服务器。A2A 用 D=8、P=G/64 定义服务器分组，不等于训练的 DP 和 PP。跨轨组的 Rail 按组内位置轮转。PXN 在源服务器借用目标 Rail 的 GPU，收到整个机内消息后再发送网络段。hot 是合成热点而非原版 A2Av 配置。
- 先前三个本地种子 1804011、1804051、1804099，另选 1804159、1804201，未做结果拟合。配对种子控制交换机哈希盐，不是五套独立的 placement；随机置换仅使用第一项。X1/X4 额外把种子传给端点独立哈希。其他路由不能假设种子一定会改变每个选择。transport.conf 是回读核验的统一传输配置，<cell> 替换输出目录。无链路失效，单线程进程，CC_MODE=1，9000 B payload，缓冲区 128 MiB。
- profiles.py 从 my_workloads 的 AICB 模板生成八个候选训练输入。Dense 小于 1024 卡用 GPT-22B、序列 2048，否则 GPT-175B、序列 4096。MBS=1，按指定 GBS/DP 设置 GA。保留计算和参数更新，原梯度 ReduceScatter 改为同字节数 AllReduce，并取消对应参数 AllGather 通信，未重新实测优化器计算。MoE 采用 Mixtral 8x7B、序列 2048，复用本地 EP8 模板的每层计算和 Dispatch/Combine，把 EP4 时的专家梯度量按每卡专家数量调整为两倍。仍需标定 EP4 计算量、专家分配、通信大小和各 stage 的实际层数。这些输入不是已实测的模型。

## 复现顺序

依赖本仓库已有的 ns-3 cmake-cache、共享库、bst_diffr 的私有构建辅助文件、pp_modeling 的种子入口、my_workloads 和 Python 环境（本机 vidur，含 pandas、matplotlib；绘图需中日韩字体）。下列命令在本目录执行，分行按需运行。不要把旧的 runs/ 复制到不同路径后当作缓存复用。构建产物和运行记录只在本地，压缩包不含整套仓库和可执行程序。

```bash
python -B fabric.py
python -B patterns.py
python -B profiles.py
python -B -m unittest -v test_design
python -B build_latency.py
python -B build_latency.py train
python -B steps_test.py pp_only mixed_ep
python -B batch.py pilot
python -B batch.py cross
python -B batch.py pp
python -B batch.py 576
python -B sensitivity.py
python -B replay.py all
python -B replay.py hot
python -B replay.py qp
python -B replay.py module
python -B pp_audit.py
python -B replay_audit.py
python -B review.py --refresh-dp
python -B qp_detail.py
python -B chain.py
python -B plot.py
```

用 LAT_JOBS 控制单次批量并行数。E1 为单 QP；E4 只等分成 4 个独立 ECMP QP；A4 为按队列、路径与已绑定负载评分的 QP 固定选路；D4 使用 4 个工作 QP，交换机逐包本地 DLB。这里的 D4 不是 DiffR。X1/X4 是只给 ZCube 的 3 跳对照，设置 AS_NS3_ZCUBE_CROSS_ECMP=1 后在两个源端口间哈希，并固定相反组的目的端口；未开启时不改变既有最短路行为。256 卡首批 10 组原生 ECMP 使用加入该开关之前的本地构建，后续使用私有构建。matrix.csv 记录实际二进制、拓扑和负载摘要，不把不同编译文件当成同一个文件。

五步入口是 build/train，AS_TRAIN_STEPS 未设置时仍为 1。训练脚本显式设置 5。Sys.cc 对不同 pass 使用不同的通信图键，避免前一次迭代的回调 ID 被重复使用。steps_test.py 只检查小输入。正式运行一个单元的命令形式为 python -B profiles.py 256 dense ROFT E1 1804011，可能耗时很长，不在默认流程里。训练结果需通过五步、各层 compute、PP 消息和收发回调核验才会产生 training.json。review.py 对相同规模、训练模型、路由、放置和种子的 ROFT 做归一化，缺少基准时不填。exposure.py 按互斥时间段统计单个 rank 的计算、PP 等待、TP/EP 阻塞、可见 DP 尾段及其余时间；没有完整跨 rank 因果依赖，不能当作全局关键路径，未显式记录的异步专家梯度等待可能落入其余时间。

## 数据文件

- verified.csv：每个通过验证的单元一行，时间为 ms。matrix.csv：主矩阵、576 全覆盖对照及已经执行的补充单元。feasible=false 不计入可运行数。infeasible.csv 记录已请求但不可达的 RO 跨轨及热点单元，绝不记为 0 ms。没有猜测未取得的 2555 行敏感性矩阵。
- dp64_*.csv：按 Ring、QP、路径核验过的 DP 结果。nic_bound_ms 是仅按标称 GPU 容量计算的连续字节下界，realized_link_bound_ms 是按实际有向链路总字节除以带宽的下界，均不含同步和传输协议。peak_inter_MiB 是最忙交换机间有向链路的**累计有效载荷**，不是峰值速率。有效路径数按每次逻辑发送的 1/sum(路径字节占比的平方) 计算后取均值，包含 2 跳发送。
- last_chains.csv：从最晚收到的逻辑发送按上一步接收依赖回溯，包含本地/远端步骤、间隙、每次发送的双口占比。每个运行目录还有 rings.csv、last_chain.csv、directed_links.csv。最后完成的接收链不等于整个训练的计算关键路径。
- pp8_256.csv、a2a_256.csv、module.csv、hot.csv：通信时间。a2a_routes.csv 从真实转发记录和接收事件复核路径、端口、载荷，局部 NV 段不计入外部路径数，计入总时间。path_options.csv 是接线允许的最短路径数，不是实际使用数。
- sensitivity.csv 和 sensitivity_summary.csv 为 DP 的五种子数据；qp.csv、qp_summary.csv、qp_by_options.csv 为 256 跨轨 A2A 分片对照。xi_cross 是经过多于一台外部交换机的字节占比，coverage.csv 中是静态有序对占比，不能与跨 Rail 比例混同。
