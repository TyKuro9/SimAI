# BST DiffR 机制的 ns-3 实现

这是依据 Liu 等人的论文和本项目实验规范实现的路由分支，不是作者源码或硬件的精确复现。核对版本：SIGCOMM 2026，DOI 10.1145/3789240.3829208，用户提供的 PDF 第 6、7、10、11 页。实测结果见 REPORT.md。

## 复现

在本仓库根目录，使用现有 ns-3 debug + MTP 编译缓存、C++17、带 pandas 和 SciPy 的 Python 3.10。每个 ns-3 进程只用一个工作线程；多进程独立运行。

```bash
python3 -B experiments/bst_diffr/micro.py
python3 -B experiments/bst_diffr/dp.py
```

第一条构建私有前端并跑 20 个用例和 VL 组件测试。第二条校验微实验与二进制身份，使用 27 个独立进程（可设置 DIFFR_JOBS 限制并发），复用完全匹配的已完成单元，重新验收所有原始数据、解 LP、生成统计表。已有单元缺少完成记录或配置不一致时停止，需先保留并移走有问题的单元。只重新审查数据用 `results.py`。不要把旧的 `done.json` 当作验收通过，汇总脚本还会检查 FCT、链路、队列、拓扑及协议。

构建入口 build.py 复用 simulation/cmake-cache/compile_commands.json、各模块 link.txt 和预编译库，并将改动对象和 libpoint-to-point 放到本目录 build/，校验动态装载位置。没有现成编译缓存时，先按本仓库 scripts/build_pp_ns3.sh 准备 ns-3。微实验、DP 都调用原生 RdmaClientHelper、同一私有库及 mixed128_dp8_pp2_pilot/seeded_network.cc 的交换机种子入口。基线不用旧的实验可执行文件。拓扑、历史校验和及 DP 文件来自 experiments/pp_modeling/mixed256_dp16_pp2_rank_order/radix16/placement_study 的 inputs、qp_sensitivity/capacity_precheck 和 qp_sensitivity/extensions/packet_review。需要保留这些历史输入。

也可在 scripts/run_ns3_ecmp_spray_256.py 里用 `--policies min_packet detour_static diffr_local_packet diffr_local_remote_packet` 选择独立策略，指定 `--binary .../bst_diffr/build/bst --threads 1 --switch-dlb-lane-workers 4 --switch-dlb-lane-chunks 4 --switch-dlb-lane-worker-min-mib 0 --pxn-policy off --buffer-size-mib 128`。必须使用符合限制的拓扑和工作负载，不能沿用该脚本默认的多 NIC 拓扑。使用 `--diffr-tq`（字节）、`--diffr-seed`、`--diffr-relay-scope` 调参。分支复用 spray_switch_dlb 的传输方式，结果目录分开。若二进制没有生成 DiffR 计数器，则判为失败。旧命令不设置 AS_DIFFR_MODE，默认行为不变。

## 机制和代码

以下 C++ 文件相对 ns-3-alibabacloud/simulation/src/point-to-point/model；前端 entry.h 位于 astra-sim-alibabacloud/astra-sim/network_frontend/ns3。论文的图和表不是代码验收的硬编码目标。

| 论文或约束 | 对应实现和工程补充 |
|---|---|
| §4.1 最短与轻载绕路共存 | diffr.cc State::options、choose、Forward。首次使用时从已连通的 QbbNetDevice 逐端口构图，按物理 A、B 缓存全部无重复路径。2-hop 留在本 Leaf，4-hop 经过一个公共 Spine，6-hop 经 S1、C、S2。C 不等于端点且 S1≠S2。没有共同 Spine 的跨 Leaf 需求报错，不强制绕路。 |
| §4.1 逐包 Spray | switch-node.cc SwitchNode::SendToDev 对 UDP 数据在 GetOutDev 前分流。A 对每个包重新选，使用按 (A,B) 和种子初始化的物理端口轮询；被访端口有直达和可用绕路时交替，绕路内部再轮询。探测时遇到被封分支就跳过。最短不受 tq 限制；不强制最短拥塞才启用。已准入包只校验并走剩余跳，不能被重新封禁。 |
| §4.1 远端拥塞通知 | diffr.cc issue、sendHop、monitor、Control、accept、expire。已借路包经过 S1→C、C→S2、S2→B 时由实际出口检查本地排队，拥塞则通告受影响且有流量的上游。S1→C 封 (A,B,S1,C)，后两段按 (A,B,C,S2,拥塞段) 分别计数；受多处影响的路径必须全部解封。按反向前缀逐跳入真实队列，源端收到才修改 blocked，老版本拒收，按生成时刻过期。清除前已承诺的包继续走。工程细化不是原文的控制协议。 |
| §4.2 第二次上行换 VL | diffr.cc Forward、Ingress；switch-node.cc SendToDev 和 SwitchNotifyDequeue。在 C 入口使用原 PG3 做 admission、XOFF 和释放，出口才用 PG4。之后 S2、B 和 B→GPU 保持 PG4。原 QP 的 PG 不改，避免影响 ACK 和接收端 QP 匹配。|
| §7.4 门限 | 采用队列版本，详见下节。tq=0 严格禁止新绕路。未实现 credit 信号。 |
| §8.1 静态 P2P | detour_static 仅作人工 4/6-hop 和 K4 三个发送者各走一个物理出口的容量诊断，不把论文静态表当作 DiffR 实测。|

