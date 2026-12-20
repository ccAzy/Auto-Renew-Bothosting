#!/usr/bin/env python3
"""把代理订阅（或单个节点链接）转成 sing-box 配置（urltest 自动选优）。

用法:
  python3 sub_to_singbox.py <NODE_LINK_OR_SUB_URL> <out.json>

支持输入:
  - http(s):// 订阅链接 → 自动识别: base64 节点列表 / 明文节点列表 / Clash YAML(proxies:)
  - 单个节点链接: vless:// vmess:// trojan:// hysteria2:// tuic:// anytls:// socks5://

输出: sing-box config JSON；outbounds = 全部节点 + urltest(tag=auto) + selector(tag=pick)，
      route.final = pick（默认选 auto，sing-box 会按延迟最低自动选一个可用节点；
      需要换节点时 app.py 通过 Clash API 把 pick 切到某个具体节点）。
"""
import base64
import json
import sys
import urllib.parse
import urllib.request


def b64decode(s: str) -> bytes:
    s = s.strip()
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s, validate=False)


def parse_qs(q: str) -> dict:
    out = {}
    for part in q.split("&"):
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = part, ""
        out[urllib.parse.unquote(k)] = urllib.parse.unquote(v)
    return out


def host_port(netloc: str):
    # 支持 [ipv6]:port 和 host:port
    if netloc.startswith("["):
        h, _, rest = netloc[1:].partition("]")
        p = rest.lstrip(":")
        return h, int(p) if p else 443
    if ":" in netloc:
        h, p = netloc.rsplit(":", 1)
        try:
            return h, int(p)
        except ValueError:
            return netloc, 443
    return netloc, 443


def tls_obj(security: str, sni: str, fp: str, pbk: str, sid: str, insecure: bool, alpn: str):
    tls = {}
    if security in ("tls", "reality"):
        tls["enabled"] = True
        if sni:
            tls["server_name"] = sni
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        if security == "reality" and pbk:
            tls["reality"] = {"enabled": True, "public_key": pbk, "short_id": sid or ""}
        if insecure:
            tls["insecure"] = True
        if alpn:
            tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
    return tls or None


def transport_obj(ttype: str, path: str, host: str, service_name: str):
    if ttype == "ws":
        t = {"type": "ws", "path": path or "/"}
        if host:
            t["headers"] = {"Host": host}
        return t
    if ttype == "grpc":
        return {"type": "grpc", "service_name": service_name or ""}
    if ttype in ("http", "h2"):
        t = {"type": "http", "path": path or "/"}
        if host:
            t["host"] = [host]
        return t
    if ttype in ("httpupgrade",):
        t = {"type": "httpupgrade", "path": path or "/"}
        if host:
            t["host"] = host
        return t
    return None


