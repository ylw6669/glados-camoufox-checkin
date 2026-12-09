# GLaDOS 自动签到（青龙 · Camoufox 通道）

在青龙面板里 **全自动** 完成 GLaDOS 签到，**无需人工、无需打码平台**，能通过 GLaDOS 签到接口新增的 Cloudflare Turnstile 人机验证。

保留企业微信推送、积分自动兑换、多账号支持。

---

## 这个项目解决什么问题

2026 年 11 月起，GLaDOS 在签到接口前加了 Cloudflare Turnstile。签到请求会返回：

```json
{
  "code": 5,
  "reason": "turnstile",
  "message": "Cloudflare verification failed. Nothing was recorded — please retry."
}
```

`reason: "turnstile"` 是关键：这不是 Cookie 失效、不是网络问题、也不是脚本写错了。

我实测过下面这些做法，**全部无效**：

| 做法 | 结果 |
| --- | --- |
| 换新的 Cookie | `code:5`，同一错误 |
| 换 UA / 加 Referer | `code:5` |
| 提交 `tsState: "off"` | `code:5` |
| 回退旧协议（只提交 `{"token": domain}`） | `code:5` |
| 直接带空的 `cf-turnstile-response` | `code:5` |

原因很直接：服务端在校验**浏览器 JS 生成的 Turnstile 令牌**，纯 HTTP 客户端没有能力产出它。

### 为什么不用 Playwright / Selenium

因为青龙容器通常**没有 GPU**。在这种情况下 Chromium 的 WebGL 会退化成软件渲染：

```
renderer: ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)), SwiftShader driver)
```

`SwiftShader` 这个名字本身就是「这是个虚拟环境」的自白。Cloudflare 看到它，验证框点下去立刻变成 `Retry` 或 `Human verification failed to load`。

实测在青龙容器里：

- Playwright + Chromium（headless）：验证框加载失败
- Xvfb 有头模式：同上
- patchright（反 CDP 检测分支）：点击后立即 `Retry`
- 伪装 `navigator.platform` / WebGL 字符串：仍然失败（CF 会交叉比对，不只信一个字段）
- 把 WebGL 修好（SwiftShader 可用）：能加载，但一点就失败

### 为什么 Camoufox 可以

