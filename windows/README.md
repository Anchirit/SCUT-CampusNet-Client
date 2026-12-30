# MyDrClient for Windows

面向华南理工大学有线校园网的 Windows x64 客户端。程序直接完成 802.1X、Dr.COM 用户属性校验、保活和退出。双击 `dist/windows/MyDrClient.exe` 即可运行，已包含 Python 和 Qt，无需安装华工官方客户端或 Linux 环境。

## 运行条件

- Windows 10 或 11 x64，使用 [Npcap](https://npcap.com/#download) 收发有线 802.1X 报文。
- 物理以太网卡已接入校园网，并按学校分配的信息配置 IPv4。
- 退出其他校园网认证客户端，释放 UDP 61440。程序会为认证流量指定所选网卡和本地 IPv4。若同时开启 Wi-Fi，仍出现用户属性校验超时，请检查到 `202.38.210.131` 的路由。
- 适用于 SCUT 的 802.1X 和 Dr.COM 组合认证。校园网服务器地址和报文格式沿用下述 scutclient 版本。

## 使用

客户端启动和登录前会检查 Npcap 服务及动态库。首次使用时，如果显示“需要 Npcap”，点击“打开 Npcap 官方下载页”，下载并运行官方安装程序，选择默认选项。安装后点击“重新检测”，窗口可见时也会每 5 秒自动检测。若提示服务未运行，请先启动服务或重启电脑。若安装时限制了仅管理员访问，请确认当前用户有权打开网卡。

1. 选择有线网卡，核对链路状态、IPv4 和 MAC。
2. 输入校园网账号和密码，点击“连接校园网”。账号和密码的上限分别为 32 和 35 个 UTF-8 字节。
3. 完成 802.1X、用户属性校验和首轮心跳后，界面显示“已连接”。点击“连接诊断”查看本次运行的最近 60 条状态消息。
4. 默认关闭窗口后留在托盘，点击托盘图标或再次打开程序可恢复窗口。托盘菜单支持断开连接、停止重连和退出。按 Ctrl+Q 可退出。
5. “断开连接”“停止重连”和退出都会终止重试。断开时发送 EAPOL Logoff 并释放网卡及 UDP 端口。

登录成功后，服务器下线、心跳超时、网卡移除、网线断开、地址变化、网络通信错误或系统暂停后恢复会触发重新认证。程序按原网卡 GUID 重新查找网卡并读取当前 IPv4，等待时间依次为 2、4、8、16、32、60 秒，随后每 60 秒重试。重新上线后重置计数。首次登录失败或收到明确的账号、密码、额度等拒绝信息时，需要用户检查后再登录。

程序在当前会话内保留密码用于重连。勾选保存密码后，成功登录时写入 Windows 凭据管理器的 `io.github.Anchirit.MyDrClient/SCUT` 条目。取消勾选会尝试删除该条目。账号、网卡选择和关闭行为保存在当前用户的 Qt 设置中。诊断信息只在运行期间保留。

## 构建和验证

在项目根目录使用 Windows x64 Python 3.13 运行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r windows\requirements.txt
.\.venv\Scripts\python.exe windows\test_session.py -v
.\.venv\Scripts\python.exe windows\build.py
```

测试使用模拟网卡和模拟服务器，覆盖报文布局、用户属性超时、认证拒绝、服务器主动断线、本地断线、恢复和取消重试。构建产物为 `dist/windows/MyDrClient.exe`。Windows 11 上已检查 EXE 启动、单实例、实际网卡枚举、Npcap 过滤器和 UDP 端口绑定。实际认证成功需要在华工有线校园网上用有效账号验证。

## Windows 原生有线认证验证

在 Windows 11 上调用 [EapHostPeerGetMethods](https://learn.microsoft.com/windows/win32/api/eaphostpeerconfigapis/nf-eaphostpeerconfigapis-eaphostpeergetmethods)，返回 9 种可用方法，类型编号为 13、25、26、18、21、23、50、55、254。华工客户端使用的 EAP-MD5（类型 4）缺失。

自定义 EAP 方法需要[安装并注册 DLL](https://learn.microsoft.com/en-us/windows/win32/eaphost/installing-an-eap-method)。Windows SDK 的 `eapmethodpeerapis.h` 将 `EapPeerGetIdentity` 的身份输出定义为 `LPWSTR`。本项目的 [身份响应](packets.py) 在账号后附加空字节、标记和四字节 IPv4 地址。使用测试账号和地址检查时，按字符串终止符读取会丢失后续数据。要替换 Npcap，还需验证交换机是否接受另一种身份格式，并完成实际登录、保活和重连测试。当前发布版继续使用 Npcap。

## 来源与许可

Windows 认证代码参考 [scutclient](https://github.com/scutclient/scutclient/tree/8c81f5d8968420e9dc13181a5f9295d2de10b14a) 的 `auth.c`、`drcom.c`、`functions.c` 和 `info.c`，将 Linux 网络接口与协议处理移植到 Python，增加 Windows 图形界面和自动重连。Windows 版按 [GNU AGPL v3](COPYING) 提供，发布二进制时请同时提供相应源码和构建说明。第三方组件遵循各自许可。Npcap 由用户单独安装。
