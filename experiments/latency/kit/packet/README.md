# GPT-22B 缩量训练网络回放

本表单独编号 hybrid1024，不计入原量训练矩阵。packet/dense.csv 为每组回放，summary.csv 先逐种子配对，再取中位数。每个 serial/ 子目录有输入哈希、七步时间、每步全部 1F1B 动作的本地和远端就绪时间、实际抽样选路与计数。只计最后五步。时间单位见列名，吞吐以 5 × GBS × 2048 除以五步秒数。固定通信缩放后的合成值不代表真实训练吞吐。

- 逻辑图复用 kit/screen 的 GPT-22B 日程，合计 48 层，TP8、PP8，每个 stage 6 层，DP4 或 DP9，96 个微批。P0 物理映射，跨机 PP 与 DP 均同轨。计算来自本地模板，TP 采用同一解析近似，按段四舍五入到 ns。每步末尾更新占用 34.021 ms，是模板代理值，不是测得的 AdamW 性能。
- 跨机 PP 和 DP 使用 SimAI 自带的 ns-3 设备、队列、RDMA、ACK、PFC 和链路模型，固定 128 MiB 缓冲，MTU 净荷 9000 B，配置与上层 transport.conf 比较。每条 PP 24 KiB；DP 输入每卡 1,990,656 B，按 BF16 元素切 Ring，分块余数不丢。全部链路速率不缩放。QP 完成取发送端收到最终确认的回调，包含 ACK 的回程；不能当成只算前向传播的单程时延。
- 同一 stage 的同一动作按所有副本同步推进。每个前向或反向结束直接发 PP，发送方不等远端收到才能做下一动作；接收方必须同时满足本地前驱和对应 PP 全部 QP 完成。反向全部完成后该 stage 开始 DP，每一轮等本 stage 全部分片完成；不同 stage 可以交错。最后一个 stage 更新完毕才启动下一步。保留每次较晚前驱的计算、TP、PP 分解，再加该 stage 的 DP 和更新；不将所有 stage 的等待求和。这里的分解归属到实际阻塞的操作，未将排队时间反向重分给占用链路的其他流。
- E1、E4 严格按 source/paths.py 的 SHA-256 候选规则和端口束选择。GPU 和各交换机访问同一个仅保存活动 QP 的表，退出时核验源端命中、每个交换机逐包命中、净荷总量和所有活动发送已清空。异常重传或跳过交换机都会让单元失败。draws.csv 按操作类型、步和消息序号抽样，与原包的 choose 重新核对。不是 Packet-DLB。
- 试运行启用分区事件队列，即使设置为一线程，部分双口场景仍出现了实际回调当前时间与依赖最晚到达时间不一致的情况。试运行的 22 个单元全部退出统计。正式训练回放统一显式使用 DefaultSimulatorImpl，不改已有通信实验的后端。不能据此推断其他驱动中所有时间波动的原因。正式结果只取 serial/，不与先前的试运行混合。
- 本后端是专用的训练日程重放，不是原始 AstraSim 全过程或 GPU 硬件实测。没有测 MoE 的包级训练，MoE 见另表的缩量容量估算。推演原量训练或为所有规模做性能排序超出了本实验能回答的范围。

## 复现

在原仓库生成 kit/screen 下的 1/1024 输入后，从 kit/packet 运行。使用与第一轮相同的编译环境、本机 ns-3 编译缓存、libcrypto.so.3、Python 3.10+ 和项目绘图依赖。首次运行要求空的 build 和 serial 目录。按机器资源设 LAT_JOBS，默认每批最多 6 个进程。

```bash
python -B compile.py
python -B run.py Dense E1 256 Mix,ROFT,HPN,RO,ZCube 17,37,59,83,109
python -B run.py Dense E4 256 Mix,ROFT,HPN,RO,ZCube 17,37,59,83,109
python -B run.py Dense E1 576 Mix,MixFull,ROFT,HPN,RO,ZCube 17
python -B run.py Dense E4 576 Mix,MixFull,ROFT,HPN,RO,ZCube 17
python -B validate.py
python -B -m unittest -v test_replay
python -B panels.py
```

validate.py 重新读取 1F1B 顺序、实际就绪时间、各前驱和传输字节，重建关键路径；也核对同档容量模型的逐步通信量。测试包含三种负例：迟到的 PP 输入、梯度字节被改动、等待被误记为计算。此处的减量板块不使用原量 run_id，也不将初版库与本版库的种子拼在一起。
