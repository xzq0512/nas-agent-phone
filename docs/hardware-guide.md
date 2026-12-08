# 硬件设备选型、驱动配置与供电排障手册

本文档总结了本项目从早期 **SIMCom A7670G** 原型演进至当前 **Quectel EC20-CE-HDLG** 生产硬件的完整选型对比、Linux/Docker 驱动要点以及真实踩坑排障方法。

---

## 一、当前生产硬件清单（Quectel EC20 · 型号 `EC20CEHDLG`）

本项目生产环境使用的硬件设备为 **移远 Quectel EC20**，**具体型号为 `EC20CEHDLG`**（模组本体丝印 `EC20CEHDLG-128-SNNS`，安装在 `MiniPCIe TO USB` 转接板上，外带保护壳）。使用时**直接插到电脑或 NAS 的 USB 接口上面**即可被 Linux 识别为串口 + 免驱 USB 声卡。

| 成品 USB 棒外观（插在电脑 / NAS USB 接口上） | 拆壳实物（`QUECTEL EC20 CE HDLG`） |
| :---: | :---: |
| ![Quectel EC20CEHDLG USB 棒外观](images/quectel-ec20cehdlg-usb-dongle.jpg) | ![Quectel EC20CEHDLG 内部主板](images/quectel-ec20cehdlg-board.jpg) |

| 组件 | 型号 / 规格 | 宿主机识别标识 | 用途 |
|---|---|---|---|
| **宿主机** | 极空间 ZSpace NAS 或 Linux 电脑（x86_64） | 内网 `<NAS_LAN_IP>` | 宿主环境，提供 USB 接口并运行 Docker 栈与语音服务 |
| **4G 语音模组** | **移远 Quectel EC20（具体型号：`EC20CEHDLG`）**（USB 直插形态，全功能语音 + UAC 声卡固件） | `lsusb`: `2c7c:0125`<br/>声卡: `EC20CEHDLG` | VoLTE 语音通话、PDU 短信、DTMF 硬件检测、UAC 全双工实时音频 |
| **SIM 卡** | 中国电信 4G 卡（`190****7546`） | `+COPS: 0,0,"CHN-CT",7`<br/>`+QCFG: "ims",0,1` | 实体手机号与电信 VoLTE 通话承载 |
| **独立供电（必需）** | 带外接电源适配器的有源 USB Hub（**5V / 2A 以上**）或粗短双头 Y 型供电线 | — | 解决射频发射瞬间峰值电流（~2A）导致的 USB 掉线重启 |

### 宿主机设备节点映射

EC20 在 Linux 下会枚举出 4 个串口（`ttyUSB0`–`ttyUSB3`）与 1 个 USB 声卡（ALSA UAC）：

- **AT 控制口（必须使用 `by-id` 固定路径）**：
  `/dev/serial/by-id/usb-Quectel_EC20-CE-HDLG_0123456789ABCDEF-if02-port0`（通常链接至 `../../ttyUSB2`）→ 容器内挂载为 `/dev/modem`
- **USB 声卡（UAC 全双工）**：
  `/dev/snd` → 容器内挂载为 `/dev/snd`，ALSA 识别为 `card N: EC20CEHDLG [EC20-CE-HDLG], device 0`（`8000 Hz, 16-bit Signed LE, Mono`）。

> **重要提示**：严禁使用 `/dev/ttyUSB2` 直接写死在正式配置中——USB 闪断重枚举后设备编号会飘移为 `ttyUSB4` 等导致容器失联，务必使用 `/dev/serial/by-id/...-if02-port0`。

---

## 二、4G 语音模组选型对比

项目早期曾基于 **SIMCom A7670G-LLSE** 跑通了软件链路，但受限于硬件无实时音频通路与供电敏感问题，最终迁移至 **Quectel EC20** 系列。各型号实测与调研对比如下：

| 模组型号 | 电信 VoLTE | 实时音频通道 | 音频格式 | 对话体验 | 选型结论 |
|---|---|---|---|---|---|
| **Quectel EC20（具体型号：`EC20CEHDLG`） / EC20CEFAG（R08 固件）** | **支持**（`+QCFG: "ims",0,1`） | **USB 声卡（UAC）**，免驱 ALSA `EC20CEHDLG` | `8 kHz / 16-bit / Mono` 全双工 | **真正实时流式对话，支持随时插话打断** | **当前生产首选** |
| **SIMCom SIM7600CE** | 官方支持（买前需与卖家确认电信 VoLTE） | USB 串口 PCM（`Audio` 口，`AT+CPCMREG=1`） | `8 kHz` / `AT+CPCMFRM=1` 可切 `16 kHz` | 支持流式音频，但需通过串口收发 PCM | **备选** |
| **SIMCom A7670G-LLSE**（`1e0e:9011`） | 支持（`AT*IMSRCFG="switch"`） | **无 UAC / 无 PCM 流**（仅支持 `AT+CCMXPLAY` / `AT+CREC` 文件级放音录音） | `8 kHz / 16-bit WAV` | **仅限回合制对话（无法插话，延迟约 2–17 秒）** | **早期原型，已退役** |
| **Quectel EC20CEHCLG** 等变体 | 移远官方答复电信卡暂不支持 VoLTE | UAC | — | 电信卡无法通话 | **避免购买** |
| **Quectel EC25 系列** | 海外频段（EC25-E / EC25-AU） | UAC | — | 不适配国内电信频段 | **不适合国内** |

