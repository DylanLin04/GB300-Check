# gb300-check · GB300 NVL72 整柜检查

**只登录第一台计算托盘（T01），只填 18 个管理地址。** 一条命令完成整柜配置清点、互联检查和单次功能验证，自动生成报告和补测清单。

| 在哪里 | 做什么 | 什么时候继续 |
|---|---|---|
| 联网电脑 | [1. 提前下载和打包](#1-提前下载和打包) | 看到“离线包校验通过”，带走两个文件 |
| T01 | [2. 准备目录并解压离线包](#2-准备目录并解压离线包) | 看到“解压完成” |
| T01 | [3. 核对 18 台主机](#3-核对-18-台主机) | 四项均为 `18/18`。有缺项时按第 3 步处理 |
| T01 | [4. 开始整柜检查](#4-开始整柜检查) | 记下测试编号，等屏幕列出总评和补测清单 |
| T01 | [5. 打包并回传](#5-打包并回传) | 看到“压缩包校验通过”，回传同一编号的两个文件 |

## 1. 提前下载和打包

**下载约 221 MB，建议预留 1 GB。** 用一台能上网的 Ubuntu 24.04 电脑，x86_64 或 ARM64 都可以。程序固定下载 **Ubuntu 24.04 ARM64** 软件。

在本页点 **Code → Download ZIP**。新建空文件夹，只放下载好的 ZIP，无需手动解压。在这个文件夹里右键选“在终端中打开”，复制下面整段命令，粘贴到终端后按回车。前两行安装下载工具，需要 `sudo`。

```bash
sudo apt-get update &&
sudo apt-get install -y ca-certificates curl python3 &&
test ! -e ~/gb300-check &&
python3 -m zipfile -e ./*.zip . &&
mv GB300-Check-main ~/gb300-check &&
cd ~/gb300-check &&
bash run_gb300.sh --prepare &&
bash run_gb300.sh --check-bundle ..
```

**看到“离线包校验通过”后**，到用户主目录找到下面两个文件，一起带到 T01。下载中断时，回到 `~/gb300-check/` 执行 `bash run_gb300.sh --prepare && bash run_gb300.sh --check-bundle ..`。[下载失败或中断](docs/测试详细手册.md#下载失败或中断)

- `~/gb300-check-offline.tar`
- `~/gb300-check-offline.tar.sha256`

**现场预装项不在离线包里。** 确认 18 台计算托盘均已安装 Ubuntu 24.04 ARM64（64 KiB 页）、Python、SSH、GPU 驱动及配套 IMEX、网卡驱动和配套固件。确认同一普通账号能从 T01 免密 SSH 登录全部 18 台（含 T01 本机），并已核对主机指纹。[预装清单和获取方式](docs/测试详细手册.md#现场预装清单)

**断网前记下 18 台计算托盘的 SSH 管理地址**，按 T01 到 T18 排好顺序。第 3 步只填这份地址表。型号、序列号、版本和网口信息由脚本自动读取。

<details>
<summary>下载核对表（64 个软件包，脚本自动下载并校验）</summary>

软件在 `~/gb300-check/offline_bundle/apt_arm64/`。56 个 ARM64 包，8 个通用包。整柜共用，按需补装。[逐项版本和下载入口](docs/测试详细手册.md#软件包里有什么) · [手动补包](docs/测试详细手册.md#手动下载与补包)

| 名称 | 用途 | 下载量 |
|---|---|---:|
| `libnccl2` 2.32.7-1+cuda13.5 | 每台托盘内四卡做一次求和 | 202.0 MB |
| `util-linux`、`pciutils`、`dmidecode`、`nvme-cli`、`ipmitool`、`iproute2`、`ethtool`、`iputils-ping` | CPU、板卡、盘、传感器和网络检查 | 5.4 MB |
| [55 个依赖包](configs/apt_arm64.json) | 上述工具使用的运行库和系统组件 | 13.5 MB |

</details>

## 2. 准备目录并解压离线包

**从这一步起，在 T01 用同一个普通账号操作。** 入口命令 `bash run_gb300.sh` 前不用加 `sudo`。

**① 创建两个目录。** 复制下面整段命令执行。只在新建目录时使用 `sudo`。已有目录保留原权限，程序目录必须为空。

```bash
(
  for dir in /srv/gb300-media /opt/gb300-check; do
    if [ ! -e "$dir" ] && [ ! -L "$dir" ]; then
      sudo install -d -m 700 -o "$(id -un)" -g "$(id -gn)" "$dir" || exit 1
    fi
    [ -d "$dir" ] && [ ! -L "$dir" ] && [ -r "$dir" ] && [ -w "$dir" ] && [ -x "$dir" ] || {
      echo "请检查目录路径和读写权限 $dir"
      exit 1
    }
  done
  files=$(ls -A /opt/gb300-check) || exit 1
  [ -z "$files" ] || { echo "/opt/gb300-check 不是空目录，请先备份原文件"; exit 1; }
  echo "目录已就绪"
)
```

**② 看到“目录已就绪”后，复制两个文件。** 把第 1 步生成的 `gb300-check-offline.tar` 和 `gb300-check-offline.tar.sha256` 原样复制到 T01 的 `/srv/gb300-media/`。保留 `/opt/gb300-check/` 为空目录，用来解压程序。

**③ 在 T01 校验并解压。** 用刚才的账号执行下面这段。

```bash
cd /srv/gb300-media &&
sha256sum -c gb300-check-offline.tar.sha256 &&
cd /opt/gb300-check &&
test -z "$(ls -A)" &&
umask 077 &&
tar -xkf /srv/gb300-media/gb300-check-offline.tar --strip-components=1 &&
test -f offline_bundle/SHA256SUMS &&
bash run_gb300.sh --check-local &&
echo "解压完成"
```

看到 **“本地 ARM64 软件包校验通过 64”** 和 **“解压完成”** 后进入第 3 步。未看到完成提示时，先[排查目录和解压问题](docs/测试详细手册.md#离线包解压问题)。只能从管理机登录时，见[通过跳板机操作](docs/测试详细手册.md#通过跳板机操作)。

## 3. 核对 18 台主机

**① 复制并打开地址文件。** 在 T01 执行下面这段。已有的 `hosts.txt` 会保留。若提示没有 `nano`，用其他文本编辑器打开 `/opt/gb300-check/configs/hosts.txt`。

```bash
cd /opt/gb300-check/configs &&
(test -e hosts.txt || cp -n hosts.txt.example hosts.txt) &&
nano /opt/gb300-check/configs/hosts.txt
```

**② 将 18 行示例全部换成实际管理地址。** 一行一个 IPv4 地址或主机名，按托盘顺序填写。只填 SSH 登录用的地址，不填 BMC 地址、账号、端口或托盘编号。

| 文件中的行 | 填什么 |
|---|---|
| 第 1 行 | T01 本机的管理地址 |
| 第 2 到 17 行 | 依次填 T02 到 T17 的管理地址 |
| 第 18 行 | T18 的管理地址 |

在 `nano` 中按 **Ctrl+O → 回车 → Ctrl+X** 保存并退出。[地址填写说明](docs/测试详细手册.md#填写托盘地址)

**③ 预检 18 台主机。** 在 T01 执行下面这段。此步检查环境和工具，不安装软件。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --deploy
```

- **四项都是 `18/18`**，直接到第 4 步。
- **提示缺软件**，看屏幕列出的托盘号和包名。离线包内的工具可[预演并补装](docs/测试详细手册.md#整柜离线补装)。其他缺项按[预装清单](docs/测试详细手册.md#现场预装清单)核对。
- **地址、连接或权限报错**，按[提示排查](docs/测试详细手册.md#部署失败或工具不全)。地址表填对后，即使缺个别工具也能继续，未测项目会列出原因。

**哪些操作需要 `sudo`。** 补装软件需要 `sudo -n`。读取序列号、主板和内存信息、BMC、NVMe SMART 和内核日志时，普通账号权限不足才会对该项尝试 `sudo -n`。[权限清单](docs/测试详细手册.md#账号和内网)

## 4. 开始整柜检查

**在 T01 执行一次下面这段。** 看到“本次测试编号”后记下编号，等到屏幕显示“整柜自动总评”和“补测清单”。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --start
```

程序先清点 18 台托盘的软硬件和互联状态，再逐台检查 CPU、内存、NVMe、网口、GPU 和通信。每张 GPU 只做一次 **64×64 矩阵乘法**，核对全部 4,096 个结果。每台托盘只做一次四卡 NCCL 求和。[各项检查内容](docs/测试详细手册.md#各模块测什么)

## 5. 打包并回传

1. **核对数量。** 看整柜是否识别出 18 台托盘、72 张 GPU 和 54 块 NVMe，再看矩阵校验通过多少张卡、四卡 NCCL 通过多少台。
2. **看补测清单。** 打开屏幕列出的 CSV，按托盘、部件查看“未执行”“证据不足”和“未通过”的原因。缺软件、权限不足或单项报错时，程序继续其他独立检查。[怎样补测](docs/测试详细手册.md#怎么安排补测)
3. **打包。** 在 T01 复制并执行屏幕最后一行带 `--finish` 和本次编号的命令。看到“压缩包校验通过”后，把同一编号的 `.tar.gz` 和 `.tar.gz.sha256` 一起回传。

**显示 `INCOMPLETE` 也能打包。** 计算托盘无法直接核实的交换机内部状态、整柜供电等会列为未测。`FAIL` 表示发现异常或配置不符，请保留原始记录。

[详细手册](docs/测试详细手册.md) · [自动识别网络](docs/测试详细手册.md#自动识别网络) · [找回测试编号](docs/测试详细手册.md#找回测试编号) · [看报告和日志](docs/测试详细手册.md#结果与交付) · [按现象排查](docs/测试详细手册.md#故障定位)
