# AIDC Latency 配置包：本地运行说明

后续的 A4 / D4、负载、Placement 和缩量训练请先看 [汇总报告](local/REPORT.md)、[路由说明](local/README.md) 和 [训练回放](packet/README.md)。本页以下的“不支持”仅指第一版固定路径驱动。两版通信清单的并集在 local/coverage.csv，缩量训练另表保存。

结论见 REPORT.md。原包展开到 source/，原文件不被覆盖。所有脚本以 kit/ 为当前目录；仓库其余部分沿用本机 SimAI、ns-3 cmake-cache 和 AICB 模板。归档用于读结果和核验，不是独立的仿真器安装包。

## 数据分层

1. measured.csv、details.csv、comparison.csv 是按原 runs.csv 标识的微基准。前者使用原结果模板，后两者分别含补充诊断、原配对脚本的统计。study_status.csv 逐行列出哪些没有运行。A4、D4 对当前固定路径驱动标为不支持；清单中没有 RO Native，静态不可达项在 source/static_pairs.csv。空字段不是零。
2. scale_checks.csv、scale_summary.csv 是额外的 ns-3 小消息对照。每行 reference 指向原量 E4 单元。前表 PP 指标为 PP_span，后表为 PP_wait，即 PP_span 减去零网络参考。两个表均不回填主清单。
3. screen/（原字节的 1/1024）、screen_16/（1/16）是单独的容量模型。profiles.csv 是通信缩放与轨迹标识，estimated.csv 为每个种子的估算，shrink*.csv 为单次 7 步明细，开头两步不计时。scaled_summary.csv 先做同种子配对，scaled_table.csv 给出每个拓扑的估算中位时间和同档极差百分比；traffic_per_step.csv 是各档逐步数据量。PP、DP、EP 按实际网络有效载荷计，TP 是集合逻辑张量字节，不将两种口径相加。
4. cells/、scale_checks/ 下每组有 plan.json、metrics.json、link_bytes.csv。DP 另有 rings.csv，PP 另有 boundaries.csv。pp_stage_wait.csv 是各 stage 实际等待动作的统计，包含流水线填充、上游计算及通信；P99 的总体是该 stage 某方向的全部 512 个动作，未等待的动作为 0。不是各 stage 等待之和。PP 的 critical_group 是最后结束反向的模拟 rank，物理号需通过分组还原。link_bytes.csv 为有向链路净荷累计值，PP 端点为映射前的逻辑编号。PXN 的机内段另计入完成时间，不在外部链路表里。
5. 原始路由、接收和 FCT 保存在本机。归档仅含核验摘要、逐链路、逐 Ring、逐边界及逐步记录，不包含大日志或二进制。父目录为不同随机种子及映射的早期重建版，不并表。

## 复现

使用 Python 3.10+，本机环境为 vidur，另需 numpy、pandas、matplotlib、中日韩字体、C++17 以及已有的 SimAI 构建环境。初次运行前先依照父目录说明准备 inputs/。原包解到 source/，应能直接找到 source/runs.csv。正式重跑请使用空的输出目录，不能把旧目录当成新实验覆盖。不要在已有结果目录重新编译后继续配对。LAT_JOBS 可调并行数。

```bash
python -B protocol.py verify
python -B -m unittest -v test_protocol
python -B compile_kit.py
python -B protocol.py quick
python -B audit.py
python -B protocol.py paired
python -B audit.py paired
python -B micro.py pilot
python -B micro.py module
python -B check_scale.py
python -B finalize.py
```

固定路径构建仅在专用库中开启 AS_AIDC_FIXED_QP。source/paths.py 按逻辑消息和种子选路径。每个分片使用独立源端口。源网卡和经过的交换机都必须匹配事先给出的出口；缺表、重复、环路、实发不符、消息缺失等均不接受。E4 的驱动目录名为 spray，它只是复用四分片发送入口，不是 Adaptive 或 Packet-DLB。PXN 由矩阵驱动显式执行两段，机内整条到达后才放行网络段，不开隐式 PXN。模拟器配置冻结于 transport.json 和 ../transport.conf，非真机校准。

PP 按指定 P1 对 GPU 重编号。首个 ZCube E4 诊断中，旧共享库没有响应跳过 PP 网络的开关；其 ideal 子目录实际上有真实包。该单元只按真实流量复核并计一次，未把它用作零通信测量。全部方案的零网络参考统一由独立 1F1B 事件重放求得。新运行直接使用 real 目录。

```bash
g++ -O3 -std=c++17 -Wall -Wextra screen.cpp -o build/screen
LAT_SHRINK=1024 python -B scaled.py prepare
LAT_SHRINK=1024 python -B scaled.py run
LAT_SHRINK=16 python -B scaled.py prepare
LAT_SHRINK=16 python -B scaled.py run
python -B summarize_screen.py
python -B plot_report.py
python -B bundle.py
```

先生成 1/1024 档，因为另一档复用其不依赖消息大小的拓扑路径图。训练筛查使用 P0 及包中 Dense/MoE 网格，按导入的物理有向链路为每批通信预约容量，另计最长路径传播。每个 stage 内副本同步推进，不同 stage 可交叠；反向后按轮做共享梯度 Ring，再做专家副本 Ring。按 BF16 元素分配余数。共享与专家梯度各一次。TP 使用机内 Ring 的带宽和传播近似。计算沿用本地 AICB 模板，层重算不重复派发 EP；更新用模板的 grad_param_compute 代理。没有校准真实算子、显存、AdamW、包队列、拥塞控制或接收重排。容量筛查沿用候选端口束，消息哈希使用 SplitMix64 而不是原始包级 SHA-256；二者不逐流配对。每步所有 stage 完成之后重置空闲链路的相对时钟。

合成 MoE 使用 Philox 固定每个 token 的两个不同专家，所有拓扑与路由种子共用，不代表真实专家偏斜。相同层的 Dispatch、Combine 和反向交换复用相同计数，排除本地分配的物理发包。两个缩放档校验 token 轨迹逐字节相同。模板中非整除的 TP 张量字节向上取整。实际改变的是用于模拟的通信量，不是训练模型的数值精度。
