# IPGW-AutoConnect

东北大学校园网自动登录工具，支持 Windows、macOS 和 Linux。程序定期检查认证状态，掉线后尝试重连。Windows 可在登录桌面前自动联网，macOS 和 Linux 可在用户登录桌面后自动联网。

## 下载与首次使用（1.5.0）

| 系统 | 下载 | 使用方法 |
| --- | --- | --- |
| Windows | [IPGW-AutoConnect.zip](https://github.com/sg1997k/IPGW-AutoConnect/releases/latest/download/IPGW-AutoConnect.zip) | 完整解压，保留同级 `assets/`，双击 `IPGW-AutoConnect.exe`。 |
| macOS · Apple 芯片 | [IPGW-AutoConnect-macOS-arm64.zip](https://github.com/sg1997k/IPGW-AutoConnect/releases/latest/download/IPGW-AutoConnect-macOS-arm64.zip) | 解压后将 `IPGW-AutoConnect.app` 移到「应用程序」再打开。 |
| macOS · Intel | [IPGW-AutoConnect-macOS-x86_64.zip](https://github.com/sg1997k/IPGW-AutoConnect/releases/latest/download/IPGW-AutoConnect-macOS-x86_64.zip) | 同上。 |
| Linux · x86_64 | [IPGW-AutoConnect-Linux-x86_64.tar.gz](https://github.com/sg1997k/IPGW-AutoConnect/releases/latest/download/IPGW-AutoConnect-Linux-x86_64.tar.gz) | 完整解压，运行 `IPGW-AutoConnect/IPGW-AutoConnect`，保留可执行文件旁的 `_internal/`。 |

macOS 版未经 Apple Developer ID 签名或公证，系统可能阻止打开。请核实下载来源，勿关闭系统安全机制。Linux 版在 Ubuntu 22.04 上构建，需要图形桌面、EGL、XCB 运行库及中文字体。Ubuntu 上若缺少图形库，可以使用 `sudo apt install libegl1 libgl1 libopengl0 libxkbcommon-x11-0 libxcb-cursor0 fonts-noto-cjk` 补齐。其他发行版的兼容性未经验证。

1. 将程序放到固定位置，用普通用户身份运行。输入东北大学统一身份认证账号（学号或工号）和密码，点击「保存设置」。
2. 点击「立即重连」，确认界面显示「已认证在线」。
3. 如需自动启动，Windows 打开「开机自动联网」并通过管理员授权。macOS 或 Linux 勾选「登录后自动联网」，分别使用 LaunchAgent 或 XDG 桌面自启动项，下次登录桌面时生效。

[版本记录](https://github.com/sg1997k/IPGW-AutoConnect/releases)

<img src="screenshot.png" width="370" alt="校园网和三档网络模式">

## 网络模式

桌面程序启动时默认尝试「智能选择」，会将系统 HTTP 和 HTTPS 代理临时指向本机转发端口。可在主窗口或菜单中切换模式。选回「智能选择」可解除整机限制，**退出程序**才会停止转发并尝试恢复原系统代理和本工具切换过的节点。

| 模式 | 行为 |
| --- | --- |
| 强制 IPv6 | 在整台电脑上阻止非回环 IPv4 流量。没有可用的 IPv6 线路时可能断网。 |
| 智能选择 | 普通直连优先 IPv6，失败后再试 IPv4。仅检测到 IPv4 隧道时，新直连请求走 IPv4。串联时仅对支持配对的节点自动选线。 |
| 强制 IPv4 | 在整台电脑上阻止非回环 IPv6 流量。没有可用的 IPv4 线路时可能断网。 |

**远程操作注意**　强制模式需要管理员授权，可能中断远控、局域网、DNS 和校园网认证，也会影响 UDP 和忽略系统代理的程序。请在本机操作，确认网络正常后在倒计时内点击「保留」，否则程序会尝试回到「智能选择」。确认后，即使上游代理不可用，限制仍可能有效。

- Windows 使用[动态 WFP 过滤会话](https://learn.microsoft.com/en-us/windows/win32/fwp/object-management)，退出程序或过滤辅助进程终止时解除限制。开机联网任务不启用强制模式。
- Linux 需要桌面授权代理、`pkexec` 和 nftables（`nft`）。macOS 使用 PF，若系统授权接口不可用、现有 PF 规则或连接状态不兼容，程序会拒绝启用强制模式。
- macOS 和 Linux 正常退出时会尝试移除临时过滤规则。若过滤辅助进程被强制终止（如 `SIGKILL`），规则可能残留。遇到清理失败或断网，请在本机检查系统代理和防火墙，必要时请管理员核对 Linux 的 `ipgw_` 前缀表或 macOS 的 `com.apple/000.ipgw_` 前缀锚点。

### 系统代理和 VPN

自动设置系统代理支持 Windows、macOS 当前主网络服务（`networksetup`）和 Linux GNOME 桌面（`gsettings`），需系统允许读写代理设置。其他 Linux 桌面或权限不足时，网络模式可能不可用，校园网认证和掉线重连仍可单独运行。

- **打开本机代理**　系统代理指向本机 HTTP 或混合端口时，本工具自动把请求转给该代理，沿用其分流规则。即使没有配对节点也能串联。上游连接失败时不会绕过代理直连。
- **代理重启或改写设置**　如果其他程序重新设为同一个上游端口，本工具让出系统代理设置，保留正在转发的连接。此后新请求可直接进入原代理。智能模式下更换本机上游端口时，已建连接仍用原端口，新请求使用新端口。上游进程本身退出或断开连接时，应用仍需重连。
- **关闭系统代理**　检测到代理设置被清空后，等待至少 3 秒再确认，避免重启期间立即切到直连。保持关闭时，本工具恢复按系统路由直连。普通直连对同一主机和端口探测到 IPv6 失败、IPv4 成功后，接下来 60 秒优先复用 IPv4 选择，若它也失败会立即重试 IPv6。
- **虚拟网卡**　智能模式约每 15 秒查询系统为几个公网地址选择的出口，查询本身不发包。只有 IPv4 样本都走隧道且 IPv6 样本均未发现隧道时，新直连请求才限定到 IPv4。检测到隧道和本机代理并存时，自动选线交给上游。仅安装 VPN、仅存在虚拟网卡或只接管个别目的地都不足以判断所有流量的路径。特殊网卡名称、按应用分流和缺少 Linux 的 `ip` 命令等情况可能无法识别。识别结果不能证明隧道外层使用 IPv6 或流量免计费。
- **PAC、远端代理等不支持的配置**　本工具不接管，也不会擅自改为直连。macOS 和 GNOME 仅接管兼容的直连配置，或 HTTP 和 HTTPS 同时指向 `127.0.0.1` 或 `localhost` 同一端口的无认证代理。

智能模式只转发使用系统 HTTP / HTTPS 代理的请求。切换上游节点时，共用该节点组的其他应用也可能受影响。切换模式会断开本工具转发的旧连接，下载中断后需由原应用重试或续传。本工具不解密 HTTPS，也不会重放已发出的请求。托盘图标悬停显示本工具转发的接收量，不能用它推算账单。

直连且强制 IPv6 时，若本机无法解析公网域名，内置代理可通过 IPv6 向[阿里公共 DNS](https://www.alidns.com/)加密查询 AAAA 记录，不修改网卡的 DNS。

### 自动切换上游节点的条件

以 Clash Verge Rev 为例，自动切换的是**本机到代理服务器**的线路。即使这段使用 IPv6，代理服务器仍可访问只有 IPv4 的网站。

- 需能访问 [Mihomo 本机控制接口](https://wiki.metacubex.one/en/api/)（Windows 命名管道，macOS 和 Linux 为 Unix 套接字），使用规则模式，`MATCH` 指向手动选择组。建议关闭 TUN 和系统代理守护，避免路由干扰或多个程序争用系统代理。
- 当前节点需有同协议的另一条线路，名称仅末尾的 `4` 和 `6` 不同，如 `VPS-v4`、`VPS-v6`。服务器地址族必须相符。域名节点需明确指定 `ip-version: ipv4` 或 `ipv6`。
- 配对成功后，强制模式选择对应节点。智能模式首次检测优先选择可用的 IPv6。稳定运行期间，连续两轮 IPv6 检测失败且 IPv4 可用才切换。回到 IPv6 需要连续两轮成功且在 IPv4 上停留至少 120 秒。当前 IPv4 也不可用时可提前恢复。两边都不通会保留当前节点。检测到用户手动换线时停止自动改选。

程序只读本地生效配置，通过本机接口切换节点，不改订阅文件。Windows 系统代理快照临时存放于当前用户的注册表 `HKCU\Software\IPGW-AutoConnect`。macOS 和 Linux 将代理快照和节点恢复记录保存在用户配置目录。恢复时若发现用户已另行修改代理或切换节点，就不覆盖新设置。

[东北大学信网办指南第 5 条](https://xwb.neu.edu.cn/2019/0909/c10010a262842/page.htm)说明，校园网访问 IPv6 资源不计流量。智能模式可能使用计费的 IPv4，最终请以学校网关统计为准。使用网络服务时请遵守校园网规定。

## Windows 无人值守开机联网

「开机自动联网」会创建 Windows 计划任务。计算机启动时，任务以 `SYSTEM` 身份运行程序的无界面模式，在登录桌面前检查并恢复校园网认证。登录桌面后，程序可通过登录启动项缩小到系统托盘。

定时重启或断电恢复后自动开机需要在 Windows 或设备上另行配置。开机后仍需有线网络或 Wi-Fi 已接入，且设备能访问校园网认证服务。要用远程桌面、Tailscale、ToDesk 等工具连回电脑，还需要远程服务能在登录前启动，并且远程访问所需的网络路径可用。

启用后重启电脑并停留在登录界面，从另一台设备测试实际使用的远程连接。随后查看程序目录下的 `logs/auto.log`，确认有本次开机的运行和认证记录。开机阶段认证失败时，无界面模式会重试。若日志显示「域名解析失败」，检查开机阶段的网络接入和 DNS。若显示认证失败，先用学校统一身份认证网页核对账号状态和密码。

## 开着 VPN 时怎样判断是否掉线

程序先向东北大学校园网网关查询认证状态。网关超时、断开连接或返回无法识别的内容时，界面显示「待确认」，后台稍后复查，不提交账号密码。若通过当前系统网络路径访问华为的 HTTPS 连通性检测地址（失败后再试 Google），收到预期的 204 响应，界面显示「网络可用」。这些探测请求不携带校园网账号、密码或 Cookie。

只有网关明确回复当前连接未认证、且未检测到可用外网时，程序才会尝试自动认证。托盘和开机后台共用这套判断。真正掉线时会继续尝试恢复，连续失败时逐步延长间隔。

若强制 IPv6 下无法访问只支持 IPv4 的网关或 DNS，可点「立即重连」，按提示选择是否切回智能选择。默认保留强制 IPv6，程序不会私自放行 IPv4。切换网络模式后会立即重新检查认证状态。

反馈问题时请附上出错时间和附近几行 `logs/network.log`。该文件位于 Windows 程序目录或 macOS、Linux 用户配置目录下，只记录时间、模式、隧道判断、转发策略和认证结果等固定代号，不记录账号、密码、访问的域名、IP 或节点名称。日志到 256 KiB 后保留上一份，目录不可写时跳过。策略 `chain` 表示串联本机代理，`yield` 表示已让出系统代理设置，`paired-v4` 或 `paired-v6` 表示配对线路，`tunnel` 表示检测到隧道，`direct` 表示按系统路由直连。

## 日常使用

- **自动重连**　按设定的分钟或小时间隔检查网络状态，检测到掉线后尝试重新认证。
- **手动操作**　在界面保存设置、立即重连或注销当前校园网会话。状态区显示认证状态、上线时间、在线设备数、剩余流量和运行日志。
- **Windows 系统托盘**　关闭窗口后程序会留在托盘。双击图标可重新打开设置，右键菜单可重连、刷新状态或退出托盘界面。
- **macOS 和 Linux**　Qt 界面可从菜单栏、系统托盘或窗口右上角「···」操作。有托盘时关闭窗口会隐藏到后台，需从菜单选择「退出」才能停止程序。无托盘时关闭窗口即退出。

校园网认证请求直连学校认证服务，不使用系统代理。统一身份认证页面使用 HTTPS 并校验证书。现有网关协议仍有 HTTP 环节，建议只在可信校园网络环境中使用。

**密码以明文保存在 `config.json` 中。** 请勿分享该文件，分发程序请使用原始下载包。

| 系统 | 配置目录 |
| --- | --- |
| Windows | `IPGW-AutoConnect.exe` 所在目录 |
| macOS | `~/Library/Application Support/IPGW-AutoConnect/` |
| Linux | `$XDG_CONFIG_HOME/ipgw-autoconnect/`，默认 `~/.config/ipgw-autoconnect/` |

## 更新、迁移与卸载

在程序菜单中选择「检查更新」可立即查询 GitHub 上的最新正式版。有新版时，确认后会在浏览器打开本项目对应的发布页，供你查看说明和下载。程序不会自行安装或覆盖文件。

桌面程序启动约 30 秒后会检查是否已到自动检查时间。每 24 小时最多自动查询一次，遇到新版本仅提醒一次。检查只请求公开的版本信息，不上传校园网账号或配置。开机无界面任务不检查更新。

自启动项记录程序的绝对路径。更新、移动或卸载前，先关闭「开机自动联网」或「登录后自动联网」，从菜单退出程序，确认代理和过滤已恢复。更新或移动时可在本机备份 `config.json`，换到新位置后重新启用自启动，重启或重新登录验证。卸载时，macOS 仅移除应用本身，Windows 和 Linux 删除本程序的解压目录。若不再保留账号，请一并删除相应配置文件。

## 从源码运行

三个平台使用 [app_version.py](app_version.py) 中的版本号。建议在目标系统和架构上使用 Python 3.11，在项目根目录执行以下命令。Windows 也可在安装依赖后双击 `启动.bat`。

```sh
python -m pip install -r requirements.txt
python app.py
```

以下命令可运行离线测试，并使用通用的 PyInstaller 配置在当前平台打包。

```sh
python -m unittest discover -v
python -m pip install "pyinstaller>=6,<7"
python -m PyInstaller IPGW-AutoConnect.spec
```

跨平台验证范围为离线模拟测试和无显示环境下的 Qt 界面启动自检，未验证真实校园网认证、桌面登录自启动或管理员授权下的代理与防火墙切换。

## 许可与致谢

代码采用 [MIT 许可证](LICENSE)。认证实现参考 [Neboer/ipgw-py-manager](https://github.com/Neboer/ipgw-py-manager)，使用[东北大学校园网认证服务](https://ipgw.neu.edu.cn/)。界面与打包使用 CustomTkinter、pystray、Pillow、PySide6 和 PyInstaller。

供本校师生使用，请遵守学校网络使用规定。校徽和实验室标志按学校对标识素材的规定使用。
