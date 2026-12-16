# Mix BIBD 训练单步：四种路由对照

## 全拓扑同路由对照

本轮另设两张表：各拓扑统一 4-QP ECMP，以及各拓扑统一原生 4-QP Adaptive Spray。固定 P0、GA=8、种子 17、每卡 400 Gbps、无故障和 PXN，保留单次梯度与 PP 消息的原始字节。只在同一规模、负载和路由列内比较。不同拓扑的交换机数量、端口数可以不同，不代表等成本对比。

ECMP 使用原有 22 组结果。Adaptive Spray 复用 4 组 Mix，新增 18 组：256 卡和 576 卡的 Dense、MoE 各跑 RO、ROFT、HPN、ZCube，576 卡再加 MixFull。四组 Mix 的小样在两版回放程序下比较 steps、actions、rounds 三个文件的内容，必须完全相同。两版前端链接同一个 ns-3 路由库。DiffR 仍限原来的单 NIC 实验，不能和其他拓扑的 Adaptive 混排。

双口拓扑由原生 spray_adaptive 考虑每个可达的源端口和目的端口，不强制两个端口各传一半。legal.txt 仅用于事后检查数据包实际交换机出口，并不指定选路。ZCube 的 2、3、4 跳均可合法；HPN 的两张物理平面分别核对。actual.csv 按 PP、EP、共享 DP、专家 DP 统计字节，tx0/tx1 与 rx0/rx1 是两端各自的物理端口序号。ZCube 的样本使用 paired_draws.csv（含三跳）；旧 draws.csv 格式只列 2、4、6 跳。

本目录中：

- `python -B run_paired.py status` 查看进度，百分比是确认字节占比，不是相对性能。
- `paired_full/summary.md` 为单步时间和排名，某列所有拓扑都通过校验后才生成该列排名。
- `paired_full/paired.csv` 保留两种路由下的同拓扑分项，saved_pct 是相对 ECMP 的时间降幅；`paired_full/results.csv` 记录 Adaptive 的跳数、端口和专家梯度时间。专家梯度时间包含在 DP 内，不重复加总。
- 在已有 ECMP 和 Mix 校验数据的新目录内，按顺序运行 `python -B build_paired.py`、`python -B run_paired.py smoke`、`python -B run_paired.py start`。前两步编译和验证，第三步只启动新增的正式任务。已有输出目录不会被覆盖。

## 原 Mix BIBD 对照

256、576 GPU 分别运行 Dense 和 MoE。复用同配置的 4-QP ECMP 单步结果，不重复启动 ECMP。新增 12 组，每个配置一次，种子 17。全部为 P0、GA=8、每阶段一层，通信量缩放系数为 1。不是完整模型或多种子排名。

| 路由名 | 数据面 |
|---|---|
| E4 | 基线：4 个独立哈希的固定路径 QP，来自 ../verified |
| A4 | 4 个 QP，原生 spray_adaptive 根据路径状态和已预留负载选择并绑定路径 |
| Diff50 | 4 个 QP，逐包 DiffR，按有向 Leaf 对限制六跳有效字节不超过跨 Leaf 字节的 50% |
| DiffFree | 同上，不限制六跳字节占比。不限不是强制绕路 |

后两组沿用 diffr_local_remote_packet，允许合法中转 Leaf，低、高队列门限为 400000、800000 字节，保留反馈通知。绕路不涉及 PXN。DiffR 使用支持乱序的选择性确认机制，A4 和 E4 使用固定 QP 传输。因此 Diff50 和 DiffFree 可以直接对比限额；与 E4 的差异不能全部归于路径长短。四组使用相同传输配置文件和种子标识，选路算法不同，不能理解为逐 QP 哈希值相同。

## 检查和输出

- 在本目录运行 `python -B status.py` 查看四组并列进度。百分比表示已确认的负载字节，不是完成时间估计。验收后显示毫秒及相对 E4 的时间变化，负数表示更快。
- `full/batch.log` 记录启动、完成和错误。每个目录包含输入摘要、阶段动作、逐轮 DP 时间、实际跳数字节和抽样记录。A4 检查所有 QP 的实际交换机出口。DiffR 在接收端核对实际走过的路径，逐个有向 Leaf 对检查发送预算和接收字节。
- `full/results.csv` 在第一组通过后生成。`full/comparison.csv` 只引用通过校验的 E4，尚无对应结果时留空。可运行 `python -B validate_routes.py` 重新校验已结束的新增任务并刷新对照。`improvement_pct` 为节省时间百分比，正数表示更快。专家 DP 是 DP 的子项。反馈、乱序等只在 DiffR 下统计，A4 的空白不代表零。
- `smoke01/checks.csv` 是单独的 12 个小流量检查（1/1024），不用于原量性能排名。小流量检查中，256 卡两种 DiffR 的总绕路比例接近 50%，但限额版有实际拦截；576 卡不限版约 56.25%，限额版约 50%。此处的路径比例不是原量实验结果。

## 复现

需要原仓库、本机 ns-3 构建和已生成的 E4 输入，在新的输出目录中运行，避免覆盖已有结果。依次运行 `python -B compile_study.py`、`python -B run_routes.py smoke smoke01`、`python -B validate_routes.py smoke01` 和 `python -B run_routes.py start smoke01`。最后一步重新检查全部小流量结果，逐项对比基线输入，拒绝覆盖现有 full 目录。训练专用构建只保留实际路径及汇总统计，不保存逐端口密集时间窗口。
