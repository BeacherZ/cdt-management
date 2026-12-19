# CDT-Management

**Docker 搭建的网页管理面板：阿里云 CDT 实例的单机保活 + 多机联合换班 + 多机流量均衡 + DDNS + 通知。**

四个模块各管一段，互不干扰：

| 模块 | 作用 |
| --- | --- |
| **单机保活** | 一台实例单独托管，掉线就自动拉起，可自由限定运行窗口 |
| **联合换班** | 多台编成一组，按工时或天数轮流当班，同一时刻只留一台 |
| **流量均衡** | 多台共用一套服务，域名指向累计用量最少的那台，周期轮换 |
| **DNS** | 一条记录绑定实例、换班组或均衡组，IP 变化时自动同步 |

这几套流程之上还有一层优先级最高的**流量保护**：每台单独设阈值，超限就停。

**实例不限抢占式**：流量保护和流量均衡只看用量、不看计费方式，按量付费与包年包月同样适用。

[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![python](https://img.shields.io/badge/python-3.13-blue)
![docker](https://img.shields.io/badge/docker-amd64%20%7C%20arm64-2496ed)

## 🖥️界面

浅色 / 深色「绿色沉浸」，另有实验性「蓝色玻璃」主题，（设置 → 常规设置 → 外观，点击查看大图）

<p align="center">
  <a href="docs/screenshots/02-dashboard.png"><img src="docs/screenshots/02-dashboard.png" width="48.2%" alt="运行概览（浅色）"></a>
  <a href="docs/screenshots/03-dashboard-dark.png"><img src="docs/screenshots/03-dashboard-dark.png" width="48.2%" align="top" alt="运行概览（深色）"></a>
</p>

手机端（自适应布局，点击查看大图）

<p align="center">
  <a href="docs/screenshots/04-mobile-dashboard.png"><img src="docs/screenshots/04-mobile-dashboard.png" width="23.84%" align="top" alt="手机端运行概览（浅色）"></a>
  <a href="docs/screenshots/05-mobile-dashboard-dark.png"><img src="docs/screenshots/05-mobile-dashboard-dark.png" width="23.84%" align="top" alt="手机端运行概览（深色）"></a>
  <a href="docs/screenshots/06-mobile-instances.png"><img src="docs/screenshots/06-mobile-instances.png" width="23.84%" align="top" alt="手机端实例管理（浅色）"></a>
  <a href="docs/screenshots/07-mobile-instances-dark.png"><img src="docs/screenshots/07-mobile-instances-dark.png" width="23.84%" align="top" alt="手机端实例管理（深色）"></a>
</p>

## ✨主要功能

### 【流量保护】

**说明**：每台单独配阈值，超限自动停机；换班组和均衡组都先试故障转移。

<details>
<summary>详细说明</summary>

> 超限停机后不再拉起。
>
> 流量回落到阈值以下（月初流量包重置或调高阈值）会清掉标记，自动恢复开机。
>
> **故障转移**：换班组、均衡组通用 —— 当班流量到阈值，或当班连续 3 次拉不起来，就交给组内用量最低的成员顶上；接替的成员也拉不起来，继续换下一个；全都超限就全局熔断停机。
>
> **统计口径**：用量取 `cdt:ListCdtInternetTraffic` 池合计；装了 vnstat 的实例，判定值取接口值与探针值中较大者（见「流量探针」）。免费额度按账号分两个池（中国内地 / 非中国内地含中国香港），同池实例共用；实例配额默认取地域池额度，以阿里云控制台为准，可手动改。

</details>

**目的**：额度用穿后超出部分按量计费，超限就停，用量卡在免费额度以内。

### 【流量探针】（可选）

**说明**：在实例里装 vnstat 统计本机流量，每 60 秒上报一次；官方接口值还没刷新时由本机探针值顶上。

<details>
<summary>详细说明</summary>

> **怎么装**：实例管理 → 实例卡片右上角「编辑」按钮（铅笔图标）→ 拉到最底部的「高级选项 · 流量探针」，生成令牌后复制面板上的安装命令，到机器上执行。装完 vnstat 每 60 秒上报一次，它自己的数据保存间隔也会从 5 分钟调到 1 分钟。重装系统后复制同一条命令重跑。
>
> **流量修正**：vnstat 从安装那一刻才开始记账，之前用掉的它不知道。安装/重跑时按回车以接口读数校准，脚本会自己扣掉已记部分、只存差额。**回车默认输入的接口值大概率有延迟，建议实例静置几小时后再修正一次**。
>
> **判定规则**：接口值与探针值取大；探针 5 分钟没上报，退回按接口值判定。读数明显失真时直接忽略 —— 超过配额 1.5 倍，或接口值已过配额 20% 而探针是它的 3 倍。判定时仍用接口值，保护不会放松。
>
> **计费口径**：弹性公网 IP 只计出方向，共享带宽取出入较大者；没加共享带宽包就选弹性公网 IP，加了就选共享带宽。
>
> **月度重置**：两边都按北京时间自然月，月初不会带上个月的量；安装后打印的「出站 / 入站 / 合计」也是北京时间口径。
>
> **怎么卸**：复制面板上的卸载命令，到机器执行。会停定时任务、删掉本机的探针数据、清空面板上的探针记录，并卸载 vnstat（装探针之前本来就有的 vnstat 会保留）。
>
> **不装不影响现有功能**：超限、熔断、换班、均衡都照常用，只是没装探针时流量判定只能按官方 API 接口返回的值来。

</details>

**目的**：官方 API 流量刷新延迟几个小时，探针实时读数补上这段，超限停机更及时，提高流量保护的可靠性。

### 【单机保活】

**说明**：一台实例单独托管，掉线就拉起，不换班、不涉及其他实例。

<details>
<summary>详细说明</summary>

> 每轮巡检（默认 60 秒，间隔与起始秒可自定义）发现停机就下发开机，直到拉起；启动中不重复下发。
>
> **运行窗口（可选）**：只让实例在指定时段或日期在线，比如每天 08:00–20:00，或本月 1–16 号；两项都填按交集算。
>
> - 结束早于开始即跨午夜（如 `20:00–次日 06:00`）；全天填 `00:00–24:00`
> - 窗口外自动停机，窗口内自动保活，两端都**不推通知**

</details>

**目的**：掉线第一时间拉起，保住在线率；运行窗口让它只在用得上的时间在线，省费用。

### 【联合换班】

**说明**：多台实例编成一组，轮流当班，同一时刻只留一台在线。排班周期二选一：

<details>
<summary>详细说明</summary>

> **一天一轮**：排一张当天 0–24 点的时刻表，每台填起止时刻（工时由时刻算出来，结束可填 24:00），没排到的时段是空档、全组停机；当天最后一班可跨午夜（结束早于开始）。
>
> **一月一轮**：每台填起止日（如 1–8、15–24），段间空出的日子是空档、全组停机；当班日只在运行窗口内开机（全天 00:00–24:00，结束早于开始即跨午夜、月末溢出）。止日超当月天数自动截到月末。想铺满点「平摊天数」。
>
> **排班周期**：喜欢感受换班乐趣选择一天一轮，喜欢静默无感换班选择一月一轮，费用差别不大。
>
> **交接顺序**：上班准时——到点先把当班实例开机；下班不抢跑——等下一台确认运行中，上一台才停机。

</details>

**目的**：以降低成本为宗旨，节省停机只收极低的硬盘费，适合抢占式实例用户。

### 【流量均衡】

**说明**：组内几台实例跑同一套服务，域名同一时刻只指向其中一台。每到一个整点比对组内累计用量，当班比最少的那台多出差值阈值，就把域名切过去。

<details>
<summary>详细说明</summary>

> **成员前提**：每台都部署同一套服务、同一份配置，域名指过去就能直接接客，不用改客户端。
>
> **评估周期**：1 / 3 / 6 / 12 / 24 小时，只在整点评估（3 小时即 00/03/06…，24 小时是每天 0 点）。
>
> **差值阈值**：当班比最少的那台多出这么多 GB 才值得切；设太小，域名会每个周期抖一次。可选 1 / 5 / 10 / 30 / 50 GB（默认 10 GB）。
>
> **切换顺序**：先把接替的那台拉起并确认在运行 → 再改 DNS → 最后才处理其余成员。
>
> **其余成员只停不拉**：组员可能三台以上，一次切换只「拉」接替的那台，其余成员一律不下发开机；被换下来的当班和其他待机成员，设了「下班后停机」的按实例设置的停机模式停掉，设了保持运行的不去动它。
>
> **状态到位才出报告**：下发停/开机只是指令，事件会等每台真实到位（读到 Stopped / Running 与真实停机模式）才收尾并推送报告，最长等 10 分钟。
>
> **评估点只比差值**：每轮只读全组用量、比差值，期间不对任何成员做开关机纠正，开关机只发生在换人这一刻（见上两行）。待机成员流量到阈值照样会被停，这是流量保护。
>
> **与换班的区别**：换班看时钟、到点交接停机；均衡看累计流量、不排班，两者不能挂同一台机器。
>
> **统计延迟**：API 获取的流量使用有延迟；对实时性有要求的 CDT 深度用户，可在实例设置里启用 vnstat 探针（见「流量探针」）。

</details>

**目的**：以平摊流量包为宗旨，谁用得少域名就指向谁，适合包年包月用户/不在乎费用的抢占式实例用户。

### 【一键更换 IP】

**说明**：把实例的公网 IP 换成一个全新的弹性公网 IP，新 IP 按旧 IP 的模板申请，DDNS 自动跟过去。

<details>
<summary>详细说明</summary>

> **怎么换**：实例管理 → 实例卡片右上角「更换 IP」按钮（网络图标），然后依次完成弹窗中的四步：准备 → 核对配置 → 换完怎么处理 → 确认。如果在「换完怎么处理」这一步选择保留旧 IP，卡片上会出现「回退 / 释放」按钮；旧 IP 保留期间不能再次更换。
>
> **支持范围**：只支持绑定在 ECS 上的普通按量 IP；固定公网 IP、预付费或带宽计费的实例不支持。
>
> **新 IP 完全参照旧 IP**：线路、计费方式、资源组、是否加入共享带宽包，都跟旧 IP 一致，不做「顺便升级」。
>
> **带宽怎么来**：旧 IP 是独立 IP，就按它自己的带宽申请；旧 IP 在共享带宽包里，就按这条 IP 自身的带宽申请完，再加进同一个包——不新建包，也不改包带宽。
>
> **回退**：旧 IP 绑回来、新 IP 解绑释放，DDNS 改回旧 IP，报告按「回退 IP 成功」出。
>
> **权限**：`AliyunEIPFullAccess` 必给；旧 IP 在共享带宽包里时再加 `AliyunCommonBandwidthPackageFullAccess`。

</details>

**目的**：出口 IP 质量不佳或需要更换网段时，一条链路换成干净的新 IP。

### 【DNS】

**说明**：一条记录绑一台实例、一个换班组或一个均衡组；目标在运行且公网 IP 变了（开机换 IP、换弹性 IP），下一轮巡检自动指过去。

<details>
<summary>详细说明</summary>

> 巡检默认 60 秒一轮，只拿阿里云 API 返回的 IP 比对本地记录，不查 Cloudflare；停机或还没拿到公网 IP 的机器直接跳过，不会把域名指向空地址。
>
> 手动开机、保活拉起、换班结算这三个时点会强制查一次真实解析值；一致就不动记录，页面的「上次同步」也不跳。
>
> 只认 A 记录（IPv4），记录名要先在 Cloudflare 建好——程序只改内容，不会替你新建；TTL 和小云朵按设置一起写。

</details>

**目的**：换了弹性 IP 不用手改 DNS；换班组和均衡组绑定的域名始终指向当班那台，成员部署同样的服务即可无感切换。

### 【通知】

**说明**：支持 Telegram、邮件、Webhook、Bark 四类渠道，可同时开启。

<details>
<summary>通知示例（点击查看大图）</summary>

<p align="center">
  <a href="docs/screenshots/25-notify-overview.png"><img src="docs/screenshots/25-notify-overview.png" width="96.8%" alt="9 张通知示例：换班完成、故障转移、全局熔断、超限停机（单机保活 / 闲散）、均衡完成、抢占恢复、换班异常、每日报告"></a>
</p>

</details>

**目的**：换班、故障转移、熔断、超限停机、均衡切换、抢占恢复、异常与每日报告都会推送，不用盯面板。

## 🚀快速开始

三种装法任选。默认数据目录 `/opt/docker/cdt-management`，宿主机端口 `8282` 映射容器 `8080`。

装好后访问 `http://你的地址:8282`，首次会引导创建管理员。

### 方式一：一键脚本（最省事）

```bash
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | bash
```

内部走方式三的 `docker run`；没装 Docker 会自动装。换端口或目录加环境变量：

```bash
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | PORT=18282 DIR=/srv/cdt bash
```

**升级**：重跑同一条命令。已是最新就不动容器，有新版本才重建，数据不动。

### 方式二：docker compose

```yaml
services:
  cdt-management:
    image: ghcr.io/beacherz/cdt-management:latest
    container_name: cdt-management
    restart: unless-stopped
    init: true
    ports:
      - "8282:8080"
    environment:
      TZ: Asia/Shanghai
      CDT_DATA_DIR: /data
    volumes:
      - /opt/docker/cdt-management:/data
```

```bash
mkdir -p /opt/docker/cdt-management
docker compose up -d
docker compose logs -f cdt-management
```

**升级**（两行一起粘，任意目录可跑）：

```bash
D=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' cdt-management)
cd "$D" && docker compose pull && docker compose up -d
```

### 方式三：docker run

```bash
mkdir -p /opt/docker/cdt-management

docker run -d --name cdt-management --restart unless-stopped --init \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -v /opt/docker/cdt-management:/data \
  ghcr.io/beacherz/cdt-management:latest
```

**升级**：

```bash
docker pull ghcr.io/beacherz/cdt-management:latest
docker rm -f cdt-management

# 再把上面那条 docker run 原样粘一次，挂载目录不动，数据不会丢
```

Windows 挂载路径写成 `-v D:/docker/cdt-management:/data`。

### 卸载

```bash

# 只删本项目（容器、镜像和数据目录一起删）
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | UNINSTALL=1 bash

# 连 Docker 一起卸（本机所有容器和镜像都会没）
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | UNINSTALL=docker bash
```

两条都会再确认一次 `yes`。

## 🔑阿里云 RAM 权限

完整使用需给当前用户添加以下 RAM 权限（RAM 访问控制 → 身份管理 → 用户 → 权限管理）：

| RAM 权限 | 用在哪 |
| --- | --- |
| `AliyunECSFullAccess` | 查实例、开机、停机（含节省停机） |
| `AliyunCDTReadOnlyAccess` | 读当月 CDT 公网流量（缺了整轮对账失败，必须给） |
| `AliyunBSSReadOnlyAccess` | 账户余额、实例账单（缺了只是看不到费用，启停不受影响） |
| `AliyunEIPFullAccess` | **换 IP 必需**：查 IP、分配、绑定、解绑、释放 |
| `AliyunCommonBandwidthPackageFullAccess` | 旧 IP 在共享带宽包里才要：读包、加 IP、移 IP |

- 国内站和国际站的 AK 不通用，一台实例一套凭据
- RAM 控制台：[国内站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)

## 🧭配置流程

1. **实例管理** → 添加实例：填别名、Region、AccessKey ID/Secret、实例 ID、配额与超限阈值，按需选停机模式（默认节省停机）
2. 四选一（不同的机器可以各走各的，但**同一台只能进一种流程**）：
   - **单机保活** → 添加保活，勾上这台；要限定运行窗口/日期就在同一个设置页里填
   - **联合换班** → 新建换班组，选排班周期（一天一轮按当天时刻表，一月一轮按日期段），按顺序添加成员
   - **流量均衡** → 新建均衡组，选评估周期与差值阈值，按顺序加成员（每台的「下班后」动作单独设）
   - **闲散手动** → 什么都不加，留在实例列表里手动开关机；包年包月不进均衡组、抢占式只在测试时开机，都走这条
3. **设置 → DDNS**：填 Cloudflare Token（或 Global API Key）、TTL，开启
4. **DNS**：加域名记录，再把它绑到某台实例、某个换班组或某个均衡组（不绑就不会被同步）
5. **设置 → 通知**：填通知渠道（Telegram / 邮件 / Webhook / Bark），点「发送测试」确认能收到
6. 回「运行概览」点「立即同步」，看第一轮结果

## 💾数据与备份

**推荐：面板内一键加密备份 / 恢复（设置 → 备份）**

- **导出**：设置口令（至少 8 位）一键下载 `.cdtbackup.json`（AES-256-GCM + PBKDF2 加密），完整包含实例、AK/SK、保活、换班组、均衡组、DNS、通知配置与近 30 天流量采样；
- **迁移 / 恢复**：在新机器启动并初始化面板后，上传备份文件并输入口令校验预览即可在线覆盖恢复（自动用新机 `master.key` 重加密凭据，**不会覆盖新机管理员密码与 2FA**，无需重启容器）；
- **vnstat 探针提示**：若实例安装过探针，新宿主机保持相同的对外访问域名 / HTTPS 地址即可无缝继续上报（更换域名则在恢复后重新复制安装命令覆盖一次）。

**宿主机数据目录（也支持停容器后整目录冷备）**

| 路径 | 内容 |
| --- | --- |
| `cdt-management.db` | SQLite 主库：实例、保活、换班组、均衡组、换班进度、事件、流量采样 |
| `cdt-management.db-wal` / `-shm` | SQLite 运行期文件，随主库自动生成，停容器后自动合并回主库 |
| `master.key` | 加密主密钥，**目录冷备时必须与 db 一起备份**，丢了 AccessKey Secret 无法解密 |
| `logs/` | 运行日志，可不备份 |

## 🔒公网部署与安全

- 直接暴露到公网并不安全，**建议前面套一层 HTTPS 反向代理**，只对外开放 443；
- 建议在 **设置 → 安全** 开启 **TOTP 二步验证（2FA）**。

## ❓常见问题

**流量保护**

超限停机后怎么恢复？流量回落到阈值以下（月初重置或调高阈值）会清掉标记，自动恢复开机。

**流量探针**

探针读数和接口值不一致听谁的？判定取两者较大的那个；探针 5 分钟没上报就退回按接口值判定。

**单机保活**

手动关了又被拉起？保活就是「停了就拉」，不想被拉就加运行窗口或移出保活。

**联合换班**

到点了没换？要等下一台确认 Running 才停上一台，慢一两分钟正常。

**流量均衡**

切换后待机没被拉起？只拉接替的那台，其余只停不拉。

**一键更换 IP**

哪些实例能换？只支持绑定在 ECS 上的普通按量 IP；固定公网 IP、预付费或带宽计费的实例不支持。

**DNS**

「IP 无效跳过」？实例还没拿到公网 IPv4。

**通知**

Bot Token 填了没反应？整串原样粘贴（如 `123456789:AAH…`），冒号前那串数字不能少、前后不要有空格。

## 🛠️ 开源与许可

单机保活、联合换班、流量均衡、DDNS、流量探针等功能为本项目自主研发，引用代码请保留版权与许可（MIT）。

## ⭐ Show your support

如果这个项目对你有帮助，请给它一个 ⭐️！
