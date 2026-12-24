#!/usr/bin/env python3
"""
Bot-hosting.net 免费套餐自动续期（修正版）

与原版的关键区别：
  1. 续期是否成功只认「服务端状态」：/dash/billings/__data.json 里的
     freeRenewalDueAt 是否真的往后推了。不再用「页面上有没有倒计时」猜。
  2. 不再靠按钮文案/宽泛 class 定位续期按钮，直接按文本精确匹配 + 校验 disabled。
  3. 直接带 Turnstile token 打 /api/billing/renew-free，拿到 HTTP 状态和 JSON 错误码
     （比如 RENEW_AUTOMATED 会被明确报出来）。
  4. 未到 freeRenewalOpensAt 时不再硬点按钮，直接报倒计时退出。
  5. 调度：把「下次真正该尝试的时间」写进仓库的 state 分支
     （scripts/schedule.py）。workflow 每小时触发一次，先跑 schedule.py due
     做门禁，没到点就直接结束，不装依赖、不登录、不开浏览器。
  6. 登录 Turnstile 连续 2 轮点不出 token → 认为当前出口 IP 被 CF 盯上：
     通过 sing-box 的 Clash API 把出口从「urltest 自动选优」切到另一个节点
     （换 IP）重开浏览器再登一次；两轮都不过才判登录失败。用完切回 auto。

环境变量：
  EMAIL / PASSWORD            必填
  TG_BOT_TOKEN / TG_CHAT_ID   选填
  IS_PROXY / PROXY_SERVER     setup_proxy.sh 写入（socks5://127.0.0.1:1080）
  HEADLESS                    默认 false（UC 模式需要真实窗口 + xvfb）
  DUMP                        设为 1 时失败会存截图/HTML 到 debug/
"""

import base64
import json
import os
import random
import subprocess
import sys
import time
import urllib.parse

import requests
from seleniumbase import SB

_SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
try:
    import schedule as sched  # noqa: E402
except Exception:  # noqa: BLE001
    sched = None

# 失败重试退避：30min, 1h, 2h, 4h, 6h（封顶 6h）
RETRY_BASE = 1800
RETRY_MAX = 6 * 3600

EMAIL = os.environ.get("EMAIL") or ""
PASSWORD = os.environ.get("PASSWORD") or ""
TG_CHAT_ID = os.environ.get("TG_CHAT_ID") or ""
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""

BASE_URL = "https://bot-hosting.net"
LOGIN_URL = f"{BASE_URL}/login"
BILLINGS_PAGE = f"{BASE_URL}/dash/billings"
BILLINGS_DATA_API = "/dash/billings/__data.json"

IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "socks5://127.0.0.1:1080"
HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true"
DUMP = os.environ.get("DUMP", "false").lower() == "true"

# sing-box 的 Clash API（scripts/sub_to_singbox.py 里配的 127.0.0.1:9090）
CLASH_API = os.environ.get("CLASH_API", "").strip() or "http://127.0.0.1:9090"
TURNSTILE_ROTATE_ROUNDS = 2       # 登录 Turnstile 最多换几轮出口（每轮换一个节点）——诊断跑临时调小，之后改回 6
LOGIN_TS_TIMEOUT = 90             # 每轮登录 Turnstile 的预算（秒）；90s ≈ 2 遍候选偏移扫描

# Turnstile 复选框在控件盒子里的横向候选偏移（px，相对盒子左边缘）。
# 2026-12-24 实测（Chrome 159，控件盒子 300×71）：复选框画在 hr.x+9 .. hr.x+32，中心 ≈ hr.x+20。
# 点一次之后要等 CF 确认（手动是 3~5s，走代理更慢），确认完 token 才会出来；
# 确认期间绝不能再点，所以 TS_CLICK_WAIT 给足 9s，等满还没出才换下一个偏移。
TS_CLICK_OFFSETS = (20, 16, 24, 28, 12, 30)
TS_CLICK_WAIT = 9.0               # 点一下之后等 CF 确认的秒数（期间只轮询 token，不再点）

if not (EMAIL and PASSWORD):
    print("未配置 EMAIL / PASSWORD，退出。")
    sys.exit(1)

T0 = time.time()


def log(msg):
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# 通知
# --------------------------------------------------------------------------- #
def masked_email():
    """极简掩码：只留前两位 + 后两位，不带域名。

    公开仓库的 Actions 日志任何人都能看到，不能暴露邮箱域名。
    """
    name = EMAIL.split("@", 1)[0]
    if len(name) > 4:
        return f"{name[:2]}****{name[-2:]}"
    return f"{name[:2]}****" if name else "****"


def tg_send(text):
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log("Telegram 未配置，跳过通知")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=15,
        )
        log(f"Telegram 通知已发送 ({r.status_code})")
    except Exception as e:  # noqa: BLE001
        log(f"Telegram 发送失败: {e}")


def tg_send_photo(path, caption=""):
    """把一张本地 PNG 发到同一个 Telegram 会话（诊断截图用）。"""
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        return False
    try:
        with open(path, "rb") as f:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                data={"chat_id": TG_CHAT_ID, "caption": caption[:900]},
                files={"photo": (os.path.basename(path), f, "image/png")},
                timeout=20,
            )
        log(f"Telegram 截图已发送 ({r.status_code})")
        return r.status_code == 200
    except Exception as e:  # noqa: BLE001
        log(f"Telegram 截图发送失败: {e}")
        return False


