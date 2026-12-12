#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLaDOS 签到 —— Camoufox 浏览器通道（青龙版）

为什么需要这个脚本：
  GLaDOS 在签到接口前挂了 Cloudflare Turnstile，纯 HTTP 拿不到令牌。
  容器内 Playwright/Chromium 因为无 GPU（WebGL 落到 SwiftShader）会被直接判定为虚拟环境。
  Camoufox 是定制 Firefox，在 C++ 层伪装 WebGL/Canvas/Audio 指纹，可在无 GPU 容器里通过验证。

保留的能力：企业微信推送（QYWX_KEY）、plan500 兑换、青龙环境变量、退出码语义。
不依赖外部打码服务，不需要人工介入。

环境变量：
  GLADOS_COOKIE          多账号用 & 分隔（与旧脚本一致）
  QYWX_KEY               企业微信群机器人 key
  GLADOS_EXCHANGE_PLAN   plan100 / plan200 / plan500，留空则不兑换
  GLADOS_DOMAIN          默认 glados.cloud
  GLADOS_HEADLESS        virtual(默认) / false
"""

import os
import sys
import json
import re
import time
import datetime

# Camoufox 用 root 运行需要 HOME 指向 root，且禁用内容沙箱（容器内无命名空间权限）
# 注意：青龙预设 HOME=/home/qinglong，setdefault 不会覆盖，必须强制赋值，
# 否则 Firefox 会因「HOME 不属于当前用户」拒绝启动。
os.environ["HOME"] = "/root"
os.environ.setdefault("MOZ_DISABLE_CONTENT_SANDBOX", "1")

import requests

BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))

DOMAIN = os.environ.get("GLADOS_DOMAIN", "glados.cloud").strip() or "glados.cloud"
HEADLESS = os.environ.get("GLADOS_HEADLESS", "virtual").strip().lower()
EXCHANGE_PLAN = os.environ.get("GLADOS_EXCHANGE_PLAN", "").strip()
QYWX_KEY = os.environ.get("QYWX_KEY", "").strip()
COOKIE_RAW = os.environ.get("GLADOS_COOKIE", "").strip()

PLAN_POINTS = {"plan100": 100, "plan200": 200, "plan500": 500}

CAMOUFOX_BIN = os.environ.get("CAMOUFOX_BIN", "/ql/data/camoufox/camoufox-bin")


def log(msg):
    now = datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{now} - [I] - {msg}", flush=True)


def warn(msg):
    now = datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{now} - [W] - {msg}", flush=True)


def err(msg):
    now = datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{now} - [E] - {msg}", flush=True)


def parse_accounts(raw):
    """把 GLADOS_COOKIE 拆成若干账号的 cookie 列表（& 分隔，与旧脚本一致）"""
    accounts = []
    for seg in [p.strip() for p in raw.replace("\r", "").split("&") if p.strip()]:
        cookies = []
        for part in seg.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip():
                cookies.append({
                    "name": k.strip(), "value": v.strip(),
                    "domain": f".{DOMAIN}", "path": "/",
                })
        if cookies:
            accounts.append(cookies)
    return accounts


def read_page_metrics(page):
    """在页面内取积分与剩余天数（复用登录态，不额外暴露 cookie）"""
    try:
        return page.evaluate(f"""async () => {{
            const out = {{}};
            try {{
                const r = await fetch('https://{DOMAIN}/api/user/status', {{credentials:'include'}});
                const j = await r.json();
                if (j.code === 0 && j.data) out.days = Math.round(parseFloat(j.data.leftDays));
            }} catch (e) {{}}
            try {{
                const r = await fetch('https://{DOMAIN}/api/user/points', {{credentials:'include'}});
                const j = await r.json();
                if (typeof j.points !== 'undefined') out.points = Math.round(parseFloat(j.points));
            }} catch (e) {{}}
            return out;
        }}""") or {}
    except Exception:
        return {}


def do_exchange(page, plan):
    """用页面内 fetch 兑换，带上浏览器会话，避免二次被 CF 拦"""
    try:
        return page.evaluate(f"""async () => {{
            const body = new URLSearchParams({{planType: '{plan}'}});
            const r = await fetch('https://{DOMAIN}/api/user/exchange', {{
                method: 'POST', credentials: 'include', body
            }});
            const j = await r.json();
            return j;
        }}""") or {}
    except Exception as e:
        return {"code": -1, "message": str(e)[:80]}


def punch(page, label):
    """打开签到页 → 等 Turnstile → 点签到 → 返回结果字典"""
    captured = {}

    def on_response(resp):
        if "/api/user/checkin" in resp.url and "challenge" not in resp.url:
            try:
                captured.update(resp.json())
            except Exception:
                pass

    page.on("response", on_response)

    token = ""
    for attempt in range(1, 3):
        if attempt > 1:
            warn(f"[{label}] Turnstile 未就绪，重新加载页面（第 {attempt} 次）")
            try:
                page.reload(wait_until="domcontentloaded", timeout=90000)
            except Exception:
                pass
            page.wait_for_timeout(2000)

        try:
            page.goto(f"https://{DOMAIN}/console/checkin",
                      wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            warn(f"[{label}] 页面加载异常: {str(e)[:60]}")

        # 等 Turnstile 令牌（Camoufox 通常自动通过，无需点击）
        for _ in range(30):
            page.wait_for_timeout(2000)
            try:
                token = page.evaluate(
                    "() => (document.querySelector('[name=\"cf-turnstile-response\"]')||{}).value || ''")
            except Exception:
                token = ""
            if token:
                break
        if token:
            break

    if token:
        log(f"[{label}] Turnstile 已通过（令牌 {len(token)} 字符）")
    else:
        warn(f"[{label}] 未取得 Turnstile 令牌，仍尝试提交")

    page.wait_for_timeout(1200)

    # 找签到按钮：可点、文案含 check/punch，且不是兑换/其他按钮
    clicked = False
    try:
        buttons = page.evaluate("""() => [...document.querySelectorAll('button')]
            .map((b, i) => ({i, t: (b.innerText||'').trim(), d: b.disabled}))""")
        for b in buttons:
            t = (b["t"] or "").lower()
            if b["d"]:
                continue
            if any(k in t for k in ("check in", "checkin", "punch")) and "exchange" not in t:
                page.get_by_role("button", name=b["t"], exact=True).first.click(timeout=10000)
                clicked = True
                log(f"[{label}] 已点击签到按钮: {b['t']}")
                break
    except Exception as e:
        warn(f"[{label}] 点击签到按钮失败: {str(e)[:80]}")

    if not clicked:
        warn(f"[{label}] 未找到可点击的签到按钮（可能今日已签）")

    # 等签到接口返回
    for _ in range(10):
        page.wait_for_timeout(1200)
        if captured.get("code") is not None:
            break

    time.sleep(0.5)
    return captured, clicked


def send_wecom(title, lines):
    """企业微信群机器人，纯文本（markdown 在手机上会显示“暂不支持此消息类型”）"""
    if not QYWX_KEY:
        return False
    text = title + "\n" + "-" * 20 + "\n" + "\n".join(lines)
    raw = text.encode("utf-8")
    if len(raw) > 1900:
        text = raw[:1900].decode("utf-8", "ignore") + "\n..."
    try:
        r = requests.post(
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
            params={"key": QYWX_KEY},
            json={"msgtype": "text", "text": {"content": text}},
            timeout=15,
        )
        return (r.json() or {}).get("errcode") == 0
    except Exception as e:
        err(f"企业微信推送异常: {e}")
        return False


def main():
    log(f"GLaDOS 签到（Camoufox 浏览器通道）启动 · 域名 {DOMAIN}")

    accounts = parse_accounts(COOKIE_RAW)
    if not accounts:
        err("GLADOS_COOKIE 未设置或无法解析")
        send_wecom("❌ GLaDOS 签到未执行", ["GLADOS_COOKIE 未设置或无法解析"])
        sys.exit(1)
    log(f"共 {len(accounts)} 个账号；兑换计划: {EXCHANGE_PLAN or '未启用'}")

    if not os.path.exists(CAMOUFOX_BIN):
        err(f"Camoufox 浏览器不存在: {CAMOUFOX_BIN}")
        err("请确认 /ql/data/camoufox 完整（该目录是持久化的，正常不会被容器重建清掉）")
        send_wecom("❌ GLaDOS 签到失败", ["Camoufox 浏览器文件缺失，请检查 /ql/data/camoufox"])
        sys.exit(1)

    try:
        from camoufox.sync_api import Camoufox
    except Exception as e:
        err(f"Camoufox 模块不可用: {e}")
        err("容器可能已重建，请先在青龙终端执行: bash /ql/data/scripts/ql_restore_camoufox.sh")
        send_wecom(
            "❌ GLaDOS 签到失败",
            [f"Camoufox 依赖缺失: {str(e)[:80]}",
             "在青龙终端执行: bash /ql/data/scripts/ql_restore_camoufox.sh"],
        )
        sys.exit(1)

    results = []
    try:
        with Camoufox(
            headless=(HEADLESS if HEADLESS == "virtual" else False),
            executable_path=CAMOUFOX_BIN,
            os="windows",
            locale="zh-CN",
            i_know_what_im_doing=True,
        ) as browser:
            log("Camoufox 已启动")
            for idx, cookies in enumerate(accounts, 1):
                label = f"账号{idx}"
                item = {"index": idx, "label": label, "status": "unknown",
                        "points": 0, "days": None, "total": None,
                        "exchange": "", "message": "", "breakdown": None}
                ctx = None
                try:
                    ctx = browser.new_context()
                    ctx.add_cookies(cookies)
                    page = ctx.new_page()

                    resp, clicked = punch(page, label)
                    metrics = read_page_metrics(page)
                    item["days"] = metrics.get("days")
                    item["total"] = metrics.get("points")

                    code = resp.get("code")
                    message = str(resp.get("message") or "")
                    item["message"] = message
                    # 服务端下发的逐项构成（Base / 套餐 / 连续 / 光缆 / 幸运 / 站点 / 出口IP）
                    bd = resp.get("breakdown")
                    if isinstance(bd, dict) and bd:
                        item["breakdown"] = bd
                        log(f"[{label}] 积分明细: {json.dumps(bd, ensure_ascii=False)}")
                    earned = resp.get("points")
                    if isinstance(earned, (int, float)):
                        item["points"] = int(earned)

                    if code == 0:
                        item["status"] = "success"
                        log(f"[{label}] 签到成功: {message}")
                    elif code == 1 or "repeat" in message.lower() or "already" in message.lower() \
                            or "observation logged" in message.lower():
                        item["status"] = "repeat"
                        log(f"[{label}] 今日已签到: {message}")
                    elif code is not None:
                        item["status"] = "failure"
                        item["note"] = message[:60]
                        log(f"[{label}] 签到失败(code={code}): {message}")
                    else:
                        # 没抓到接口响应：用按钮态兜底
                        if not clicked:
                            item["status"] = "repeat"
                            log(f"[{label}] 今日已签到（按钮不可点）")
                        else:
                            item["status"] = "failure"
                            item["note"] = "未捕获签到响应"
                            warn(f"[{label}] 未捕获签到接口响应")

                    # 兑换：仅积分足够时执行
                    if EXCHANGE_PLAN in PLAN_POINTS and item["total"] is not None:
                        need = PLAN_POINTS[EXCHANGE_PLAN]
                        if item["total"] >= need:
                            log(f"[{label}] 积分 {item['total']} ≥ {need}，执行兑换 {EXCHANGE_PLAN}")
                            ex = do_exchange(page, EXCHANGE_PLAN)
                            if ex.get("code") == 0:
                                item["exchange"] = f"兑换成功({EXCHANGE_PLAN})"
                                log(f"[{label}] 兑换成功")
                            else:
                                item["exchange"] = f"兑换失败: {str(ex.get('message'))[:40]}"
                                warn(f"[{label}] 兑换失败: {ex}")
                            metrics2 = read_page_metrics(page)
                            if metrics2.get("days"):
                                item["days"] = metrics2["days"]
                            if metrics2.get("points") is not None:
                                item["total"] = metrics2["points"]
                        else:
                            item["exchange"] = f"积分不足({item['total']}/{need})"
                            log(f"[{label}] 积分 {item['total']} < {need}，跳过兑换")

                except Exception as e:
                    item["status"] = "failure"
                    item["note"] = f"{type(e).__name__}: {str(e)[:60]}"
                    err(f"[{label}] 处理异常: {e}")
                finally:
                    try:
                        if ctx:
                            ctx.close()
                    except Exception:
                        pass
                results.append(item)
    except Exception as e:
        err(f"浏览器启动失败: {e}")
        send_wecom("❌ GLaDOS 签到失败", [f"浏览器启动失败: {str(e)[:120]}"])
        sys.exit(1)

    # ---------------- 报告 ----------------
    success = sum(1 for r in results if r["status"] == "success")
    repeat = sum(1 for r in results if r["status"] == "repeat")
    failure = sum(1 for r in results if r["status"] == "failure")
    now = datetime.datetime.now(BEIJING_TZ).strftime("%m-%d %H:%M")

    emoji_map = {"success": "✅", "repeat": "🔄", "failure": "❌", "unknown": "⚠️"}
    status_map = {"success": "签到成功", "repeat": "重复签到", "failure": "签到失败", "unknown": "结果待确认"}

    lines = []
    for r in results:
        # 本次签到所得：优先取接口的 points 字段，缺失时从 message（Checkin! Got N points）兜底解析
        earned = int(r.get("points") or 0)
        if r["status"] == "success" and not earned:
            m = re.search(r"(?:got|获得)\s*\+?\s*(\d+)",
                          str(r.get("message") or ""), re.IGNORECASE)
            if m:
                earned = int(m.group(1))
                r["points"] = earned
        status_text = status_map[r["status"]]
        if r["status"] == "success" and earned > 0:
            status_text = f"签到成功 +{earned}"

        lines.append("")
        lines.append(f"👤 账号: {r['label']}")
        lines.append(f"🌐 域名: {DOMAIN}")
        lines.append(f"📝 状态: {emoji_map[r['status']]} {status_text}")
        if r["days"] is not None:
            lines.append(f"📅 剩余: {r['days']}天")
        if r["total"] is not None:
            lines.append(f"💰 积分: {r['total']}")
        bd = r.get("breakdown")
        if isinstance(bd, dict) and bd and all(isinstance(v, (int, float)) for v in bd.values()):
            parts = " ".join(f"{k}{v:+g}" for k, v in bd.items())
            lines.append(f"🧮 明细: {parts}")
        if r["exchange"]:
            lines.append(f"🎁 兑换: {r['exchange']}")
        if r.get("note"):
            lines.append(f"ℹ️ 提示: {r['note']}")

    title = f"🎉 GLaDOS 签到汇总 {now}"
    summary = f"✅成功 {success}  🔁已签 {repeat}  ❌失败 {failure}"
    log("========== 签到总结 ==========")
    log(title)
    log(summary)
    for line in lines:
        if line:
            log(line)

    ok = send_wecom(title, [summary] + lines)
    log(f"企业微信推送: {'成功' if ok else ('未配置' if not QYWX_KEY else '失败')}")

    sys.exit(1 if failure else 0)


if __name__ == "__main__":
    main()