1. **QP/NIC**：entry.h:1969 SendFlowPhysical 根据 worker/chunk 数分条，约 1781 行安装客户端。DP 一次 4 MiB 逻辑发送拆成四个 1 MiB QP。rdma-hw.cc:6431 建 QP，约 5116、7119 行做 NIC 选择和分包。qbb-net-device.cc:96、295、673 由同一设备调度、串行发送，服务时间按实际报文长度与线速决定。仅支持每 GPU 一个 400G 出机口；NVSwitch 不入图。
2. **旧路由**：rdma-hw.cc:1900 BuildBestPathFromDevice、3966 BindPathAwareRoute 和 switch-node.cc:949 的绑定查找属于原路径逻辑。固定哈希按流，QP Adaptive 会复用整条绑定；原 spray_switch_dlb 逐包在最短 DAG 中选下一跳。新分支不使用其交换机路径缓存，保留原单 NIC 调度和接收协议。min_packet 是同一新转发栈的最短 RR，不是对历史 DLB 改名。
3. **流控**：switch-mmu.cc 维护 ingress_bytes、hdrm_bytes 和 egress_bytes，索引都是物理端口和优先级，单位字节。入口每优先级共享使用达到动态 XOFF 或占用 headroom 则暂停，headroom 清空且共享使用为零或低于当前门限至少 3072 B 时恢复。原本每队列 4096 B 预留但每端口只扣一次，headroom 也按队列检查。新组将预留归零并回收到同一个共享池，两个 VL 共用一个物理端口 headroom；对照同改。每端口 150000 B，交换机总预算 128 MiB，实际共享池为 134217728 减去所有物理端口的 headroom。XOFF 为剩余共享池右移 pfc_a_shift，400G 端口 shift=3。test_vl.cc 独立验证两种暂停方向及恢复。专用控制优先级沿用模拟器原有不经数据 MMU 的语义。
4. **控制与调度**：qbb-net-device.cc Receive、SendPfc 和 network/utils/broadcom-egress-queue.cc:94。PFC 0xfe 为一跳控制；0xff 和 PFC 进 Q0。ACK 0xfc、NACK 0xfd 仍按原路由，在 ACK_HIGH_PRIO=0 时为原 PG3；DCQCN 的拥塞信号通常是 ACK 上的 CNP 标志，不是额外一份 CNP 数据包。优先级 0 优先，其余未暂停队列 RR，未给最短数据额外优先级。通知用独立 0xef、Q0，与 CNP 分开。
5. **接收**：rdma-hw.cc:6688 ReceiveUdp、6915 ReceiverCheckSeq、6869 附近的 NACK 处理。接收端缓存先到的区间、连续后排空；乱序选择性字节信用和累计确认分开。未启用单独优化的提前完成，没有新增硬件重排容量上限；不能将其解释为符合论文芯片的 128 包容限。重传检查包括序号回退、重复、发送/接收/有效载荷与链路守恒。

## 配置和近似