# --------------------------------------------------------------------------- #
# 换出口（sing-box Clash API）—— 只在登录 Turnstile 点不出 token 时用
# --------------------------------------------------------------------------- #
def clash_get(path, timeout=5):
    try:
        r = requests.get(CLASH_API + path, timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except Exception:  # noqa: BLE001
        pass
    return None


def clash_pick(name, timeout=5):
    """把 selector 'pick' 切到指定节点（'auto' 或 'n0'…）；成功返回 True。"""
    try:
        r = requests.put(CLASH_API + "/proxies/pick",
                         json={"name": name}, timeout=timeout)
        return r.status_code in (200, 204)
    except Exception:  # noqa: BLE001
        return False


def clash_now():
    d = clash_get("/proxies/pick")
    return (d or {}).get("now") or ""


def auto_now():
    """urltest 现在选的节点（auto 的 now）。"""
    d = clash_get("/proxies/auto")
    return (d or {}).get("now") or ""


def clash_node_tags():
    """selector 里可选的节点 tag（排除 auto 自己）。"""
    d = clash_get("/proxies/pick")
    return [t for t in ((d or {}).get("all") or []) if t != "auto"]


def clash_delays(tags, url="https://bot-hosting.net/login", timeout_ms=3000, timeout=15):
    """测节点延迟（毫秒），返回 {tag: delay}；不通的节点不在结果里。

    先试 group 的批量测速（一次返回所有节点，实测 ~3s）——sing-box 有；
    没有就退化为逐个 /proxies/<tag>/delay。
    """
    q = urllib.parse.urlencode({"timeout": timeout_ms, "url": url})
    g = clash_get(f"/group/pick/delay?{q}", timeout=timeout)
    if isinstance(g, dict) and g:
        return {t: int(v) for t, v in g.items()
                if t in tags and isinstance(v, (int, float)) and v >= 0}
    out = {}
    for t in tags:
        d = clash_get(f"/proxies/{urllib.parse.quote(t)}/delay?{q}", timeout=timeout)
        if d and isinstance(d.get("delay"), (int, float)):
            out[t] = int(d["delay"])
    return out


def rotate_exit(tried):
    """换一个没试过的节点当出口；返回换上的节点 tag（失败/没得换返回 ""）。

    tried: 已试过的节点集合（本函数会往里加）。
    策略：把所有节点按「对 bot-hosting 的延迟」测一遍 → 快的优先，
    跳过已试过的 → 切过去。没有任何可用节点就返回空，让 caller 保持 auto。
    """
    if not IS_PROXY:
        log("未用代理，没法换出口")
        return ""
    tags = clash_node_tags()
    if not tags:
        log("Clash API 不可用或没有可选节点，保持 auto")
        return ""
    delays = clash_delays(tags)
    log(f"换出口：{len(tags)} 个节点中 {len(delays)} 个可测通")
    if not delays:
        return ""
    for tag, delay in sorted(delays.items(), key=lambda kv: kv[1]):
        if tag in tried:
            continue
        if clash_pick(tag):
            tried.add(tag)
            log(f"换出口 → {tag}（延迟 {delay}ms，当前 now={clash_now()}）")
            return tag
    log("没有没试过的可用节点了")
    return ""


# 12-22 run 36 唯一过了 Turnstile 的节点是 n29（日志 auto=n29）。12-23 起试过的 10 个出口
# （n0/n19/n20/n21/n24/n27/n30/n33/n40 + runner 直连）全被 CF 判 Verification failed，
# 所以轮换时先把这几个「以前过过的」节点捞出来单独试一轮，再走按延迟选优的 rotate_exit。
PREFERRED_NODES = ("n29",)


def pick_preferred(tried):
    """先试 PREFERRED_NODES 里还没试过、且订阅里还在的节点；没有可用的返回 ""。"""
    try:
        tags = clash_node_tags()
    except Exception:  # noqa: BLE001
        tags = []
    for tag in PREFERRED_NODES:
        if tag in tags and tag not in tried and clash_pick(tag):
            tried.add(tag)
            log(f"优先试以前成功过的节点 → {tag}（当前 now={clash_now()}）")
            return tag
    return ""


def notify(status, extra="", error="", expiry=""):
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
    lines = ["Bot-hosting 自动续期", "", status, f"账号: {masked_email()}"]
    if expiry:
        lines.append(f"到期时间: {expiry}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"错误: {error}")
    lines.append(f"时间: {now} (UTC+8)")
    tg_send("\n".join(lines))


# --------------------------------------------------------------------------- #
# 浏览器内 JS
# --------------------------------------------------------------------------- #
FETCH_ASYNC_JS = """
var cb = arguments[arguments.length - 1];
var url = arguments[0], method = arguments[1], body = arguments[2];
fetch(url, {
    method: method,
    credentials: 'include',
    headers: ('GET' === method ? {} : {'Content-Type': 'application/json'}),
    body: ('GET' === method ? undefined : body)
}).then(function (r) {
    return r.text().then(function (t) { cb({status: r.status, body: t}); });
}).catch(function (e) { cb({status: 0, body: String(e)}); });
"""

# Turnstile token：优先官方 JS 接口，其次表单隐藏域
TOKEN_JS = """
try {
    if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse();
        if (t) return t;
    }
} catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_PRESENT_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

# 只点「未禁用 + 文本正好是 Renew free plan」的按钮，并把所有按钮文案带回来做诊断
CLICK_RENEW_JS = """
var info = {clicked: false, texts: []};
var btns = document.querySelectorAll('button');
for (var i = 0; i < btns.length; i++) {
    var b = btns[i];
    var t = (b.textContent || '').replace(/\\s+/g, ' ').trim();
    if (t) info.texts.push((b.disabled ? '[x] ' : '[ ] ') + t.slice(0, 48));
    if (!b.disabled && /^renew free plan$/i.test(t)) {
        b.scrollIntoView({block: 'center'});
        b.click();
        info.clicked = true;
    }
}
info.dialog = !!document.querySelector('#renew-dialog');
return info;
"""

CLICK_CONFIRM_JS = """
var btns = document.querySelectorAll('#renew-dialog button, div[role="dialog"] button');
for (var i = 0; i < btns.length; i++) {
    var b = btns[i];
    var cls = b.className || '';
    if (cls.indexOf('btn-primary') >= 0 && !b.disabled) {
        b.click();
        return {clicked: true, text: (b.textContent || '').trim().slice(0, 40)};
    }
    if (cls.indexOf('btn-primary') >= 0 && b.disabled) {
        return {clicked: false, reason: 'confirm button disabled (no turnstile token yet)'};
    }
}
return {clicked: false, reason: 'confirm button not found'};
"""


def drv_of(sb):
    return getattr(sb, "driver", sb)


def ensure_connected(sb):
    """UC 模式点击 Turnstile 后，SeleniumBase 会 disconnect chromedriver；
    后续任何 driver.* 调用都会 Connection refused（runner 上实测）。
    这里手动 reconnect（等价于 sb.reconnect()）。
    """
    try:
        if hasattr(sb, "is_connected") and not sb.is_connected():
            if hasattr(sb, "reconnect"):
                sb.reconnect()
            else:
                drv_of(sb).connect()
            time.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass


def run_js(sb, script):
    """执行一段 JS。

    UC 模式下 driver 可能处于断开状态（captcha 期间 SeleniumBase 会 disconnect），
    这时 sb.driver.execute_script 会抛异常 → 回退到 sb.cdp.evaluate。
    这也是旧版 app.py 的 js() 里做过的事——新版一度丢了，导致 runner 上
    「无法定位 Turnstile 控件坐标」。
    """
    ensure_connected(sb)
    try:
        r = sb.execute_script(script)
        return r
    except Exception:  # noqa: BLE001
        try:
            return sb.cdp.evaluate("(function(){ " + script + " })()")
        except Exception:  # noqa: BLE001
            return None


def browser_fetch(sb, path, method="GET", payload=None):
    ensure_connected(sb)
    drv = drv_of(sb)
    drv.set_script_timeout(90)
    body = json.dumps(payload) if payload is not None else None
    return drv.execute_async_script(FETCH_ASYNC_JS, path, method, body)


def turnstile_token(sb):
    try:
        tok = run_js(sb, TOKEN_JS)
        return tok if isinstance(tok, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def turnstile_token_cdp(sb):
    """只走 sb.cdp.evaluate（直连 CDP 的 Runtime.evaluate，不经过 chromedriver 的
    execute_script）。

    run 52~55 的 Turnstile 事件流都是：点击 → interactiveBegin → (~1s) interactiveEnd
    → (~0.4s) fail 600010。而我们的等待循环每 0.3s 调一次 turnstile_token() →
    sb.execute_script → chromedriver 在挑战进行中反复执行 JS。校验窗口里被 WebDriver
    插一脚是典型的自动化特征。这里改成：点完之后纯 sleep，不做任何 JS 调用，
    睡醒了再用最轻的 CDP evaluate 看一眼 token。
    """
    try:
        tok = sb.cdp.evaluate("(function(){ " + TOKEN_JS + " })()")
        return tok if isinstance(tok, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _activate_window():
    """Xvfb 下把 Chrome 窗口提到前台，否则 xdotool 点击可能落在别处。"""
    if os.name == "nt":
        return
    for cls in ("chrome", "chromium", "Chromium", "Chrome", "google-chrome"):
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                               capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                               timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:  # noqa: BLE001
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"],
                       timeout=3, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def _ts_box(sb):
    """定位 Turnstile 控件盒子（视口坐标）→ {"x","y","w","h"}；找不到返回 None。

    2026-12 起 Cloudflare 把 Turnstile 的 iframe 挪进了 closed shadow root：
    light DOM 里没有 iframe / .cf-turnstile，只剩一个 0×0 的隐藏
    input[name="cf-turnstile-response"]。closed shadow root 用 el.shadowRoot 取不到，
    所以 findWidget() 现在基本找不到东西，真正管用的是 boxFromTokenInput()：
    隐藏 input 的 parentElement 就是 Turnstile 自己建的控件容器 div（实测 300×71）。

    只认 parentElement 这一层：再往上就是页面自己的 400 宽 flex 包装层，拿它当
    盒子算出来的点在控件左边缘外侧（run 41 前 7 次点 (490,604) 就是这么来的）。
    控件还没渲染完时容器是塌的（宽高接近 0）→ 当作没找到，等下一轮再取。
    """
    try:
        return run_js(sb, """
            function findWidget(root) {
                var els = root.querySelectorAll(
                    'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
                for (var i = 0; i < els.length; i++) {
                    var r = els[i].getBoundingClientRect();
                    if (r.width > 50 && r.height > 20) return els[i];
                }
                var all = root.querySelectorAll('*');
                for (var j = 0; j < all.length; j++) {
                    if (all[j].shadowRoot) {
                        var f = findWidget(all[j].shadowRoot);
                        if (f) return f;
                    }
                }
                return null;
            }
            function boxFromTokenInput() {
                var el = document.querySelector('input[name="cf-turnstile-response"]');
                var cur = el ? el.parentElement : null;
                if (!cur) return null;
                var r = cur.getBoundingClientRect();
                if (r.width >= 100 && r.width <= 600 && r.height >= 30 && r.height <= 140) return cur;
                return null;
            }
            var hit = boxFromTokenInput() || findWidget(document);
            if (!hit) return null;
            var hr = hit.getBoundingClientRect();
            return {x: Math.round(hr.x), y: Math.round(hr.y),
                    w: Math.round(hr.width), h: Math.round(hr.height)};
        """)
    except Exception:  # noqa: BLE001
        return None


def wait_token(sb, seconds):
    """轮询 token，seconds 秒内拿到返回 True。"""
    t_end = time.time() + seconds
    while time.time() < t_end:
        time.sleep(0.3)
        if turnstile_token(sb):
            return True
    return False


# --------------------------------------------------------------------------- #
# 诊断探针（只读，不改流程）：Turnstile error-callback 错误码 + 浏览器指纹 + WebRTC
# --------------------------------------------------------------------------- #
# 纯被动监听：Turnstile 的挑战 iframe 会往父窗口 postMessage（init / interactiveBegin /
# complete / 以及失败时的事件和错误码都在里面）。在页面加载后、提交邮箱前用 run_js 注入
# （页面函数体形式，末尾 return 给 run_js 读回来）。
# 不碰 window.turnstile —— 试过用 defineProperty 劫持它，api.js 里 `"turnstile" in window`
# 为 true 会误判「已加载过」，控件直接不渲染；也试过 Page.addScriptToEvaluateOnNewDocument，
# 在 chromedriver + UC 模式下没生效（window.__tsDiag 读出来是 null），所以改成 run_js 注入。
TS_HOOK_JS = r"""
if (!window.__tsDiag) {
  window.__tsDiag = {msgs: []};
  window.addEventListener('message', function(e){
    try {
      var d = e.data;
      var s = (typeof d === 'string') ? d : JSON.stringify(d);
      if (!s) return;
      s = s.replace(/("token"\s*:\s*")[^"]{16,}(")/, '$1<tok>$2');
      if (s.length > 240) s = s.slice(0, 240);
      var t = Math.round(performance.now());
      window.__tsDiag.msgs.push(t + ' ' + String(e.origin || '').slice(0, 40) + ' | ' + s);
      if (window.__tsDiag.msgs.length > 60) window.__tsDiag.msgs.shift();
    } catch(err) {}
  }, true);
}
return JSON.stringify(window.__tsDiag);
"""

FP_JS = r"""
var o = {};
try {
  o.ua = navigator.userAgent;
  o.lang = navigator.language; o.langs = (navigator.languages || []).join(',');
  o.webdriver = navigator.webdriver;
  o.platform = navigator.platform; o.cores = navigator.hardwareConcurrency; o.mem = navigator.deviceMemory;
  o.plugins = navigator.plugins ? navigator.plugins.length : -1;
  o.tz = Intl.DateTimeFormat().resolvedOptions().timeZone; o.tzOff = new Date().getTimezoneOffset();
  o.screen = [screen.width, screen.height, screen.availWidth, screen.availHeight, window.devicePixelRatio].join('x');
  o.win = [window.outerWidth, window.outerHeight, window.innerWidth, window.innerHeight, window.screenX, window.screenY].join(',');
  var c = document.createElement('canvas');
  var gl = c.getContext('webgl') || c.getContext('experimental-webgl');
  if (gl) {
    var ext = gl.getExtension('WEBGL_debug_renderer_info');
    o.glVendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    o.glRenderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
  } else { o.gl = 'none'; }
  o.conn = navigator.connection ? navigator.connection.effectiveType : '';
} catch(e) { o.err = String(e); }
return JSON.stringify(o);
"""

WEBRTC_PROBE_JS = r"""
var done = false;
var cb = arguments[arguments.length - 1];
var out = {cands: [], err: null};
var pc = null;
function fin(){ if (done) return; done = true; try { pc && pc.close(); } catch(e){} cb(out); }
try {
  pc = new RTCPeerConnection({iceServers: [{urls: 'stun:stun.l.google.com:19302'}, {urls: 'stun:stun.cloudflare.com:3478'}]});
  pc.createDataChannel('x');
  pc.onicecandidate = function(e){
    if (e.candidate && e.candidate.candidate) { out.cands.push(e.candidate.candidate); }
    else if (!e.candidate) { fin(); }
  };
  pc.createOffer().then(function(d){ return pc.setLocalDescription(d); }).catch(function(err){ out.err = String(err); fin(); });
  setTimeout(fin, 4000);
} catch (e) { out.err = String(e); fin(); }
"""


def _install_ts_hook(sb):
    """在页面里挂一个被动 postMessage 监听，记录 Turnstile 挑战 iframe 发来的事件。"""
    try:
        r = run_js(sb, TS_HOOK_JS)
        log(f"Turnstile 诊断监听已安装: {str(r)[:120]}")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"安装 Turnstile 诊断监听失败: {type(e).__name__}: {str(e)[:160]}")
        return False


def _ts_diag(sb):
    """读 window.__tsDiag 摘要：消息条数 + 各 event 计数 + 最后 8 条消息。

    只打前面几条的话，后面真正关键的事件（interactiveEnd / complete / error）会被截掉，
    所以这里在 JS 里先统计再只回传尾部。
    """
    try:
        return run_js(sb, r"""
            var d = window.__tsDiag || null;
            if (!d) return 'null';
            var msgs = d.msgs || [];
            var ev = {};
            for (var i = 0; i < msgs.length; i++) {
                var m = msgs[i].match(/"event":"([a-zA-Z]+)"/);
                if (m) ev[m[1]] = (ev[m[1]] || 0) + 1;
            }
            return JSON.stringify({n: msgs.length, events: ev, tail: msgs.slice(-8)});
        """)
    except Exception:  # noqa: BLE001
        return None


def _fp_probe(sb):
    """打印浏览器指纹关键项 + WebRTC candidate（看有没有泄露真实 IP）。"""
    try:
        fp = run_js(sb, FP_JS)
        log(f"指纹: {str(fp)[:700]}")
    except Exception as e:  # noqa: BLE001
        log(f"指纹探针失败: {e}")
    try:
        ensure_connected(sb)
        drv = drv_of(sb)
        drv.set_script_timeout(10)
        wr = drv.execute_async_script(WEBRTC_PROBE_JS)
        if isinstance(wr, dict):
            slim = []
            for cstr in (wr.get("cands") or []):
                parts = cstr.split()
                ip = parts[4] if len(parts) > 4 else "?"
                typ = ""
                for j, p in enumerate(parts):
                    if p == "typ" and j + 1 < len(parts):
                        typ = parts[j + 1]
                slim.append(f"{typ}:{ip}")
            log(f"webrtc candidates: {slim} err={wr.get('err')}")
        else:
            log(f"webrtc 探针返回: {str(wr)[:300]}")
    except Exception as e:  # noqa: BLE001
        log(f"webrtc 探针失败: {type(e).__name__}: {str(e)[:160]}")


def _exit_geo():
    """通过当前代理查出口 IP 的归属地/时区（失败返回 {}）。"""
    if not IS_PROXY:
        return {}
    try:
        r = requests.get("https://ipinfo.io/json",
                         proxies={"http": PROXY_SERVER, "https": PROXY_SERVER}, timeout=12)
        if r.status_code == 200:
            return r.json()
        log(f"ipinfo HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        log(f"ipinfo 查询失败: {type(e).__name__}: {str(e)[:120]}")
    return {}


def _apply_tz(sb):
    """把浏览器时区改成出口 IP 所在时区（CDP Emulation.setTimezoneOverride）。

    之前 runner 上是 UTC、en-US，出口却在别的时区 —— 时区和 IP 归属地对不上是常见的
    代理/机房特征。拿不到 geo 就退回 Asia/Shanghai（手动登录那台机器的时区）。
    """
    geo = _exit_geo()
    tz = (geo or {}).get("timezone") or "Asia/Shanghai"
    try:
        ensure_connected(sb)
        drv_of(sb).execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
        log(f"出口 geo: ip={geo.get('ip')} country={geo.get('country')} city={geo.get('city')} "
            f"org={str(geo.get('org'))[:40]} → 浏览器时区设为 {tz}")
        return tz
    except Exception as e:  # noqa: BLE001
        log(f"设置时区失败: {type(e).__name__}: {str(e)[:120]}")
        return None


def _human_mouse_move(drv, x, y):
    """拟人鼠标轨迹：从屏幕内随机起点分 18~26 步 ease-out 移到 (x, y)，带轻微抖动。

    run 52 拿到的 Turnstile 错误码是 600010（challenge execution failure / bot-like
    behavior detected）。之前是 mouseMoved 瞬移到坐标立刻按下——没有轨迹、没有停顿，
    这是最典型的机器人行为特征。这里补上轨迹：移动 → 停顿 → 对准 → 再按下。
    """
    x0 = random.randint(40, 1240)
    y0 = random.randint(60, 700)
    if abs(x0 - x) < 60 and abs(y0 - y) < 60:      # 起点别离目标太近
        y0 = max(40, y - 180)
    steps = random.randint(18, 26)
    for i in range(1, steps + 1):
        t = i / float(steps)
        e = 1.0 - (1.0 - t) ** 3                    # ease-out：先快后慢
        jit = (1.0 - t)                              # 越接近目标抖动越小
        px = x0 + (x - x0) * e + random.uniform(-2.0, 2.0) * jit
        py = y0 + (y - y0) * e + random.uniform(-2.0, 2.0) * jit
        drv.execute_cdp_cmd("Input.dispatchMouseEvent",
                            {"type": "mouseMoved", "x": round(px, 1), "y": round(py, 1),
                             "button": "none", "buttons": 0})
        time.sleep(random.uniform(0.012, 0.035))
    time.sleep(random.uniform(0.15, 0.35))          # 到点后停一下
    drv.execute_cdp_cmd("Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0})
    time.sleep(random.uniform(0.08, 0.22))          # 对准再停一下


def cdp_click(sb, x, y, human=True):
    """用 CDP Input.dispatchMouseEvent 在「视口坐标」上真实点一下。

    和 xdotool / pyautogui 不同：坐标就是 getBoundingClientRect 那套视口坐标，
    不依赖 X11 窗口位置、窗口有没有焦点、窗口装饰高度；由浏览器自己按坐标做
    命中测试并派发到最顶层 frame（包括 challenges.cloudflare.com 的 OOPIF）。
    human=True 时先走拟人鼠标轨迹再按下（见 _human_mouse_move）。
    """
    try:
        ensure_connected(sb)
        drv = drv_of(sb)
        if human:
            _human_mouse_move(drv, x, y)
        else:
            drv.execute_cdp_cmd("Input.dispatchMouseEvent",
                                {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0})
            time.sleep(0.06)
        for typ in ("mousePressed", "mouseReleased"):
            drv.execute_cdp_cmd("Input.dispatchMouseEvent",
                                {"type": typ, "x": x, "y": y, "button": "left",
                                 "buttons": 1, "clickCount": 1})
            time.sleep(random.uniform(0.04, 0.09))
        return True
    except Exception as e:  # noqa: BLE001
        log(f"cdp_click 失败: {type(e).__name__}: {str(e)[:160]}")
        return False


def _log_x11_geom():
    """诊断：把 xdotool 眼里的 Chrome 窗口几何 / 指针位置打进日志。"""
    try:
        wids = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", "chrome"],
                              capture_output=True, text=True, timeout=5).stdout.split()
        for wid in wids[:1]:
            g = subprocess.run(["xdotool", "getwindowgeometry", "--shell", wid],
                               capture_output=True, text=True, timeout=5).stdout.split()
            log("x11 chrome 窗口几何: " + " ".join(g)[:200])
    except Exception as e:  # noqa: BLE001
        log(f"x11 窗口几何读取失败: {e}")
    try:
        loc = subprocess.run(["xdotool", "getmouselocation", "--shell"],
                             capture_output=True, text=True, timeout=5).stdout.split()
        log("x11 指针: " + " ".join(loc)[:160])
    except Exception as e:  # noqa: BLE001
        log(f"x11 指针读取失败: {e}")


_first_click_shot_done = False


def xdotool_click(sb, timeout=10):
    """点 Turnstile 复选框直到出 token（或候选偏移用完）；出 token 返回 True。

    流程对齐手动操作（2026-12-24 按用户手动续期的经验改）：
      1) 等控件加载出来（_ts_box 轮询到盒子出现为止）
      2) 在复选框上点一下（CDP 真实鼠标事件，视口坐标；CDP 不可用才退 xdotool 屏幕坐标）
      3) 等 3~5s 让 CF 确认——期间绝不再点，只轮询 token（TS_CLICK_WAIT=9s）
      4) token 出来才算过；等满 9s 还没出，才换下一个偏移再点一下

    上一版是每 1.75s 就补一下（CDP 一下 + xdotool 一下交替），CF 还没确认完又挨一下，
    很可能把校验打断——run 45~48 全是「Verification failed」。
    """
    global _first_click_shot_done
    deadline = time.time() + timeout
    box = None
    while time.time() < deadline:
        box = _ts_box(sb)
        if box:
            break
        time.sleep(1)
    if not box:
        log("无法定位 Turnstile 控件坐标")
        return False
    posix = os.name != "nt"
    sx = sy = bar = 0
    if posix:
        try:
            geo = run_js(sb, "return [window.screenX||0, window.screenY||0,"
                             "(window.outerHeight||800)-(window.innerHeight||768)].join('|');")
            sx, sy, bar = (int(float(v or 0)) for v in str(geo).split("|"))
            _activate_window()
            _log_x11_geom()
        except Exception as e:  # noqa: BLE001
            log(f"读取窗口偏移失败（xdotool 将不可用）: {e}")
            posix = False
    try:
        cy = int(round(box["y"] + box["h"] / 2.0))
        log(f"Turnstile 控件盒子 x={box['x']} y={box['y']} {box['w']}x{box['h']} "
            f"窗口偏移 sx={sx} sy={sy} bar={bar}")
        for i, dx in enumerate(TS_CLICK_OFFSETS):
            if turnstile_token(sb):
                return True
            vx, vy = int(box["x"]) + dx, cy                  # 视口坐标（CDP 用）
            how = "cdp"
            clicked = cdp_click(sb, vx, vy)
            if not clicked and posix:
                # CDP 点不了才退 xdotool 屏幕坐标
                x, y = vx + sx, vy + sy + bar
                # 不用 --sync（4.60.4 起 X 状态会卡住 → 5s 超时 → 这一轮就白点了）；
                # 直接 mousemove + click，超时放宽。
                subprocess.run(["xdotool", "mousemove", str(x), str(y)],
                               timeout=8, stderr=subprocess.DEVNULL)
                time.sleep(0.15)
                subprocess.run(["xdotool", "click", "1"], timeout=8, stderr=subprocess.DEVNULL)
                how, clicked = "xdotool", True
            if not clicked:
                log(f"dx={dx} 点击失败（cdp 不可用且非 posix）")
                return False
            t0 = time.time()
            log(f"{how} 点击 Turnstile 视口({vx},{vy}) dx={dx}，静等 {TS_CLICK_WAIT:.0f}s 让它确认"
                f"（期间不点、不调任何 JS/WebDriver）")
            time.sleep(TS_CLICK_WAIT)
            if turnstile_token_cdp(sb):
                log(f"Turnstile token 已拿到（dx={dx}，点击后 {time.time() - t0:.1f}s 检查）")
                return True
            log(f"dx={dx} 等了 {TS_CLICK_WAIT:.0f}s 没出 token")
            if i == 0 and not _first_click_shot_done:
                # 第一次点击 + 等满 9s 仍无 token：截一张控件图看它是「还在转圈/原样」还是「已经 failed」
                _first_click_shot_done = True
                _ts_shot(sb, f"after_first_click_{time.strftime('%H%M%S')}")
        log("候选偏移都点过了，还没拿到 token")
        return False
    except Exception as e:  # noqa: BLE001
        log(f"点击 Turnstile 失败: {e}")
        return False


def _ts_shot(sb, name):
    """诊断：把 Turnstile 控件那一小块（盒子 + 8px 边）截图存到 ts_debug/ 并发 TG。

    只截控件区域，不含邮箱/密码输入框，公开仓库里当 artifact 上传也不会泄露账号。
    用来区分两种失败：控件还停在「Verify you are human」（点击没被识别） vs
    控件显示转圈 / 报错 / 空白（CF 在拒这个出口）。
    """
    box = _ts_box(sb)
    if not box:
        log(f"ts_shot[{name}]: 没找到控件盒子，跳过截图")
        return None
    try:
        ensure_connected(sb)
        drv = drv_of(sb)
        clip = {"x": max(0, box["x"] - 8), "y": max(0, box["y"] - 8),
                "width": box["w"] + 16, "height": box["h"] + 16, "scale": 2}
        res = drv.execute_cdp_cmd("Page.captureScreenshot", {"format": "png", "clip": clip})
        png = base64.b64decode(res["data"])
        os.makedirs("ts_debug", exist_ok=True)
        path = f"ts_debug/{name}.png"
        with open(path, "wb") as f:
            f.write(png)
        tok = turnstile_token(sb)
        log(f"ts_shot[{name}]: 已保存 {path} ({len(png)} bytes) 盒子={box} token长度={len(tok)}")
        log(f"ts_diag[{name}]: {str(_ts_diag(sb))[:2600]}")
        tg_send_photo(path, f"Turnstile 控件截图 [{name}] 盒子={box} token长度={len(tok)}")
        # 同一张图再按 base64 分块打进 Actions 日志（只含控件区域，不含账号信息），
        # 这样不用改 workflow / 传 artifact 也能把截图取出来看。
        b64 = base64.b64encode(png).decode("ascii")
        chunk = 800
        total = (len(b64) + chunk - 1) // chunk
        for i in range(total):
            log(f"TS_SHOT_B64[{name}] {i + 1}/{total} {b64[i * chunk:(i + 1) * chunk]}")
        return path
    except Exception as e:  # noqa: BLE001
        log(f"ts_shot[{name}] 失败: {type(e).__name__}: {str(e)[:200]}")
        return None


def solve_turnstile(sb, tag="Turnstile", timeout=90):
    """返回 token 字符串；没拿到返回空串。

    流程（对齐手动操作）：等控件出现 → 在复选框上点一下 → 等 TS_CLICK_WAIT 秒让 CF 确认
    （期间只轮询 token，不再点）→ 没出 token 才换下一个偏移再点。一整轮偏移都没出 token
    就截一张控件图，再从头来一轮，直到 timeout。

    原来还有 gui_click_x_y / uc_gui_click_captcha 两个兜底，已去掉：它们只在整轮失败后
    立刻再补一下点击，正好打断可能还在确认中的校验；run 42~48 里也从没起过作用。
    """
    tok = turnstile_token(sb)
    if tok:
        return tok

    deadline = time.time() + timeout
    next_click = time.time() + 8
    clicks = 0
    shot_after_sweep = False
    slug = "login" if "登录" in tag else "renew"
    while time.time() < deadline:
        tok = turnstile_token(sb)
        if tok:
            log(f"{tag} 已通过，token 长度 {len(tok)}")
            return tok
        if time.time() >= next_click:
            clicks += 1
            next_click = time.time() + 10 + random.uniform(0, 3)
            log(f"第 {clicks} 次尝试点击 {tag}")
            if xdotool_click(sb):
                continue  # 下一轮循环顶部的 turnstile_token 会把 token 取出来
            if not shot_after_sweep:
                # 一整轮候选偏移都点完、等完还没 token：截一张控件当前的样子
                shot_after_sweep = True
                _ts_shot(sb, f"{slug}_after_sweep_{time.strftime('%H%M%S')}")
        time.sleep(1.5)
    log(f"{tag} 超时未通过（控件盒子={_ts_box(sb)}） ts_diag={str(_ts_diag(sb))[:2600]}")
    if not shot_after_sweep:
        _ts_shot(sb, slug + "_timeout")
    return ""


# --------------------------------------------------------------------------- #
# __data.json 解析（SvelteKit devalue 扁平数组）
# --------------------------------------------------------------------------- #
def devalue(data, value, depth=0, memo=None):
    if memo is None:
        memo = {}
    if depth > 12:
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in memo:
            return memo[value]
        if not (0 <= value < len(data)):
            return value
        memo[value] = None  # 防环
        out = devalue(data, data[value], depth + 1, memo)
        memo[value] = out
        return out
    if isinstance(value, dict):
        return {k: devalue(data, v, depth + 1, memo) for k, v in value.items()}
    if isinstance(value, list):
        if value and isinstance(value[0], str):
            tag = value[0]
            if tag == "Date" and len(value) > 1:
                return value[1]
            if tag in ("null", "undefined"):
                return None
            if tag == "BigInt" and len(value) > 1:
                return int(value[1])
            if tag == "Set":
                return [devalue(data, v, depth + 1, memo) for v in value[1:]]
            if tag == "Map":
                out = {}
                for i in range(1, len(value) - 1, 2):
                    out[str(devalue(data, value[i], depth + 1, memo))] = devalue(
                        data, value[i + 1], depth + 1, memo
                    )
                return out
        return [devalue(data, v, depth + 1, memo) for v in value]
    return value


def parse_ts(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        ms = v if v > 1e12 else v * 1000
        return float(ms) / 1000.0
    if isinstance(v, str):
        s = v.replace("Z", "+00:00")
        try:
            from datetime import datetime

            return datetime.fromisoformat(s).timestamp()
        except Exception:  # noqa: BLE001
            try:
                return float(v)
            except Exception:  # noqa: BLE001
                return None
    return None


def read_state(sb):
    """从 /dash/billings 的 SvelteKit 数据里抽订阅状态。未登录返回 None。"""
    res = browser_fetch(sb, BILLINGS_DATA_API, "GET")
    if not res or res.get("status") != 200:
        log(f"读取账单数据失败: {res}")
        return None
    try:
        payload = json.loads(res.get("body") or "{}")
    except Exception as e:  # noqa: BLE001
        log(f"解析 __data.json 失败: {e}")
        return None
    if payload.get("type") == "redirect":
        return None
    best = None
    for node in payload.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") != "data":
            continue
        data = node.get("data") or []
        for el in data:
            if not isinstance(el, dict):
                continue
            keys = set(el.keys())
            if not (keys & {"freeRenewalDueAt", "freeRenewalOpensAt", "accountTier", "subscription", "status"}):
                continue
            resolved = devalue(data, el)
            if not isinstance(resolved, dict):
                continue
            sub = resolved.get("subscription")
            if isinstance(sub, dict):
                merged = dict(resolved)
                merged.update(sub)
                resolved = merged
            # 真正的订阅对象有 freeRenewalDueAt（或 status）；价格表里的 tier 定义只有 accountTier
            if "freeRenewalDueAt" in resolved or "freeRenewalOpensAt" in resolved:
                return resolved
            if resolved.get("status") and resolved.get("accountTier"):
                best = best or resolved
            elif "accountTier" in resolved and best is None:
                best = resolved
    if best is not None and "freeRenewalDueAt" not in best:
        log(f"read_state 警告: 没找到 freeRenewalDueAt，返回的候选 keys={list(best)[:15]}")
    return best


def fmt_ts(ts):
    if not ts:
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts + 8 * 3600)) + " (UTC+8)"


def fmt_left(seconds):
    seconds = max(0, int(seconds))
    h, m = seconds // 3600, seconds % 3600 // 60
    return f"{h}h{m:02d}m"


# --------------------------------------------------------------------------- #
# 登录
# --------------------------------------------------------------------------- #
def dump(sb, tag):
    if not DUMP:
        return
    try:
        os.makedirs("debug", exist_ok=True)
        sb.save_screenshot(f"debug/{tag}.png")
        with open(f"debug/{tag}.html", "w", encoding="utf-8") as f:
            f.write(sb.get_page_source())
        log(f"已保存 debug/{tag}.png / .html")
    except Exception as e:  # noqa: BLE001
        log(f"保存调试文件失败: {e}")


def login(sb):
    """登录；任何一步抛异常（页面打不开、元素等不到）都算这一轮登录失败 → 交给 main 换出口。"""
    try:
        return _login_inner(sb)
    except Exception as e:  # noqa: BLE001
        log(f"login 过程异常: {type(e).__name__}: {str(e)[:200]}")
        dump(sb, "login_exc")
        return False


def _login_inner(sb):
    log(f"打开 {LOGIN_URL}")
    sb.open(LOGIN_URL)
    _apply_tz(sb)          # 时区对齐出口 IP（在 Turnstile 渲染之前设好）
    sb.wait_for_element_visible("#email", timeout=40)
    sb.sleep(1)
    _install_ts_hook(sb)

    # 第一步：填邮箱 → Continue with email
    sb.update_text("#email", EMAIL)
    sb.sleep(0.4)
    sb.click('button[type="submit"]')
    log("已提交邮箱，等待密码表单")

    # 第二步：密码表单（#ea-password）出现，同时会渲染 Turnstile
    try:
        sb.wait_for_element_visible("#ea-password", timeout=30)
    except Exception:  # noqa: BLE001
        log("密码表单未出现，可能在该账号上密码登录被关闭")
        dump(sb, "no_password_form")
        return False
    sb.update_text("#ea-password", PASSWORD)
    sb.sleep(0.5)
    _fp_probe(sb)

    token = solve_turnstile(sb, "登录 Turnstile", timeout=LOGIN_TS_TIMEOUT)
    if not token:
        dump(sb, "login_turnstile_fail")
        return False

    res = browser_fetch(sb, "/api/auth/email", "POST", {
        "action": "login",
        "email": EMAIL,
        "password": PASSWORD,
        "redirect": "/dash/billings",
        "turnstileToken": token,
    })
    log(f"登录接口返回 HTTP {res.get('status')}: {str(res.get('body'))[:200]}")

    if res.get("status") != 200:
        dump(sb, "login_api_fail")
        return False
    try:
        body = json.loads(res.get("body") or "{}")
    except Exception:  # noqa: BLE001
        body = {}
    if body.get("twoFactor"):
        log("账号开启了 2FA，无法自动登录（请在后台关闭 2FA 再跑）")
        dump(sb, "login_2fa")
        return False

    # 用数据接口确认登录态，不再靠 URL 里有没有 /login
    sb.open(BILLINGS_PAGE)
    sb.sleep(2)
    if "/login" in (sb.get_current_url() or ""):
        log(f"跳回登录页，登录失败: {sb.get_current_url()}")
        dump(sb, "login_verify_fail")
        return False
    if read_state(sb) is None:
        log("进入账单页但拿不到订阅数据")
        dump(sb, "login_no_data")
        return False
    log("登录成功")
    return True


# --------------------------------------------------------------------------- #
# 续期
# --------------------------------------------------------------------------- #
def do_renew(sb, state):
    old_due = parse_ts(state.get("freeRenewalDueAt"))

    info = run_js(sb, CLICK_RENEW_JS)
    log(f"续期按钮点击结果: clicked={info.get('clicked')} 按钮={info.get('texts')}")
    if not info.get("clicked"):
        return False, "", "页面上没有可点击的 Renew free plan 按钮"

    # 等弹窗
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if run_js(sb, "return !!document.querySelector('#renew-dialog')"):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    else:
        return False, "", "续期弹窗 20s 内没出现"

    token = solve_turnstile(sb, "续期 Turnstile", timeout=120)
    if not token:
        dump(sb, "renew_turnstile_fail")
        return False, "", "续期弹窗里的 Turnstile 没通过"

    # 直接打接口，拿明确的 HTTP 状态 + JSON 错误码
    res = browser_fetch(sb, "/api/billing/renew-free", "POST", {"turnstileToken": token})
    log(f"续期接口返回 HTTP {res.get('status')}: {str(res.get('body'))[:300]}")

    if res.get("status") == 200:
        return True, str(res.get("body"))[:200], ""

    err = str(res.get("body"))[:300]
    # 兜底：如果接口报错但弹窗按钮还可点，走一次 UI 点击再验状态
    try:
        click = run_js(sb, CLICK_CONFIRM_JS)
        log(f"兜底点击确认按钮: {click}")
    except Exception as e:  # noqa: BLE001
        log(f"兜底点击异常: {e}")
    time.sleep(4)
    fresh = read_state(sb)
    new_due = parse_ts((fresh or {}).get("freeRenewalDueAt"))
    if fresh and new_due and old_due and new_due > old_due:
        return True, "UI 兜底点击后到期时间已推进", ""
    dump(sb, "renew_api_fail")
    return False, "", f"HTTP {res.get('status')} {err}"


# --------------------------------------------------------------------------- #
# 调度状态（写 state 分支）—— 让 workflow 门禁知道下次什么时候才真登录
# --------------------------------------------------------------------------- #
def save_schedule(result, next_attempt_at, opens=None, due=None, tier=None, status=None,
                  fail_count=0):
    """把调度状态写到 state 分支。失败只记日志，不影响本次续期结果。"""
    if sched is None:
        log("schedule.py 不可用，跳过状态写入")
        return False
    payload = {
        "next_attempt_at": int(next_attempt_at),
        "result": result,
        "fail_count": int(fail_count),
        "updated_at": int(time.time()),
    }
    if opens:
        payload["opens_at"] = int(opens)
    if due:
        payload["due_at"] = int(due)
    if tier:
        payload["tier"] = str(tier)
    if status:
        payload["status"] = str(status)
    try:
        return sched.write_state(payload)
    except Exception as e:  # noqa: BLE001
        log(f"写 state 分支失败: {type(e).__name__}: {str(e)[:200]}")
        return False


def retry_delay(fail_count):
    """失败退避：30min → 1h → 2h → 4h → 6h（封顶）。"""
    delay = RETRY_BASE * (2 ** max(0, fail_count - 1))
    return min(delay, RETRY_MAX)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
class LoginFailed(Exception):
    """本轮登录没成（Turnstile 没过等）：跳出 with SB 块，交给 main 决定换出口重试。"""


def run_attempt(sb_kwargs, prev_fail):
    """开一次浏览器走完整流程：登录 → 读状态 → 续期/等待 → 写 state。"""
    with SB(**sb_kwargs) as sb:
        if not login(sb):
            raise LoginFailed()

        state = read_state(sb)
        if not state:
            fc = prev_fail + 1
            delay = retry_delay(fc)
            log(f"读取订阅状态失败，{delay // 60} 分钟后重试 (fail_count={fc})")
            save_schedule("read_state_failed", time.time() + delay, fail_count=fc)
            notify("读取订阅状态失败")
            return

        tier = state.get("accountTier")
        status = state.get("status")
        due = parse_ts(state.get("freeRenewalDueAt"))
        opens = parse_ts(state.get("freeRenewalOpensAt"))
        now = time.time()

        log(f"tier={tier} status={status} due={fmt_ts(due)} opens={fmt_ts(opens)}")
        if tier != "free":
            log("非免费套餐，跳过；12 小时后再看")
            save_schedule("not_free", now + 12 * 3600, opens=opens, due=due,
                          tier=tier, status=status, fail_count=0)
            notify("非免费套餐，跳过", extra=f"当前套餐: {tier}", expiry=fmt_ts(due))
            return
        if due and due < now:
            log("到期时间已过，处于宽限期/已暂停，尝试续期复原")

        if opens and now < opens:
            # 正常不会走到这里（门禁已拦），只有手动 dispatch 或服务端改了 opens 才进来
            left = fmt_left(opens - now)
            log(f"未到可续期时间，还剩 {left}；把下次尝试推后到 opens+60s")
            save_schedule("waiting", opens + 60, opens=opens, due=due,
                          tier=tier, status=status, fail_count=0)
            notify("未到续期时间", extra=f"可续期时间: {left} 后", expiry=fmt_ts(due))
            return

        ok, detail, err = do_renew(sb, state)

        fresh = read_state(sb)
        new_due = parse_ts((fresh or {}).get("freeRenewalDueAt"))
        new_opens = parse_ts((fresh or {}).get("freeRenewalOpensAt"))
        if new_due and due and new_due > due:
            log(f"续期成功: {fmt_ts(due)} -> {fmt_ts(new_due)}")
            # 下次尝试 = 新一轮的 opens（+60s 余量），期间 workflow 只是空跑门禁
            if new_opens:
                next_at = new_opens + 60
            else:
                next_at = new_due - 3 * 86400 + 60  # 兜底：due 前 3 天 = opens
            save_schedule("renewed", next_at, opens=new_opens, due=new_due,
                          tier=tier, status=status, fail_count=0)
            extra = f"到期时间已推进到 {fmt_ts(new_due)}"
            if new_opens:
                extra += f"\n下次可续期: {fmt_ts(new_opens)}"
            notify("续期成功", extra=extra, expiry=fmt_ts(new_due))
            return

        fc = prev_fail + 1
        delay = retry_delay(fc)
        next_at = now + delay
        # 别退到本次续期窗口之外：最多推到 due（到期前必须再试）
        if due and next_at > due:
            next_at = due
        log(f"续期未生效: ok={ok} detail={detail} err={err}；{int((next_at - now) // 60)} 分钟后再试 "
            f"(fail_count={fc})")
        dump(sb, "renew_failed")
        save_schedule("failed", next_at, opens=opens, due=due, tier=tier, status=status,
                      fail_count=fc)
        notify("续期失败", extra=str(detail)[:200] if detail else "", error=err or "到期时间未变化",
               expiry=fmt_ts(due))


def main():
    log("=" * 60)
    log(f"Bot-hosting 自动续期 (email={masked_email()})")

    prev = {}
    if sched is not None:
        try:
            prev = sched.read_state() or {}
        except Exception:  # noqa: BLE001
            prev = {}
    prev_fail = int(prev.get("fail_count") or 0) if isinstance(prev, dict) else 0

    # chromium_arg: runner 上没有 GPU，Chrome 137+ 默认不给软件 WebGL 兜底 → 指纹里 WebGL
    # 直接是 "none"（run 50 实测），这对 CF 的 Turnstile 是个很明显的机器特征。
    # --enable-unsafe-swiftshader 让 WebGL 走 SwiftShader 软件渲染，至少不是「没有 WebGL」。
    sb_kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US",
                 "chromium_arg": "--enable-unsafe-swiftshader"}
    if IS_PROXY:
        sb_kwargs["proxy"] = PROXY_SERVER
        log(f"使用代理 {PROXY_SERVER}")
    else:
        log("未使用代理，直连")

    # 登录 Turnstile 点不出 token 时：换一个出口节点重开浏览器再登。
    # 第 1 轮用 urltest 的 auto；一轮不过 → rotate_exit() 切到另一个节点 → 再来一轮。
    tried = set()
    if IS_PROXY:
        pick = clash_now()
        auto = auto_now()
        log(f"Clash API pick={pick or '?'} auto={auto or '?'}")
        if pick and pick != "auto":
            tried.add(pick)
        if auto:
            tried.add(auto)   # auto 刚选的这个节点多半就是被 CF 盯上的那个，别又切回去

    last_error = ""
    for rnd in range(1, TURNSTILE_ROTATE_ROUNDS + 1):
        if IS_PROXY:
            log(f"—— 第 {rnd}/{TURNSTILE_ROTATE_ROUNDS} 轮，出口 pick={clash_now() or '?'} auto={auto_now() or '?'}")
        try:
            run_attempt(sb_kwargs, prev_fail)
            if IS_PROXY and rnd > 1:
                clash_pick("auto")   # 换过节点才需要切回自动
            return
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, LoginFailed):
                log(f"本轮异常: {type(e).__name__}: {str(e)[:200]}")
            last_error = "见 Actions 日志"
            if rnd >= TURNSTILE_ROTATE_ROUNDS:
                break
            log(f"登录失败（第 {rnd}/{TURNSTILE_ROTATE_ROUNDS} 轮）。准备换出口再试…")
            new_tag = pick_preferred(tried) or rotate_exit(tried)
            if not new_tag:
                log("换不到别的节点，放弃换出口")
                break

    if IS_PROXY and tried:
        clash_pick("auto")

    # 代理节点全被 Turnstile 拒了（"Verification failed"）时，最后再试一次直连：
    # 不走 sing-box，用 runner 自己的出口 IP。过了就照常续期，过不了就算了。
    if IS_PROXY:
        log("代理节点都没过 Turnstile，最后试一次直连（不走代理）…")
        try:
            run_attempt({"uc": True, "headless": HEADLESS, "locale_code": "en-US",
                         "chromium_arg": "--enable-unsafe-swiftshader"}, prev_fail)
            return
        except Exception as e:  # noqa: BLE001
            log(f"直连也没过 Turnstile: {type(e).__name__}: {str(e)[:160]}")

    fc = prev_fail + 1
    delay = retry_delay(fc)
    log(f"登录失败，{delay // 60} 分钟后重试 (fail_count={fc})")
    save_schedule("login_failed", time.time() + delay, fail_count=fc)
    notify("登录失败", error=last_error)


if __name__ == "__main__":
    main()