[Camoufox](https://github.com/daijro/camoufox) 是定制版 Firefox，指纹伪装做在 **C++ 内核层**，不是 JS 注入。它能做到：

- `navigator.platform` → `Win32`
- UA → Windows Firefox
- WebGL renderer → 会被伪装成 **真实显卡**（如 `ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 ...)`），每次启动随机
- Canvas / AudioContext / 时序 一并处理

在本项目实测中，Turnstile **不需要点击任何复选框，页面加载后自动出令牌（约 688 字符）**，签到按钮直接从 `Verification required` 变成可点的 `Checkin`。

---

## 工作流程

```
启动 Camoufox（headless=virtual，内部用 Xvfb）
    ↓
新建浏览器上下文，注入账号 Cookie
    ↓
打开 https://<域名>/console/checkin
    ↓
等待 Turnstile 自动签发令牌（最多 2 轮 × 60 秒，超时自动重载）
    ↓
点击签到按钮（自动识别 Checkin / Check in / Punch）
    ↓
捕获 /api/user/checkin 的 JSON 响应，判定 成功 / 重复 / 失败
    ↓
积分达到门槛时执行兑换（plan100 / plan200 / plan500）
    ↓
企业微信群机器人推送（纯文本，手机可直接查看）
```

---

## 环境要求

- 青龙面板 2.x（Docker 部署），容器以 `root` 运行
- 容器能访问你的 GLaDOS 域名（默认 `glados.cloud`）
- 磁盘：脚本约 30KB + Camoufox 浏览器约 **2.4GB**
- **不需要 GPU**

---

## 安装步骤

以下命令都在**青龙容器终端**里执行（青龙面板 → 左侧「终端」，或用 `docker exec -it <容器名> bash`）。

### 1. 安装系统依赖

Camoufox 是 Firefox 内核，需要 GTK 等运行库；`headless=virtual` 还需要 Xvfb。

```bash
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  libgtk-3-0 libdbus-glib-1-2 libxt6 libx11-xcb1 \
  libglib2.0-0 libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
  libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
  libpango-1.0-0 libcairo2 libasound2 libatspi2.0-0 libx11-6 libxcb1 libxext6 \
  fonts-liberation xvfb xauth
```

### 2. 安装 Python 依赖

```bash
python3 -m pip install "camoufox[geoip]" \
  -i https://pypi.tuna.tsinghua.edu.cn/simple --no-cache-dir
```

> `playwright` 是 Camoufox 的依赖，会被自动装上，**不需要**再 `playwright install chromium`。

### 3. 下载 Camoufox 浏览器（约 1.2GB 压缩包）

浏览器本体**不需要**放在容器可写层，建议放在持久目录 `/ql/data/camoufox`（容器重建也不会丢）。

**方式 A：容器里直接下载**

```bash
# 先看最新版本号
curl -s https://api.github.com/repos/daijro/camoufox/releases/latest | grep tag_name

# 以 v159.0-beta.43 为例，替换成上面的实际版本
cd /ql/data
curl -L -o camoufox.zip \
  https://github.com/daijro/camoufox/releases/download/v159.0-beta.43/camoufox-159.0-beta.43-lin.x86_64.zip
mkdir -p camoufox && python3 -m zipfile -e camoufox.zip camoufox
chmod +x camoufox/camoufox camoufox/camoufox-bin
rm -f camoufox.zip
```

> 如果容器访问 GitHub 超时，可以在宿主机（能科学上网的机器）下载同一个 zip，再用
> `docker cp camoufox.zip <容器名>:/ql/data/` 拷进来，然后解压。

**方式 B：用 `camoufox fetch`**

```bash
python3 -m camoufox fetch
```

> 注意：`fetch` 会把浏览器放到 `~/.cache/camoufox`，**位于容器可写层**，容器重建会丢。
> 本项目脚本用 `executable_path` 直接指向 `/ql/data/camoufox/camoufox-bin`，建议用方式 A。

### 4. 部署脚本

把本仓库的 `glados_browser.py` 和 `ql_restore_camoufox.sh` 放到 `/ql/data/scripts/`：

```bash
chmod +x /ql/data/scripts/ql_restore_camoufox.sh
```

### 5. 配置青龙环境变量

青龙面板 →「环境变量」→ 新增：

| 变量名 | 必填 | 说明 |
| --- | --- | --- |
| `GLADOS_COOKIE` | ✅ | 账号 Cookie。多账号用 `&` 分隔，每段包含 `gld:sess` + `gld:sess.sig` 等 4 个字段 |
| `QYWX_KEY` | 可选 | 企业微信群机器人 key，填了才推送 |
| `GLADOS_EXCHANGE_PLAN` | 可选 | `plan100` / `plan200` / `plan500`，留空则不兑换 |
| `GLADOS_DOMAIN` | 可选 | 默认 `glados.cloud`，也可填 `glados.rocks` / `glados.one` 等 |
| `GLADOS_HEADLESS` | 可选 | 默认 `virtual`（虚拟显示）；填 `false` 走有头模式（容器内一般不需要） |
| `CAMOUFOX_BIN` | 可选 | 默认 `/ql/data/camoufox/camoufox-bin`，换过路径才需要改 |

Cookie 获取方式：浏览器登录 GLaDOS → 开发者工具 → Application → Cookies → 复制 `gld:accts`、`gld:accts.sig`、`gld:sess`、`gld:sess.sig`，拼成一行：

```
gld:accts=...; gld:accts.sig=...; gld:sess=...; gld:sess.sig=...
```

多账号再追加一段，用 `&` 连接。

### 6. 创建定时任务

青龙面板 →「定时任务」→ 新建：

| 字段 | 值 |
| --- | --- |
| 名称 | `glados_browser` |
| 命令 | `task glados_browser.py` |
| 定时规则 | `0 2 * * *`（每天 02:00，按需调整） |

如果之前有基于纯 HTTP 的旧签到任务，**请禁用它**。它每天必然失败（`code:5`），只会多发一条失败推送，还会让同一 IP 多打一轮请求。

---

## 验证

在青龙终端手动跑一次：

```bash
task glados_browser.py
```

正常输出：

```
Camoufox 已启动
[账号1] Turnstile 已通过（令牌 688 字符）
[账号1] 已点击签到按钮: Checkin
[账号1] 签到成功: Checkin! Got N points
[账号1] 积分 346 < 500，跳过兑换
✅成功 1  🔁已签 0  ❌失败 0
企业微信推送: 成功
```

耗时约 **40–90 秒**（含浏览器冷启动）。

---

## 常见问题

### 报错 `Firefox is unable to launch if the $HOME folder isn't owned by the current user`

脚本已处理：启动前强制 `HOME=/root`。如果你改过脚本，注意**必须直接赋值**而不是 `setdefault`，因为青龙预设了 `HOME=/home/qinglong`，`setdefault` 不会覆盖。

### 报错 `Camoufox 依赖缺失`

容器被重建过（升级镜像、`docker compose down` 等），pip 包和系统库丢了。浏览器本体在 `/ql/data/camoufox` 还在，不需要重新下载 1.2GB：

```bash
bash /ql/data/scripts/ql_restore_camoufox.sh
```

### 日志提示 `未取得 Turnstile 令牌`

- 脚本会自动重载页面重试一次（共 2 轮 × 60 秒）
- 连续失败通常是 IP 或网络问题，可以换 `GLADOS_DOMAIN`（如 `glados.rocks`，实测响应更快）再试
- 不要给容器挂**机房 IP 的代理**，数据中心出口会让 Turnstile 更难通过；家宽直连反而更容易

### Turnstile 的 WebGL 每次不一样

正常。Camoufox 每次启动会随机挑选一个真实显卡型号作为指纹，这是它的设计。

### 能不能不要企业微信推送

把 `QYWX_KEY` 留空即可，脚本会跳过推送，只写日志。

---

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `glados_browser.py` | 主脚本：Camoufox 通道签到 + 兑换 + 推送 |
| `ql_restore_camoufox.sh` | 容器重建后的一键恢复脚本 |

---

## 免责声明

- 本项目只调用 GLaDOS 网页端自身使用的接口，**不破解、不伪造 Turnstile**：人机验证由 Cloudflare 官方组件在真实浏览器内核中完成并放行。
- Camoufox 的指纹伪装是通用反检测能力，本项目仅用于自己账号的自动签到。
- 服务端风控策略可能随时调整，本项目不保证长期有效。
- 使用风险自负，请遵守 GLaDOS 的服务条款。

---

## 参考

- [Camoufox](https://github.com/daijro/camoufox) — 定制 Firefox，指纹伪装在内核层
- [Devilstore/Glados-Railgun-checkin](https://github.com/Devilstore/Glados-Railgun-checkin) — 纯 HTTP 实现（Turnstile 前可用）
