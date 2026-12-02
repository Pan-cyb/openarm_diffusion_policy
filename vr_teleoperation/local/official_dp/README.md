# OpenArm 抽屉任务：官方 Diffusion Policy 基线

这与本地 `dp_pilot/train_pair.py` 是两套训练产物。这里直接执行固定上游库的 `train.py`，通过 Hydra 继承 `train_diffusion_unet_real_hybrid_workspace.yaml`，不修改上游，不启动真机，不将 checkpoint 自动发布到工作台。

## 工作台入口

12 月 2 日合并 CNN 独立试验入口：`bash run_dp.sh --merged-cnn --inspect-only` 只读磁盘并做 GPU 推理；`bash run_dp.sh --merged-cnn` 打开操作员面板。② 仍到原加宽启动位，③ 使用本批训练示范 `real_20261202_153610/episodes/3` 第 1 帧（从 0 编号，全开夹爪）。不对实测姿态另加 4 cm。权重、四路参考图、姿态和训练清单已离线核对；未做真机验收。`--official-cnn` 保留原 22 条版本及示范 11。合并版不借用旧模型的 `--replay-only`。

**12 月 2 日合并训练（仅离线）**：`run_merged.sh` 使用原官方 `train.py`，依次训练视觉 U-Net CNN 和 Transformer，各 6 epoch、batch 8。数据来自 11 月 28 日 22 条和 12 月 2 日 52 条；旧划分 18/4 不变，新批按原示范键排序每第五条留出（42/10）。共 60 条训练、14 条验证。新旧启动方式不完全相同，未改写旧示范起点。只使用完整的 16 帧窗口（不 padding，不跨缺口）；训练 14,490 个窗口、验证 3,385 个。训练集拟合关节归一化，四相机输入顺序保持 global、chest、wrist_left、wrist_right。CNN、Transformer 使用相同划分；本轮未指定独立真机评估或自动发布。

此次运行目录 `vr_teleoperation/outputs/official_dp_20261202_merged74/`：`prepare.log` 为缓存进度，`data/manifest.json` 是逐片段来源及划分；`cnn/`、`transformer/` 分别保存解析后的配置、训练日志和权重。第二个模型只在第一个成功退出且有 checkpoint 后启动。`systemctl --user status openarm-dp-merged74-20261202.service` 查看后台任务。既有基线及真机入口不指向此目录。

11 月 29 日 15:04 会话后：按操作者要求，仅 `--official-cnn` 双臂 J1–J7 的原始预测目标相对反馈均允许 `±0.65 rad`，两侧夹爪仍为 `±1.05 rad`。电脑和驱动使用同一门限，驱动按新鲜反馈独立复核。实际关节限位、指令限速、跟踪保护及超时规则不变。这不是实机验收。

在仓库根目录运行，每次选一个。`--official-cnn` 是作者视觉 U-Net，`--official-transformer` 是作者视觉 Transformer；`--new-*` 和无参数命令仍是以前的本地策略。工作台核对已发布权重、示范 11 第 1 帧及四幅原始参考图，不把本地策略当回退替身。

```bash
# 仅磁盘/GPU：测试示范起点，或回看上次 CNN 的现场录像；不动机械臂
bash run_dp.sh --official-cnn --inspect-only
bash run_dp.sh --official-transformer --replay-only

# 本机操作者择一打开面板；不要与采集、训练或另一个工作台同时使用
bash run_dp.sh --official-cnn
bash run_dp.sh --official-transformer
```

两种模型都支持 `--inspect-only`、`--replay-only`。面板顺序：① 查双臂未使能状态；② 授权回启动位，官方 CNN 直接到与采集相同的宽位（相对厂商位左右各外移 4 cm，单段 4 秒），Transformer 仍回厂商位；③ 移到示范 11 第 1 帧的原始实测姿态，不叠加偏移；④ 核对场景后开始 DP。两者都走原 PD 和首条位置指令即开启的 100% 限幅模型重力，夹爪不加。

**本轮选型：优先 CNN 短试，Transformer 建议只做离线。** 最终 EMA 同预算的未来 8 步误差分别为 0.1107 / 0.1815，保持反馈为 0.1526。现场旧 CNN 录像前 4 秒，用实测关节逐帧算未来首步（种子 724），按现有门控 CNN 会拒绝 1/40（左 J5 偏差 0.542 rad），Transformer 26/40；示范起点 Transformer 左 J5 首步偏差约 0.992 rad。不能靠放宽门控解决。官方入口并行解码四路 JPEG；164 张图的时间戳和像素、两个模型各 40 个目标均与串行版相同。CNN 解码到目标的 P95 由 111.9 ms 降为 84.6 ms，Transformer 为 64.9 ms，两者本次并行离线样本都没有超 100 ms。这不涵盖 IPC、GUI、CAN 或电机响应。见[官方模型对照](../../outputs/official_dp_20261128/transformer/结果.md)。

策略前向使用作者 `predict_action` 及 EMA。现场每 100 ms 重算，只使用 `action_pred[0,2]`（未来第一步 `t+1`），不是当前点 `action[0,0]`，也不是一次执行 4 或 6 步。录像里的多步结果不要当成这个入口的实际表现。`--replay-only` 用原录像的前 41 帧、实测关节和四路 JPEG，解码后做 40 次单步预测，记录会被现有门控拒绝的目标数和推理链路耗时；不含现场 IPC/GUI/驱动延迟，也不预测真实接触结果。

