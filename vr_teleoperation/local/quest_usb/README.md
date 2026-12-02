# USB 手柄传输

`relay.go` 是头显端回环 UDP 接收器，仅绑定 `127.0.0.1:5006`。由 `hand_usb_source.py` 通过物理 USB ADB 临时启动，不注册服务、不使用 root，不接触机器人。USB 文件已部署到本工作机 `vr_teleoperation/deps/hand-usb-relay/relay-arm64`，下次使用无需重复编译。首次部署及后续使用均核对二进制 SHA-256。

主机一次仅发一个带序号的请求。应答附每个真实数据报的内核接收时间到应答打包的间隔；主机再加整个请求往返耗时，得到从头显内核收到 UDP 到主机处理时的保守年龄上限，不需要同步两个系统的壁钟。这不是相机曝光、Quest 追踪传感器的延迟测量。过期包不产生运动目标，B 只作停止；传输故障锁定会话，不自动重连。`capture` 不另起预检进程：只由正式 leader 在接管 USB 后确认新鲜输入，驱动才允许打开总线。

本版本二进制使用 Ubuntu Jammy Go 1.18.1、无第三方模块构建。从仓库根目录重建：

```bash
mkdir -p vr_teleoperation/deps/hand-usb-relay
GO111MODULE=off CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build \
  -trimpath -ldflags='-s -w -buildid=' \
  -o vr_teleoperation/deps/hand-usb-relay/relay-arm64 \
  vr_teleoperation/local/quest_usb/relay.go
sha256sum vr_teleoperation/deps/hand-usb-relay/relay-arm64
```

摘要必须与 `hand_usb_source.py` 的 `DIGEST` 相同；编译器升级或源码变化要重新审查，不要直接跳过校验。
