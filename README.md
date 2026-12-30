# MyDrClient · 华南理工大学校园网

MyDrClient 是面向华南理工大学有线校园网的中文桌面客户端。两个版本均支持网卡选择、登录、断开、托盘和连接诊断。关闭窗口默认留在托盘，退出程序会结束认证。

从 [最新 Release](https://github.com/Anchirit/SCUT-CampusNet-Client/releases/latest) 下载对应的文件。

| 系统 | 下载文件 | 认证与重连 |
| --- | --- | --- |
| Windows 10 / 11 x64 | `MyDrClient.exe` | 内置认证实现，使用 Npcap，登录后自动重连 |
| Ubuntu 22.04+ amd64 | `mydrclient_1.2.0_amd64.deb` | GTK 4 界面，随包提供 Dr.COM 后台，登录后支持自动重连 |

## Windows

1. 双击 `MyDrClient.exe`。无需单独安装 Python、Qt 或学校客户端。
2. 如果提示“需要 Npcap”，点击“打开 Npcap 官方下载页”，运行官方安装程序并使用默认选项。完成后点击“重新检测”，或等待窗口自动检测。
3. 选择有线网卡，输入校园网账号和密码，点击“连接校园网”。

登录后遇到服务器下线、网线断开、地址变化或心跳超时，客户端会自动重试。点击“停止重连”、主动断开或退出即可停止。明确的账号或密码错误需要手动处理。

[Windows 使用说明、构建步骤和驱动验证](windows/README.md)

## Ubuntu 22.04

先退出已有客户端，在下载目录执行以下命令。安装需要管理员权限，日常运行使用普通用户。

```bash
sudo apt install ./mydrclient_1.2.0_amd64.deb
```

从应用菜单打开 **MyDrClient 校园网**。安装包包含需要 SetUID 权限的 32 位认证后台，系统内核需支持运行该后台。升级或卸载前请从托盘退出。

勾选“断线后自动重连”（默认开启）后，登录成功期间遇到服务器下线、链路断开、IPv4 丢失/变化、后台意外退出或系统休眠恢复，客户端会自动重试，链路与 IPv4 恢复时快速重连。点击“停止重连”、主动断开、取消勾选或退出程序即可停止；明确的账号或密码错误会直接停止重试。

[Ubuntu 使用说明、源码运行与构建步骤](docs/ubuntu.md) · [Ubuntu 验证记录](docs/verification.md)

![Ubuntu 界面，使用模拟网卡和测试地址](docs/images/preview.png)

## 连接与隐私

- 连接前请退出其他认证客户端，确认所选网卡有校园网 IPv4 地址。若同时使用 Wi-Fi 且用户属性校验超时，请检查认证服务器的有线出口。
- 只有完成 802.1X 和后续用户属性校验才会显示“已连接”。Windows 版还会等待首轮心跳确认。
- 账号和网卡偏好保存在本机。密码默认不保存，勾选后使用 Windows 凭据管理器或 Ubuntu 系统密钥环。发布包不包含个人配置和诊断记录。
- 下载页提供 `SHA256SUMS`。Windows 可用 `Get-FileHash .\MyDrClient.exe` 核对摘要，Ubuntu 可在下载目录执行 `sha256sum --ignore-missing -c SHA256SUMS`。

## 来源

Windows 认证实现参考 [scutclient](https://github.com/scutclient/scutclient)，按 [GNU AGPL v3](windows/COPYING) 提供。Npcap 由用户单独安装。Ubuntu 随包提供的 Dr.COM 二进制和资源归原权利人所有。MyDrClient 是独立客户端。