| 原样使用作者实现 | OpenArm 适配或本次预算 |
| --- | --- |
| `TrainDiffusionUnetHybridWorkspace`（训练循环、优化器调用、验证、EMA、写 checkpoint） | NPZ 适配器，把四路 RGB、16 维反馈和 16 维 IK 目标组织成作者所需的字典 |
| `DiffusionUnetHybridImagePolicy`，robomimic 视觉编码器、GroupNorm、固定评估裁剪、条件 U-Net `[256,512,1024]` | 复用既有 10 Hz 训练图像 96×54，按原比例裁剪至 86×48；不是官方 Push-T 的分辨率 |
| 官方 ReplayBuffer、SequenceSampler（episode 内 padding）、LinearNormalizer、DDIM（训练时间网格 100，推理 8 次） | 固定训练 18 / 留出 4 整条；关节及动作归一化仅拟合训练集 |
| 2 帧观测，预测窗口 16，`predict_action` 返回长度 8 的动作段，EMA、AdamW、cosine、seed 42 | 6 GB GPU：batch 8，27 个完整 epoch × 374 batch = 10,098 次更新，非原始 600 epoch × batch 64 预算 |
| 官方真实任务 runner（`run()` 返回空字典，不打开设备） | 外加离线评估，用同四条留出轨迹和同尺度对照，不制造仿真或真机成功率；不使用 W&B 云端 |

本地上游：`openarm_v2/upstream/diffusion_policy`，Git `5ba07ac6661db573af695b419a7947ecb704690f`。公开来源：作者项目 `diffusion-policy.cs.columbia.edu`，仓库 `real-stanford/diffusion_policy`。本实验是**官方方法迁移到自采 OpenArm 数据**；不是在论文的原数据、环境、硬件、预算下复现论文分数。

## 查看产物

输出根：`vr_teleoperation/outputs/official_dp_20261128/baseline/`。

11 月 28 日已训练并评估完毕。[离线对比与录像诊断](../../outputs/official_dp_20261128/baseline/结果.md)：最终 EMA 的 8 步归一化 MAE 为 0.1107；本地 CNN 为 0.1021，Transformer 为 0.1183，不动为 0.1526。单看平均误差不能解释现场起步效果。官方模型只在离线环境跑过。

- `resolved.yaml`：实际送入官方 `train.py` 的完整 Hydra 配置；`console.log`、`logs.json.txt`：真实训练日志。
- `checkpoints/latest.ckpt`：本次最终 checkpoint（epoch 编号 26，更新编号 10097，均从 0 起）。官方 BaseWorkspace 格式，含 EMA、普通模型、优化器、归一化及配置。
- `evaluation/evaluation.json`、`evaluation/evaluation.npz`：独立评估完成后才生成。评估使用 EMA，并核对 EMA 权重和 normalizer。644 个验证锚点 × 三次采样，不是 1,932 个独立轨迹。
- 训练对齐不人为前移：原数据的 `obs[t]` 配 `action[t]`。官方返回的动作段索引 0 对应 `t`；对照旧模型“未来 8 步”时从 `action_pred[:,2:10]` 取 `t+1…t+8`，不是把 `action[:,0]` 当作未来首步。
- 不要将 `latest.ckpt` 放进旧 CNN 的 `pilot.pt` 路径或替换 `release.json`。当前 `run_dp.sh --new-cnn` 和 `--new-transformer` 仍指向以前的本地策略。

## 命令与依赖

Transformer 对照沿用相同 18/4 划分、训练预算和独立评估，继承 `train_diffusion_transformer_real_hybrid_workspace.yaml`（8 层、4 头、256 维条件 Transformer，作者 EMA 与 DDIM）。可用 `bash vr_teleoperation/local/official_dp/run_transformer.sh /绝对路径/新的实验目录` 重新训练和评估；不会覆盖已有结果。

从仓库根运行 `bash vr_teleoperation/local/official_dp/run_baseline.sh` 会写入**固定的新输出目录**；本次结果已经存在，脚本会拒绝覆盖。单独复跑训练需指定一个不存在的绝对路径：`bash vr_teleoperation/local/official_dp/train_offline.sh /绝对路径/新的实验目录`。脚本使用实机互斥锁，结束后释放。本次已结束的训练/留出验证服务名为 `openarm-official-hybrid-20261128.service`。

训练使用 `.venv-dp` 的 Python 3.10、PyTorch 1.12.1+cu116、robomimic 0.2.0、diffusers 0.11.1。缺少的官方采样器依赖安装在隔离路径 `vr_teleoperation/deps/official-dp-numba-0564`，不覆盖原 venv。PyPI 发布 wheel SHA-256（uv 使用 `--require-hashes --no-cache --no-deps`）：

- `numba==0.56.4`：`4e08e203b163ace08bad500b0c16f6092b1eb34fd1fce4feaf31a67a3a5ecf3b`
- `llvmlite==0.39.1`：`16f56eb1eec3cda3a5c526bc3f63594fc24e0c8d219375afeb336f289764c6c7`

未留下安装包、hash 临时文件或下载缓存；两步 smoke 测试的约 2.1 GB 临时 checkpoint 已清理，保留配置和日志。