### 下单采购确认清单

购买模组/开发板时务必向卖家核实以下 4 项：
1. 提供 `ATI` 命令回显，确认固件 Revision 符合要求（如支持电信 VoLTE 的全功能语音版）；
2. 明确支持**中国电信 VoLTE 语音**（非仅 4G 上网数据版）；
3. 固件开放 **UAC（USB Audio Class）** 或 **USB PCM**；
4. 具备独立 DC 供电口或配合有源 USB Hub 供电（5V/2A+）。

---

## 三、EC20 关键 AT 指令初始化流程

以下初始化序列均已由 `modem-daemon/app/modem.py` 与 `phone.py` 自动接管（**服务运行时切勿手动打开 `/dev/modem` 抢占串口**）：

1. **开启电信 VoLTE（IMS）**：
   ```at
   AT+QCFG="ims",1          # 启用 VoLTE
   AT+QCFG="ims"            # 返回 +QCFG: "ims",0,1 或 1,1 表示 IMS 已注册成功
   ```
2. **开启 USB UAC 声卡模式（持久化一次配置）**：
   ```at
   AT+QCFG="USBCFG"         # 先读取当前 USB 组合掩码
   AT+QCFG="USBCFG",0x2C7C,0x0125,1,1,1,1,1,0,1   # 将最后一位设为 1 开启 UAC，AT+CFUN=1,1 重启生效
   ```
3. **每次通话开启硬件语音路由（极易踩坑！）**：
   - EC20 接通电话后，基带与 UAC 声卡默认是**断开**的！若只启动 `arecord`，录到的全是振幅为 `0` 的静音帧，AI 会完全收不到对方声音。
   - 必须在接听/拨通后发送 **`AT+QPCMV=1,2`**（`phone._audio_on()`）将语音路由至 UAC；挂断后必须发送 **`AT+QPCMV=0`**（`phone._audio_off()`），否则下一通通话无声。
4. **短信与 DTMF 配置**：
   - `AT+CMGF=0`：启用 PDU 模式收发中文与长短信；国内 11 位号码自动补齐 `+86`。
   - `AT+QTONEDET=1` / `0`：仅在 IVR 欢迎菜单窗口开启硬件 DTMF 识别，选路后立即关闭，避免人声误触发。

---

## 四、常见硬件故障排查（供电、掉线与声卡占用）

### 1. 模组反复掉线重启（Boot-loop / `serial port lost` / `Errno 6`）

- **典型现象**：拨号响铃或射频起流瞬间，日志出现 `ATD...: ERROR serial port lost` 或 `cannot open /dev/modem: [Errno 6]`，宿主机 `dmesg` 出现密集 `USB disconnect` 与重新枚举，甚至 `/dev/ttyUSB*` 序号涨到 100 以上。
- **根本原因**：4G 模组在射频发射瞬间峰值电流可达 **2A**，而普通主机 USB 2.0 端口供电上限仅 0.5A，导致电压跌落（Brownout）触发模组复位。
- **决定性隔离实验（判断是不是软件问题）**：
  ```bash
  docker stop -t 2 modem-daemon
  sleep 45
  # 使用带 SYSLOG 权限的临时容器查看宿主机内核日志（无需宿主机 root）
  docker run --rm --cap-add SYSLOG --entrypoint dmesg modem-daemon:local --ctime | tail -n 50
  ```
  如果停掉 `modem-daemon` 后 45 秒内依然出现周期性 `USB disconnect`，即可 100% 确认是**供电/线材/硬件问题**，继续调软件或反复重拨毫无意义（甚至会骚扰被叫）。
- **解决方案**：
  1. 更换带外接电源的 **5V/2A+ 有源 USB Hub**，或使用短粗高规格 USB 数据线；
  2. 部署 `services/modem-daemon/watchdog.sh` 至宿主机 `crontab`（每 5 分钟巡检，出现僵死节点自动重启容器，30 分钟冷却防雪崩）。

### 2. 通话无声或 `audio open error: Device or resource busy`

- **误区澄清**：实测证实 `EC20CEHDLG` **原生支持全双工**（`aplay` 与 `arecord` 可同时运行），切勿去修改 `/etc/asound.conf` 做 `dsnoop`/`asym` 拆分。
- **真实原因**：几乎都是上一次异常中断残留的 `aplay`/`arecord` 进程仍占着 ALSA 设备。
- **排查与清理**：
  ```bash
  # 在宿主机查看声卡占有状态（注意：容器内无 /proc/asound）
  cat /proc/asound/card1/pcm0p/sub0/status
  cat /proc/asound/card1/pcm0c/sub0/status

  # 若容器内残留进程，用 -u 0 扫描 /proc 并清理（镜像内精简无 ps/fuser）
  docker exec -u 0 modem-daemon sh -c 'ls /proc | grep -E "^[0-9]+$" | while read p; do \
    c=$(tr "\0" " " </proc/$p/cmdline 2>/dev/null); \
    case "$c" in *aplay*|*arecord*) echo "$p $c";; esac; done'
  ```
  若宿主机显示 `state: RUNNING` 但对应进程已不存在（驱动态残留），执行一次 `docker compose up -d --force-recreate modem-daemon` 即可恢复。
