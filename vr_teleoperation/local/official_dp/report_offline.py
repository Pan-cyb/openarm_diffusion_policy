"""Write a compact Chinese report from completed, pinned offline artifacts."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def run(root):
    ev = json.loads((root/"evaluation/evaluation.json").read_text())
    assert ev["hold_matches_previous"] and ev["finite"]["predictions"]
    ep = [json.loads(line) for line in (root/"logs.json.txt").read_text().splitlines()]
    last = ep[-1]
    ident = ev["identity"]
    assert last["global_step"] == ident["global_step"] and last["epoch"] == ident["epoch"] == 26
    arch = {"DiffusionUnetHybridImagePolicy": "U-Net",
            "DiffusionTransformerHybridImagePolicy": "Transformer"}[ident["policy_target"].split(".")[-1]]
    metrics = {f"official_{arch}": ev["official_ema"], **ev["previous_metrics"]}
    cnn_eval = root.parent/"baseline/evaluation/evaluation.json"
    if arch == "Transformer" and cnn_eval.is_file():
        cnn = json.loads(cnn_eval.read_text())
        assert cnn["identity"]["dataset_sha256"] == ident["dataset_sha256"]
        assert cnn["config"]["evaluation_seeds"] == ev["config"]["evaluation_seeds"]
        metrics = {"official_U-Net": cnn["official_ema"], **metrics}
    table = "\n".join(f"| {k} | {v['normalized_mae']:.4f} | {v['arm_mae_native']:.4f} | {v['gripper_mae_native']:.4f} |"
                      for k,v in metrics.items())
    lines = [
        f"# 官方视觉 {arch}：OpenArm 离线结果",
        f"实际运行 `{ident['workspace_target']}`、`{ident['policy_target']}`。上游 commit `{ident['official_upstream']['commit']}`。没有在真机上运行该模型。",
        f"最终 checkpoint SHA-256：`{ident['checkpoint_sha256']}`。读取 `ema_model`，实际加载状态哈希与保存状态一致。末次更新编号 {last['global_step']}（从 0 起计，共 {last['global_step']+1} 次）。",
        "同一 18/4 数据划分，在 7、12、17、22 四条完整留出轨迹的 644 个锚点上比较未来 8 步，3 次采样。这里用此前相同的训练集动作尺度计分，不是各模型各自的内部 loss。",
        "| 模型 | 归一化 MAE | 双臂 14 轴 MAE (rad) | 夹爪 MAE (rad) |\n| --- | ---: | ---: | ---: |\n"+table,
        "同一数据及评分，不是同一计算预算：官方模型四路视觉骨干、batch 8、27 epoch、EMA、DDIM 8 次采样；本地两版各 10,000 步、batch 16。不能将差值归因给其中某个单独因素。",
    ]
    rec = root/"recovery.json"
    if rec.exists():
        recovery = json.loads(rec.read_text())
        cases = recovery["cases"]
        lines.append("在之前 CNN 的固定实机录像上数值测试官方模型。下表为 2 秒后左末端到示范 11 首次闭爪位置的距离减少量（cm，正值更近，5 个种子中位数）；括号为 100 个数值目标中按现有门控会被拒绝的次数，数值诊断只计数、不执行门控。该点不是实测把手坐标。录像不随动作变化，关节按限速理想跟随，不模拟接触，不是真实成功率。")
        times = ["| 输入窗口 | 1 步 | 2 步 | 4 步 | 6 步 |","| --- | ---: | ---: | ---: | ---: |"]
        for start,label in [(1,"起步"),(21,"已滞后约 2 秒")]:
            fields = []
            for p in (1,2,4,6):
                v = cases[f"trial{start}/{p}"]
                fields.append(f"{np.median([r['closer_cm'] for r in v]):+.2f} ({sum(r['guard_reject_ticks'] for r in v)})")
            times.append(f"| {label} | "+" | ".join(fields)+" |")
        lines.append("\n".join(times))
        latency = recovery["batch1_predict_ms"]
        lines.append(f"本机 CUDA 单样本 predict_action 用时（去掉首个调用，n={latency['n']}）："
                     f"中位数 {latency['median']:.1f} ms，P95 {latency['p95']:.1f} ms。"
                     "不含图像采集、输入搬运、传输或执行延迟。")
    val = [r for r in ep if "val_loss" in r]
    fig, axes = plt.subplots(1,2,figsize=(10,4),constrained_layout=True)
    axes[0].plot([r["epoch"]+1 for r in val], [r["val_loss"] for r in val], "o-",color="#227768")
    axes[0].set(xlabel="completed epoch",ylabel="denoising validation loss",yscale="log")
    axes[1].bar(list(metrics),[v["normalized_mae"] for v in metrics.values()],
                color=["#227768","#b75330","#477399","#777777"])
    axes[1].set(ylabel="8-step normalized MAE (lower is better)")
    axes[1].tick_params(axis="x",labelrotation=12)
    fig.savefig(root/"comparison.png",dpi=145);plt.close(fig)
    (root/"结果.md").write_text("\n\n".join(lines)+"\n",encoding="utf-8")


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("root",type=Path)
    run(p.parse_args().root)
