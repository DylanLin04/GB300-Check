# gb300-check · GB300 NVL72 整柜检查

**现场只登录第一台计算托盘（T01）。** T01 统一检查 18 台计算托盘、72 张 GPU，汇总交换托盘、供电和管理设备的记录。整柜只需一份离线包。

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

**现场预装项不在离线包里。** 确认 18 台计算托盘均已安装 Ubuntu 24.04 ARM64（64 KiB 页）、Python、SSH、GPU 驱动及配套 IMEX、网卡驱动和批准的固件。确认同一普通账号能从 T01 免密 SSH 登录全部 18 台（含 T01 本机），并已核对主机指纹。[预装清单和获取方式](docs/测试详细手册.md#现场预装清单)

**断网前准备本柜资料。** 备齐 18 台计算托盘的管理地址、软硬件交付清单、接线表和已有的凭证编号。确认管理系统能在检查时提供最新记录。[资料清单和填写位置](docs/测试详细手册.md#断网前要备好的资料)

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

**① 在 T01 复制两份模板。** 解压后执行下面这段，生成 `hosts.txt` 和 `site.json`。已有同名文件会保留。`rack_devices.json` 等第 4 步再准备。

```bash
cd /opt/gb300-check/configs &&
umask 077 &&
(test -e hosts.txt || cp -n hosts.txt.example hosts.txt) &&
(test -e site.json || cp -n site.example.json site.json)
```

**② 填写 18 台计算托盘的管理 IP。** 打开 `/opt/gb300-check/configs/hosts.txt`，把 `192.0.2.1` 到 `192.0.2.18` 全部换成实际用于 SSH 登录的管理 IPv4 地址或主机名。**按 T01 到 T18 的顺序，一行一个，第一行是 T01 本机。** 不填 BMC 地址、托盘编号、账号或端口。

如果用 `nano`，执行 `nano /opt/gb300-check/configs/hosts.txt` 打开文件。改好后按 **Ctrl+O → 回车 → Ctrl+X** 保存并退出。也可用其他文本编辑器。

**③ 填好本柜配置。** 在 T01 执行 `nano /opt/gb300-check/configs/site.json`。对照设备清单和接线表填写，保留字段名，只改右边的值。缺少资料的项先留空，可先做只读清点。无法确认设备身份或安全状态时，程序会跳过相关功能验证。

| 要填哪项 | 填什么 |
|---|---|
| [机柜和电源](docs/测试详细手册.md#设备固件与人工凭证) | `rack_id` 填机柜编号，`power_modules` 填本柜全部整流模块的序列号 |
| [版本与凭证](docs/测试详细手册.md#设备固件与人工凭证) | `firmware` 填驱动和固件版本，每种 NVMe 型号补一项对应的固件版本。`manual_evidence` 按已有记录填 6 项凭证编号 |
| [型号和序列号](docs/测试详细手册.md#设备固件与人工凭证) | 只采集实测信息时，`expected` 留 `[]`。需要逐台比对时，填托盘号、部件、要核对的字段和预期值 |
| [IMEX 专网](docs/测试详细手册.md#托盘清单与运行路径) | 与 `hosts.txt` 地址相同时，`imex_hosts` 留 `[]`。使用专网时，按 T01 到 T18 的顺序填 18 个节点地址 |
| [网口接线](docs/测试详细手册.md#外部网络) | 默认接线时，`port_rules` 留 `[]`。有分支线或备用口时，填对应速率或标明备用口 |
| [IP 通断](docs/测试详细手册.md#外部网络) | 只看链路状态时，`network` 留 `[]`。要测通断时，每条链路填 `kind`（CX-8 填 `"rdma"`，BF3 填 `"tcp"`）、接口名 `interface` 和按 T01 到 T18 排列的 18 个 IP 地址 `addresses` |

**④ 保存并核对文件。** 按 **Ctrl+O → 回车 → Ctrl+X** 保存并退出，然后执行下面这段。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --deploy
```

第一次执行时，看到 `托盘清单 18 站点配置 已读取 管理快照 未提供` 就可以继续。此时只核对本地文件，尚未连接主机。若提示地址重复或格式错误，改好后再执行上面的命令。

**⑤ 预检 18 台主机。** 先确认整柜已开机、空闲且可安全操作，并已取得运行许可。**不要为运行脚本自行开机。**

在 T01 直接执行下面这段。预检只查 18 台主机的环境，不安装软件，也不需要 `sudo`。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --deploy --powered-safe
```

- **四项都是 `18/18`**，直接到第 4 步。
- **提示缺软件**，看屏幕列出的托盘号和包名。离线包内的工具获准后可[先预演再补装](docs/测试详细手册.md#整柜离线补装)。其他缺项按[预装清单](docs/测试详细手册.md#现场预装清单)核对。
- **连接失败或权限不足**，先[核对地址和账号](docs/测试详细手册.md#部署失败或工具不全)。暂时补不齐时，获准后仍可只读清点可访问的托盘。

**哪些操作需要 `sudo`。** 离线补装软件需要 `sudo -n`。读取序列号、主板和内存信息、BMC、NVMe SMART 和内核日志时，普通账号权限不足才会对该项尝试 `sudo -n`。未获授权的项目会记录原因，其他独立检查继续。[权限清单](docs/测试详细手册.md#账号和内网)

## 4. 开始整柜检查

**先导出本柜最新的管理快照。** 将供电、联锁、运行许可和各设备状态按[机柜管理接口](docs/测试详细手册.md#机柜管理接口)整理，保存到 T01 的 `/opt/gb300-check/configs/rack_devices.json`。核对机柜编号和实际采集时间。分开导出的记录按[合并管理快照](docs/测试详细手册.md#合并管理快照)操作。

**以下两种方式只选一种。** 看到“本次测试编号”就记下来，等到屏幕显示整柜自动总评。

**只查配置和互联状态**，执行这一条。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --start --powered-safe
```

**还要做单次功能验证**，先确认[所有运行条件](docs/测试详细手册.md#单次功能验证)，确保管理系统能[持续更新快照](docs/测试详细手册.md#合并管理快照)，并落实全程人工监护后再执行。已包含上面的清点。每卡只算一次小矩阵，每台托盘内四卡只做一次 NCCL 求和。

```bash
cd /opt/gb300-check &&
bash run_gb300.sh --start --powered-safe --functional --attended
```

## 5. 打包并回传

1. **核对数量。** 整柜目标为 18 台、72 张 GPU、54 块 NVMe。缺软件、不支持、权限不足或单项报错时，程序记录原因，继续独立项目。安全条件无法确认时停止主动操作。
2. **看补测清单。** 打开屏幕列出的 `补测清单` CSV，先筛选“未执行”和“证据不足”，按托盘、部件和原因登记。实测失败另列“未通过”。[按托盘和模块补测](docs/测试详细手册.md#怎么安排补测)
3. **打包。** 在 T01 复制并执行屏幕最后一行带 `--finish` 和本次编号的命令。看到“压缩包校验通过”后，把同一编号的 `.tar.gz` 和 `.tar.gz.sha256` 一起回传。

只做清点时，显示 `INCOMPLETE` 属于预期情况。有 `FAIL` 时请保留异常记录。两种情况都能打包，都不能认定整柜通过。

[详细手册](docs/测试详细手册.md) · [只允许查看管理记录](docs/测试详细手册.md#默认检查) · [找回测试编号](docs/测试详细手册.md#找回测试编号) · [看报告和日志](docs/测试详细手册.md#结果与交付) · [按现象排查](docs/测试详细手册.md#故障定位)