| AS_DIFFR_ 后缀 | 默认与范围 |
|---|---|
| MODE | 不设置关闭；四种策略名见上。仅限 -t 1、静态两层图、单 NIC、无 PXN/NVLS、零故障。 |
| TQ、LOW、QUEUE | 800000 B、400000 B、sum（VL1+VL2 出口排队，含同优先级 ACK，不含在传包）或 lane（本次输出 VL）。新包须 Q<tq 且出口未受 PFC 暂停，恢复时 Q≤LOW 且解除暂停。 |
| REFRESH_NS、RECOVERY_NS、TTL_NS | 10000、1000、40000 ns。拥塞触发后每 1 μs 检查，持续时每 10 μs 刷新，TTL 覆盖四个刷新周期，避免丢清除后永久封禁。 |
| CTRL_BYTES | 64 B，包括 PPP 14 B 和 IPv4 20 B；控制字段使用 25 B 内部 Tag，在该总长度中预留空间。实际排队、传输、传播；不模拟交换机处理时钟。 |
| VL1、VL2 | 3、4；入口 PG3 与现有 QP 绑定，VL2 可改为 1–7 中另一个非零 PG。 |
| SEED、SCOPE、RAILS | 1、all_legal、8。实验使用既有三个盐初始化 RR 和交换机。same_rail 限制 C 与 A 同轨。Rail 按接线校验后的 rank%8 标注，微型拓扑为 1；只用于统计和消融，不推测邻接。 |
| SAMPLE_NS、DIR | 5000（允许 1000–5000），输出目录。FIXED_RELAY=0 强制直达，其他显式值为实际 Leaf ID；未指定用 K4 端口均分。BACKGROUND 和 TEST_NOTICE 仅用于微实验受控压力、延迟重复、丢清除。 |

论文的 Tmax 是 PFC 门限或端口缓存大小。当前 MMU 的 XOFF 绑定**入口 PG**，而 DiffR 测量的是**出口**，并且缓存为交换机共享，不能把两者当成同一队列。实际 14/16 口初始 XOFF 分别为 16514716/16477216 B，还随占用下降。本轮采用该配置 400G 的出口 ECN Kmin=800000 B 作为保守准入参考，等于 Kmax 的 1/4，但**不是**论文的 Tmax/4；严格 XOFF 比例试验需对齐端口模型。独立压力诊断 36000/9000 B，不纳入 27 组。未照搬论文的绝对值。

数据用 5 B ns-3 RouteTag（路径编号 4 B，游标 1 B），缓存按静态图解释，实际数据线长额外 0 B；这是内部近似，不是免费硬件源路由，未计入真实编码或新增芯片处理开销。每个数据包原有头部 52 B。反馈在物理链路计入全部 64 B/跳。双 PG/PFC 模拟的是优先级背压，并非论文的 credit VL。verify.py 检查各需求和全图通道依赖；共享内存副作用、端点协议和错误恢复不在这个 DAG 证明范围内。

## 数据索引

- micro/summary.csv、micro/resources.csv；每个用例的 micro.topo、flows、flows.csv、fct.csv、hops.csv（全部包）和 feedback.csv。压力实验在 A→B、A→D 旁加入 C→B 两条不同端点的最短背景流，20 μs 起跑，机内不参与。branch 额外增加一台 C–B Spine，仅用于分支粒度检查。
- dp/paired.csv、dp/summary.csv、dp/resources.csv、dp/dependencies.csv；dp/lp/ 有每个候选集合的容量下界及非零分配。每个场景/模式/种子目录保留 config.json、原始 MixStudy/spray_switch_dlb/fct.txt、ns3.conf、run.log、rings.csv、steps.csv、audit.json、resources.json。Ring 时长取该 Ring 首 QP 启动至末 QP 完成；DP 时间取发起至全体 rank 结束。predecessor_wait_ns 是前驱上一步比本发送者上一步晚结束的正差，非硬件 stall 计数。
- paths.csv 是按实际接收汇总的路径和载荷；relays.csv 是中转 Leaf/Rail；DP hops.csv 逐跳抽取每个 GPU 第一个 QP 前 16 个包。ports.csv 记录按轮询实际访问的端口、最短/放行次数、跳过次数，tq_or_pause 在 min 模式也包括策略禁止；remote_skips 按分支探测计，不是被丢弃的包数。feedback.csv 按 branch 和 version 关联事件，检查因果请按仿真时间而不是文件行序。
- links.csv 分 GL/LG/LS/SL，每条有向边含数据与各类控制线长、载荷、从 C 第二次上行起的转发载荷、发送忙时。windows.csv 按 5 μs 拆分在传时间，空闲窗口省略；bytes 按起发窗口计，不能直接当瞬时带宽；q1/q2 是该窗口最后一次起发处的队列快照，peak 为起发时采样峰值，不代表连续时间精确峰值。nics.csv 按忙时计算总口速率。rates.csv 为每 GPU 每间隔首次发送的 QP 速率/窗口/待发/在途抽样，不是所有 QP 速率之和。
- 同一套控制器和接收端用于全部配对组。ns-3 MTP 的同刻事件顺序可能变化；种子固定轮询起点与交换机哈希，不保证逐字节可重复。
