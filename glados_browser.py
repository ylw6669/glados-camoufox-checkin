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
import signal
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


HIDE_BACKDROP_JS = """() => {
    // GLaDOS 对「24 小时未更新订阅配置」的账号会弹配置提醒框，它的 .ui-dialog-backdrop
    // 遮罩会挡住签到区域并导致 Turnstile 加载失败。这里只用 CSS 隐藏遮罩，不改任何服务端状态。
    if (!document.getElementById('hide-backdrop')) {
        const s = document.createElement('style');
        s.id = 'hide-backdrop';
        s.textContent = '.ui-dialog-backdrop{display:none!important}';
        (document.head || document.documentElement).appendChild(s);
    }
    document.querySelectorAll('.ui-dialog-backdrop').forEach(e => e.remove());
}"""


def _token_of(page):
    try:
        return page.evaluate(
            "() => (document.querySelector('[name=\"cf-turnstile-response\"]')||{}).value || ''") or ""
    except Exception:
        return ""


def _buttons(page):
    try:
        return page.evaluate("""() => [...document.querySelectorAll('button')]
            .map(b => ({t: (b.innerText||'').trim(), d: b.disabled}))""") or []
    except Exception:
        return []


def punch(page, label, max_rounds=8):
    """打开签到页 → 过 Turnstile → 点签到 → 返回 (接口响应, 是否点到按钮, 是否拿到令牌)

    2026-12-28 起 GLaDOS 的签到页有三处变化，这里全部处理：
      1. 页面对 24h 未更新订阅的账号弹「Please Update Your Configuration File」遮罩（CSS 隐藏）
      2. Turnstile 从 invisible 自动通过变成交互式复选框（需要点一下）
      3. 交互式验证有概率直接变 Retry / failed to load，重新加载页面多试几轮即可通过
    """
    captured = {}

    def on_response(resp):
        if "/api/user/checkin" in resp.url and "challenge" not in resp.url:
            try:
                captured.update(resp.json())
            except Exception:
                pass

    page.on("response", on_response)

    token = ""
    already_checked = False

    def hide_modal():
        try:
            page.evaluate(HIDE_BACKDROP_JS)
        except Exception:
            pass

    for rnd in range(1, max_rounds + 1):
        if rnd > 1:
            warn(f"[{label}] Turnstile 未通过，重新加载页面重试（第 {rnd}/{max_rounds} 轮）")

        try:
            page.goto(f"https://{DOMAIN}/console/checkin",
                      wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            warn(f"[{label}] 页面加载异常: {str(e)[:60]}")

        page.wait_for_timeout(3500)
        hide_modal()
        page.wait_for_timeout(2500)
        hide_modal()

        # 今日已签：按钮显示为禁用的 "Checkin! Got N Points" / "Checked in" / "Done for today"，
        # 此时页面可能压根不显示 Turnstile，直接结束，不用再空转 8 轮。
        try:
            texts = [(b["t"] or "").lower() for b in _buttons(page)]
            if any(("got" in t and "point" in t) or "checked in" in t or "done for today" in t for t in texts):
                already_checked = True
                break
        except Exception:
            pass

        # 先看会不会自动出令牌（invisible 模式）
        for _ in range(8):
            token = _token_of(page)
            if token:
                break
            page.wait_for_timeout(2000)

        if token:
            break

        # 没有自动出令牌：如果是交互式复选框，点它
        btns = _buttons(page)
        has_retry = any((b["t"] or "").lower() == "retry" for b in btns)
        has_verify = any("verification required" in (b["t"] or "").lower() for b in btns)

        if has_verify and not has_retry:
            try:
                box = page.get_by_role("button", name="Verification required").first.bounding_box(timeout=4000)
                if box:
                    # 复选框在「Verification required」按钮上方偏左（按 2560x1265 截图换算的相对偏移）
                    cx = box["x"] + box["width"] / 2 - 134
                    cy = box["y"] - 54
                    page.mouse.move(cx - 150, cy - 70, steps=10)
                    page.wait_for_timeout(350)
                    page.mouse.move(cx, cy, steps=18)
                    page.wait_for_timeout(550)
                    page.mouse.click(cx, cy)
                    log(f"[{label}] 已点击 Turnstile 复选框")
            except Exception as e:
                warn(f"[{label}] 点击复选框失败: {str(e)[:70]}")

            # 等结果（成功出令牌，或失败出 Retry）
            for _ in range(10):
                page.wait_for_timeout(2000)
                token = _token_of(page)
                if token:
                    break
                if any((b["t"] or "").lower() == "retry" for b in _buttons(page)):
                    break

        if token:
            break

        # 失败或没反应：稍等再重新加载页面，避免短时间内高频冲击验证接口
        page.wait_for_timeout(4000)

    if token:
        log(f"[{label}] Turnstile 已通过（令牌 {len(token)} 字符）")
    else:
        warn(f"[{label}] 未取得 Turnstile 令牌（重试 {max_rounds} 轮后仍失败）")

    page.wait_for_timeout(1200)

    # 找签到按钮：可点、文案含 check/punch，且不是兑换/其他按钮
    clicked = False
    try:
        for b in _buttons(page):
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

    if not clicked and not already_checked:
        # 今日已签时页面按钮是禁用的 "Checkin! Got N Points" / "Checked in" / "Done for today"，
        # 此时 Turnstile 往往压根不显示、也拿不到令牌，不能因此误判为“验证失败”。
        try:
            texts = [(b["t"] or "").lower() for b in _buttons(page)]
            already_checked = any(
                ("got" in t and "point" in t) or "checked in" in t or "done for today" in t
                for t in texts
            )
        except Exception:
            pass
        if already_checked:
            log(f"[{label}] 页面显示今日已签到")
        else:
            warn(f"[{label}] 未找到可点击的签到按钮")

    # 等签到接口返回
    for _ in range(10):
        page.wait_for_timeout(1200)
        if captured.get("code") is not None:
            break

    time.sleep(0.5)
    return captured, clicked, bool(token), already_checked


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
    # 硬超时保护：Camoufox/Playwright 偶发卡死（曾出现进程挂住十几天不退出的情况），
    # 超时后强制清理浏览器子进程并退出，避免僵尸进程堆积拖垮后续运行。
    def _watchdog(signum, frame):
        err("运行超过 10 分钟，强制退出并清理浏览器子进程")
        os.system("pkill -9 -f camoufox-bin >/dev/null 2>&1; pkill -9 -f playwright/driver >/dev/null 2>&1")
        os._exit(1)

    try:
        signal.signal(signal.SIGALRM, _watchdog)
        signal.alarm(900)
    except Exception:
        pass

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

                    resp, clicked, has_token, already_checked = punch(page, label)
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
                        # 没抓到接口响应：用令牌 + 按钮态兜底
                        if clicked:
                            item["status"] = "failure"
                            item["note"] = "未捕获签到响应"
                            warn(f"[{label}] 未捕获签到接口响应")
                        elif has_token or already_checked:
                            # 有令牌但按钮不可点 / 页面已显示“今日已签到” → 确实已签
                            item["status"] = "repeat"
                            log(f"[{label}] 今日已签到（按钮不可点）")
                        else:
                            # 没有令牌又没点到按钮 → 是验证失败，绝不能报成“已签到”
                            item["status"] = "failure"
                            item["note"] = "Turnstile 未通过，签到未提交"
                            warn(f"[{label}] Turnstile 未通过，签到未提交")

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
                # 账号之间稍作停顿：同一 IP 连续做两次 Turnstile 验证容易被加严
                if idx < len(accounts):
                    time.sleep(12)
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