def parse_vless(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    uuid = urllib.parse.unquote(u.username or "")
    host, port = u.hostname, u.port or 443
    q = parse_qs(u.query)
    sec = q.get("security", "none")
    sni = q.get("sni") or q.get("serverName") or ""
    fp = q.get("fp", "chrome")
    insecure = q.get("insecure", "") in ("1", "true") or q.get("allowInsecure", "") in ("1", "true")
    ob = {
        "type": "vless",
        "tag": tag,
        "server": host,
        "server_port": int(port),
        "uuid": uuid,
    }
    if q.get("flow"):
        ob["flow"] = q["flow"]
    tls = tls_obj(sec, sni, fp, q.get("pbk", ""), q.get("sid", ""), insecure, q.get("alpn", ""))
    if tls:
        ob["tls"] = tls
    tp = transport_obj(q.get("type", "tcp"), q.get("path", ""), q.get("host", ""), q.get("serviceName", ""))
    if tp:
        ob["transport"] = tp
    return ob


def parse_trojan(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    pwd = urllib.parse.unquote(u.username or "")
    host, port = u.hostname, u.port or 443
    q = parse_qs(u.query)
    ob = {"type": "trojan", "tag": tag, "server": host, "server_port": int(port), "password": pwd}
    tls = tls_obj("tls", q.get("sni", "") or host, q.get("fp", "chrome"), "", "",
                  q.get("insecure", "") in ("1", "true") or q.get("allowInsecure", "") in ("1", "true"),
                  q.get("alpn", ""))
    if tls:
        ob["tls"] = tls
    tp = transport_obj(q.get("type", "tcp"), q.get("path", ""), q.get("host", ""), q.get("serviceName", ""))
    if tp:
        ob["transport"] = tp
    return ob


def parse_vmess(uri: str, tag: str):
    body = uri[len("vmess://"):].split("#", 1)[0]
    try:
        j = json.loads(b64decode(body).decode("utf-8", "replace"))
    except Exception:
        return None
    host = j.get("add") or ""
    port = int(j.get("port") or 443)
    ob = {"type": "vmess", "tag": tag, "server": host, "server_port": port, "uuid": j.get("id", ""),
          "security": j.get("scy") or "auto", "alter_id": int(j.get("aid") or 0)}
    tls_on = str(j.get("tls") or "").lower() == "tls"
    if tls_on:
        sni = j.get("sni") or host
        tls = {"enabled": True, "server_name": sni}
        if j.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": j["fp"]}
        ob["tls"] = tls
    net = (j.get("net") or "tcp").lower()
    hosthdr = j.get("host") or ""
    path = j.get("path") or "/"
    tp = transport_obj(net, path, hosthdr, j.get("serviceName") or "")
    if tp:
        ob["transport"] = tp
    return ob


def parse_hysteria2(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    auth = urllib.parse.unquote(u.username or "")
    host, port = u.hostname, u.port or 443
    q = parse_qs(u.query)
    ob = {"type": "hysteria2", "tag": tag, "server": host, "server_port": int(port), "password": auth}
    if q.get("obfs"):
        ob["obfs"] = {"type": q["obfs"], "password": q.get("obfs-password", "")}
    tls = {"enabled": True, "server_name": q.get("sni", "") or host}
    if q.get("insecure", "") in ("1", "true") or q.get("allowInsecure", "") in ("1", "true"):
        tls["insecure"] = True
    ob["tls"] = tls
    return ob


def parse_tuic(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    user = urllib.parse.unquote(u.username or "")
    pwd = urllib.parse.unquote(u.password or "")
    host, port = u.hostname, u.port or 443
    q = parse_qs(u.query)
    ob = {"type": "tuic", "tag": tag, "server": host, "server_port": int(port), "uuid": user, "password": pwd}
    ob["congestion_control"] = q.get("congestion_control", "bbr")
    tls = {"enabled": True, "server_name": q.get("sni", "") or host}
    if q.get("alpn"):
        tls["alpn"] = [a.strip() for a in q["alpn"].split(",") if a.strip()]
    if q.get("insecure", "") in ("1", "true") or q.get("allowInsecure", "") in ("1", "true"):
        tls["insecure"] = True
    ob["tls"] = tls
    return ob


def parse_anytls(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    pwd = urllib.parse.unquote(u.username or "")
    host, port = u.hostname, u.port or 443
    q = parse_qs(u.query)
    ob = {"type": "anytls", "tag": tag, "server": host, "server_port": int(port), "password": pwd}
    tls = {"enabled": True, "server_name": q.get("sni", "") or host}
    if q.get("insecure", "") in ("1", "true") or q.get("allowInsecure", "") in ("1", "true"):
        tls["insecure"] = True
    ob["tls"] = tls
    return ob


def parse_socks(uri: str, tag: str):
    u = urllib.parse.urlsplit(uri)
    host, port = u.hostname, u.port or 1080
    ob = {"type": "socks", "tag": tag, "server": host, "server_port": int(port), "version": "5"}
    if u.username:
        ob["username"] = urllib.parse.unquote(u.username)
    if u.password:
        ob["password"] = urllib.parse.unquote(u.password)
    return ob


def parse_uri(uri: str, tag: str):
    uri = uri.strip()
    low = uri.lower()
    try:
        if low.startswith("vless://"):
            return parse_vless(uri, tag)
        if low.startswith("trojan://"):
            return parse_trojan(uri, tag)
        if low.startswith("vmess://"):
            return parse_vmess(uri, tag)
        if low.startswith("hysteria2://") or low.startswith("hy2://"):
            return parse_hysteria2(uri, tag)
        if low.startswith("tuic://"):
            return parse_tuic(uri, tag)
        if low.startswith("anytls://"):
            return parse_anytls(uri, tag)
        if low.startswith("socks5://") or low.startswith("socks://"):
            return parse_socks(uri, tag)
    except Exception:
        return None
    return None


def clash_proxy_to_outbound(p: dict, tag: str):
    """Clash 风格 proxy dict → sing-box outbound（常见字段）。"""
    t = str(p.get("type", "")).lower()
    server = p.get("server")
    port = int(p.get("port", 0))
    if not server or not port:
        return None
    if t == "vless":
        ob = {"type": "vless", "tag": tag, "server": server, "server_port": port, "uuid": p.get("uuid", "")}
        if p.get("flow"):
            ob["flow"] = p["flow"]
        if p.get("tls") or p.get("reality-opts"):
            tls = {"enabled": True, "server_name": p.get("servername") or p.get("sni") or server}
            if p.get("client-fingerprint"):
                tls["utls"] = {"enabled": True, "fingerprint": p["client-fingerprint"]}
            ro = p.get("reality-opts") or {}
            if ro.get("public-key"):
                tls["reality"] = {"enabled": True, "public_key": ro["public-key"], "short_id": ro.get("short-id", "")}
            if p.get("skip-cert-verify"):
                tls["insecure"] = True
            ob["tls"] = tls
        net = str(p.get("network", "")).lower()
        if net == "ws":
            w = p.get("ws-opts") or {}
            tp = {"type": "ws", "path": w.get("path", "/")}
            if w.get("headers", {}).get("Host"):
                tp["headers"] = {"Host": w["headers"]["Host"]}
            ob["transport"] = tp
        elif net == "grpc":
            g = p.get("grpc-opts") or {}
            ob["transport"] = {"type": "grpc", "service_name": g.get("grpc-service-name", "")}
        return ob
    if t == "vmess":
        ob = {"type": "vmess", "tag": tag, "server": server, "server_port": port,
              "uuid": p.get("uuid", ""), "security": p.get("cipher") or "auto",
              "alter_id": int(p.get("alterId") or p.get("alterid") or 0)}
        if p.get("tls"):
            tls = {"enabled": True, "server_name": p.get("servername") or p.get("sni") or server}
            if p.get("client-fingerprint"):
                tls["utls"] = {"enabled": True, "fingerprint": p["client-fingerprint"]}
            if p.get("skip-cert-verify"):
                tls["insecure"] = True
            ob["tls"] = tls
        net = str(p.get("network", "")).lower()
        if net == "ws":
            w = p.get("ws-opts") or {}
            tp = {"type": "ws", "path": w.get("path", "/")}
            if w.get("headers", {}).get("Host"):
                tp["headers"] = {"Host": w["headers"]["Host"]}
            ob["transport"] = tp
        elif net == "grpc":
            g = p.get("grpc-opts") or {}
            ob["transport"] = {"type": "grpc", "service_name": g.get("grpc-service-name", "")}
        return ob
    if t == "trojan":
        ob = {"type": "trojan", "tag": tag, "server": server, "server_port": port, "password": p.get("password", "")}
        tls = {"enabled": True, "server_name": p.get("sni") or server}
        if p.get("client-fingerprint"):
            tls["utls"] = {"enabled": True, "fingerprint": p["client-fingerprint"]}
        if p.get("skip-cert-verify"):
            tls["insecure"] = True
        ob["tls"] = tls
        return ob
    if t == "hysteria2":
        ob = {"type": "hysteria2", "tag": tag, "server": server, "server_port": port,
              "password": p.get("password", "")}
        tls = {"enabled": True, "server_name": p.get("sni") or server}
        if p.get("skip-cert-verify"):
            tls["insecure"] = True
        ob["tls"] = tls
        return ob
    if t == "tuic":
        ob = {"type": "tuic", "tag": tag, "server": server, "server_port": port,
              "uuid": p.get("uuid", ""), "password": p.get("password", ""),
              "congestion_control": "bbr",
              "tls": {"enabled": True, "server_name": p.get("sni") or server}}
        return ob
    if t == "anytls":
        ob = {"type": "anytls", "tag": tag, "server": server, "server_port": port,
              "password": p.get("password", ""),
              "tls": {"enabled": True, "server_name": p.get("sni") or server}}
        return ob
    if t in ("socks5", "socks"):
        ob = {"type": "socks", "tag": tag, "server": server, "server_port": port, "version": "5"}
        if p.get("username"):
            ob["username"] = p["username"]
        if p.get("password"):
            ob["password"] = p["password"]
        return ob
    return None


def decode_subscription(body: bytes):
    """订阅正文 → outbounds 列表。先试 Clash YAML，再试 base64 节点串，再试明文。"""
    text = body.decode("utf-8", "replace")
    outs = []

    # 1) Clash YAML (proxies:)
    if "proxies:" in text and ("type:" in text or "server:" in text):
        try:
            import yaml  # PyYAML；runner 上 pip 装 seleniumbase 时会带上
            data = yaml.safe_load(text)
            if isinstance(data, dict) and isinstance(data.get("proxies"), list):
                for i, p in enumerate(data["proxies"]):
                    if not isinstance(p, dict):
                        continue
                    ob = clash_proxy_to_outbound(p, f"n{i}")
                    if ob:
                        outs.append(ob)
                if outs:
                    return outs
        except Exception:
            pass

    # 2) base64 包着的节点列表
    lines = []
    try:
        dec = b64decode(text).decode("utf-8", "replace")
        if "://" in dec:
            lines = dec.splitlines()
    except Exception:
        pass
    if not lines:
        lines = text.splitlines()

    for i, line in enumerate(lines):
        line = line.strip()
        if not line or "://" not in line:
            continue
        ob = parse_uri(line, f"n{i}")
        if ob:
            outs.append(ob)
    return outs


def fetch(url: str, ua: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def main():
    if len(sys.argv) < 3:
        print("usage: sub_to_singbox.py <link_or_sub_url> <out.json>", file=sys.stderr)
        sys.exit(2)
    src, out_path = sys.argv[1], sys.argv[2]

    outs = []
    if src.lower().startswith(("http://", "https://")):
        # 订阅链接：先默认 UA 拉；若解析不出节点，再试 Clash UA（有些机场按 UA 返回不同格式）
        body = b""
        for ua in ("clash-verge/v2.0.0", "v2rayN/7.0", "Mozilla/5.0"):
            try:
                body = fetch(src, ua)
            except Exception:
                continue
            outs = decode_subscription(body)
            if outs:
                break
        if not outs:
            print(f"[sub] 订阅里没解析出可用节点 (body {len(body)} bytes)", file=sys.stderr)
            sys.exit(3)
    else:
        ob = parse_uri(src, "n0")
        if ob:
            outs = [ob]
    if not outs:
        print("[sub] 没有可用节点", file=sys.stderr)
        sys.exit(3)

    tags = [o["tag"] for o in outs]
    urltest = {
        "type": "urltest",
        "tag": "auto",
        "outbounds": tags,
        # 直接测目标站：能访问 Cloudflare 的节点不一定能访问 bot-hosting
        # （实测 cp.cloudflare.com 204 的节点对 bot-hosting 返回 503；
        #  用 bot-hosting.net/login 做测速会挑出真正能到目标站的节点）
        "url": "https://bot-hosting.net/login",
        "interval": "30s",
        "tolerance": 100,
    }
    # selector：默认 auto（urltest 自动选优）；app.py 遇到 Turnstile 不放行时，
    # 通过 Clash API 把 pick 切到某一个具体节点（换出口 IP 再试），其余时刻保持 auto。
    selector = {
        "type": "selector",
        "tag": "pick",
        "outbounds": ["auto"] + tags,
        "default": "auto",
    }
    cfg = {
        "log": {"level": "warn"},
        "inbounds": [
            {"type": "socks", "tag": "socks-in", "listen": "127.0.0.1", "listen_port": 1080},
            {"type": "http", "tag": "http-in", "listen": "127.0.0.1", "listen_port": 1081},
        ],
        "outbounds": outs + [urltest, selector],
        "route": {"final": "pick"},
        # Clash API：给 app.py 用来切节点 / 查当前节点（只监听本机，runner 内使用）
        "experimental": {"clash_api": {"external_controller": "127.0.0.1:9090"}},
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    print(f"[sub] 写入 {out_path}: {len(outs)} 个节点，urltest 自动选优")


if __name__ == "__main__":
    main()
