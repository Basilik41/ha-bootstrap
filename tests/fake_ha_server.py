#!/usr/bin/env python3
"""Faux Home Assistant OS 2026.11 (HTTP + WebSocket, Python standard) pour jouer les profils de ha-bootstrap.

Reproduit, d'après les API réelles déjà vérifiées par le banc complet (tests/run_e2e.py), ce que le script utilise :
accueil (onboarding), connexion (login_flow, /auth/token), comptes (config/auth/*, auth_provider homeassistant,
person), réglages (get_config, config/core/update, http/config*), intégrations (manifest/get, config entries et leurs
assistants : marketplace, ha_mcp_tools, vigie), Marketplace (info, warning/accept, github/connect, repositories/*,
repository/install), Supervisor (supervisor/api : store, apps, ingress) et l'ingress du File editor (api/save,
api/exec_command : le programme envoyé tourne pour de vrai, chemins /homeassistant → dossier de config du banc).
Un redémarrage coupe les WebSocket, rend /api/ indisponible un instant, puis charge les intégrations posées.

Usage : python3 fake_ha_server.py <port> <dossier de config> <url du faux Cloudflare>
Pilotage (sans authentification) : GET /test/state, POST /test/set {…}, POST /test/password {username, password}.
Variables : HAB_FAKE_RATE_LIMIT=1 (Marketplace anonyme limitée par GitHub), HAB_FAKE_CA (certificat de confiance
pour les programmes lancés dans le File editor), HAB_FAKE_VIGIE_TOKEN (jeton accepté par l'intégration vigie).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.RLock()
CFG = ""
CLOUD = ""
TMP = ""
VERSION = "2026.11.1"


def new_id() -> str:
    return secrets.token_hex(16)


def hpw(p: str) -> str:
    return hashlib.sha256(("sel:" + p).encode()).hexdigest()


S: dict = {}


def fresh_state() -> dict:
    return {
        "onboarding": {"user": False, "core_config": False, "analytics": False, "integration": False},
        "users": {}, "persons": [],
        "config": {"location_name": "Home", "latitude": 52.3731, "longitude": 4.8922, "country": None,
                   "currency": "EUR", "time_zone": "UTC", "language": "en", "unit_system": "metric",
                   "external_url": None, "internal_url": None},
        "codes": {}, "access": {}, "refresh": {}, "login_flows": {},
        "entries": [{"entry_id": new_id(), "domain": "marketplace", "title": "Marketplace", "source": "system",
                     "data": {}, "options": {}}],
        "flows": {}, "options_flows": {},
        "loaded": ["marketplace"],
        "market": {"accepted": [], "github": False, "rate_limited": bool(os.environ.get("HAB_FAKE_RATE_LIMIT")),
                   "repos": [{"id": "9001", "full_name": "homeassistant-ai/ha-mcp", "category": "integration",
                              "installed": False},
                             {"id": "1001", "full_name": "custom-components/remote_homeassistant",
                              "category": "integration", "installed": False}],
                   "github_authorize": False},
        "http": {"stable": {"server_port": 8123}, "pending": None},
        "sup": {"repos": ["core"], "addons": {}, "sessions": []},
        "restarts": 0, "down": False, "calls": [],
    }


# ───────────────────────────── utilitaires ─────────────────────────────

def user_by_token(token: str | None):
    if not token:
        return None, None
    rid = S["access"].get(token)
    if not rid or rid not in S["refresh"]:
        return None, None
    return S["users"].get(S["refresh"][rid]["user_id"]), rid


def public_user(u: dict) -> dict:
    return {"id": u["id"], "username": u.get("username"), "name": u["name"], "is_owner": u["is_owner"],
            "is_active": u["is_active"], "local_only": u["local_only"], "system_generated": u["system_generated"],
            "group_ids": list(u["group_ids"]),
            "credentials": [{"type": "homeassistant"}] if u.get("username") else []}


def issue_tokens(uid: str, client_id: str) -> dict:
    rid = new_id()
    S["refresh"][rid] = {"id": rid, "user_id": uid, "client_id": client_id, "type": "normal",
                         "token": secrets.token_hex(32), "client_name": None}
    acc = "acc_" + secrets.token_hex(24)
    S["access"][acc] = rid
    return {"access_token": acc, "refresh_token": S["refresh"][rid]["token"], "expires_in": 1800,
            "token_type": "Bearer"}


def entry_public(e: dict) -> dict:
    return {"entry_id": e["entry_id"], "domain": e["domain"], "title": e["title"], "source": e["source"],
            "state": "loaded", "disabled_by": None}


# ───────────────────────────── redémarrage ─────────────────────────────

WS_CONNS: list = []


def restart():
    with LOCK:
        S["down"] = True
        S["restarts"] += 1
        conns = list(WS_CONNS)
    for c in conns:
        try:
            c.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def up():
        time.sleep(1.2)
        with LOCK:
            cc = os.path.join(CFG, "custom_components")
            for d in sorted(os.listdir(cc)) if os.path.isdir(cc) else []:
                if os.path.exists(os.path.join(cc, d, "manifest.json")) and d not in S["loaded"]:
                    S["loaded"].append(d)
            S["down"] = False
    threading.Thread(target=up, daemon=True).start()


# ───────────────────────────── Supervisor ─────────────────────────────

REPOS = {
    "core": {"configurator": "File editor"},
    "https://github.com/homeassistant-apps/repository": {"cloudflared": "Cloudflared"},
    "https://github.com/brenner-tobias/ha-addons": {"cloudflared": "Cloudflared"},
}


def repo_slug(url: str) -> str:
    return "core" if url == "core" else hashlib.sha1(url.lower().encode()).hexdigest()[:8]


def catalog():
    out = {}
    for url in S["sup"]["repos"]:
        rs = repo_slug(url)
        for base, name in REPOS[url].items():
            out[f"{rs}_{base}"] = {"name": name, "repository": rs, "base": base}
    return out


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def supervisor(method: str, endpoint: str, data: dict):
    sup, cat = S["sup"], catalog()
    if endpoint == "/ingress/session":
        sess = secrets.token_hex(16)
        sup["sessions"].append(sess)
        return {"session": sess}
    if endpoint == "/supervisor/info":
        return {"version": "2026.11.2", "version_latest": "2026.11.2", "update_available": False}
    if endpoint == "/supervisor/ping":
        return {}
    if endpoint in ("/core/info", "/os/info"):
        return {"version": "16.3", "version_latest": "16.3", "update_available": False}
    if endpoint == "/store" and method == "GET":
        return {"addons": [{"slug": s, "name": a["name"], "repository": a["repository"], "installed": s in sup["addons"]}
                           for s, a in cat.items()],
                "repositories": [{"slug": repo_slug(u), "source": u, "url": u} for u in sup["repos"]]}
    if endpoint == "/store/repositories" and method == "POST":
        url = data["repository"]
        if url in sup["repos"]:
            raise ApiError("unknown_error", f"Can't add {url}, already exists")
        if url not in REPOS:
            raise ApiError("unknown_error", f"{url} is not a valid app repository")
        sup["repos"].append(url)
        return {}
    parts = endpoint.strip("/").split("/")
    if parts[0] == "store":
        parts = parts[1:]
    if len(parts) != 3 or parts[0] != "addons":
        raise ApiError("unknown_error", f"endpoint simulé inconnu : {method} {endpoint}")
    slug, action = parts[1], parts[2]
    if slug not in cat:
        raise ApiError("unknown_error", f"App {slug} does not exist in the store")
    ad, base = sup["addons"], cat[slug]["base"]
    if action == "install":
        ad[slug] = {"version": "1.0.0", "state": "stopped", "options": {}, "boot": "manual", "watchdog": False}
        return {"job_id": "job1"}
    if action == "info":
        if slug not in ad:
            return {"slug": slug, "name": cat[slug]["name"], "version": None, "state": "unknown", "options": {}}
        info = dict(ad[slug], slug=slug, name=cat[slug]["name"])
        if base == "configurator":
            info["ingress_entry"] = f"/api/hassio_ingress/tok_{slug}"
        return info
    if slug not in ad:
        raise ApiError("unknown_error", f"App {slug} is not installed")
    a = ad[slug]
    if action == "options":
        for k in ("options", "boot", "watchdog"):
            if k in data:
                a[k] = data[k]
        return {}
    if action in ("start", "restart"):
        a["state"] = "started"
        if base == "cloudflared" and a["options"].get("tunnel_token"):
            body = json.dumps({"token": a["options"]["tunnel_token"]}).encode()
            req = urllib.request.Request(CLOUD + "/test/tunnel_up", data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10).read()
        return {}
    raise ApiError("unknown_error", f"action simulée inconnue : {action}")


# ───────────────────────────── assistants de configuration ─────────────────────────────

def flow_form(fid, handler, step_id, extra=None):
    d = {"type": "form", "flow_id": fid, "handler": handler, "step_id": step_id, "data_schema": [], "errors": {},
         "description_placeholders": None}
    d.update(extra or {})
    return d


def flow_start(handler: str, context: dict | None = None):
    if handler not in S["loaded"]:
        return 400, {"message": "Invalid handler specified"}
    fid = new_id()
    if handler == "ha_mcp_tools":
        S["flows"][fid] = {"handler": handler, "step": "menu"}
        return 200, {"type": "menu", "flow_id": fid, "handler": handler, "step_id": "user",
                     "menu_options": ["server", "tools"]}
    if handler == "vigie":
        if any(e["domain"] == "vigie" for e in S["entries"]):
            return 200, {"type": "abort", "flow_id": fid, "handler": handler, "reason": "already_configured"}
        S["flows"][fid] = {"handler": handler, "step": "user"}
        return 200, flow_form(fid, handler, "user")
    if handler == "marketplace" and (context or {}).get("source") == "reconfigure":
        S["flows"][fid] = {"handler": handler, "step": "github", "polls": 0}
        return 200, {"flow_id": fid}
    return 400, {"message": f"assistant simulé absent : {handler}"}


def add_entry(domain, title, data=None):
    e = {"entry_id": new_id(), "domain": domain, "title": title, "source": "user", "data": data or {}, "options": {}}
    S["entries"].append(e)
    return e


def flow_step(fid: str, data: dict | None):
    f = S["flows"].get(fid)
    if not f:
        return 404, {"message": "Flow not found"}
    h = f["handler"]
    if h == "marketplace":
        if data is None or f["step"] == "github":
            if S["market"]["github_authorize"]:
                f["step"] = "done"
                return 200, {"type": "progress_done", "flow_id": fid, "handler": h, "step_id": "github"}
            return 200, {"type": "progress", "flow_id": fid, "handler": h, "step_id": "github",
                         "description_placeholders": {"code": "WXYZ-9876", "url": "https://github.com/login/device"}}
        S["market"]["github"] = True
        del S["flows"][fid]
        return 200, {"type": "abort", "flow_id": fid, "handler": h, "reason": "reconfigure_successful"}
    if data is None:
        return 200, flow_form(fid, h, f["step"])
    if h == "ha_mcp_tools":
        if f["step"] == "menu":
            f["step"] = data.get("next_step_id")
            if f["step"] == "tools" and any(e["title"] == "HA-MCP File & YAML Tools" for e in S["entries"]):
                del S["flows"][fid]
                return 200, {"type": "abort", "flow_id": fid, "handler": h, "reason": "already_configured"}
            return 200, flow_form(fid, h, f["step"])
        if f["step"] == "server":
            u = next((x for x in S["users"].values() if x.get("username") == data.get("admin_username")), None)
            if not u or u["pw"] != hpw(data.get("admin_password", "")) or "system-admin" not in u["group_ids"]:
                return 200, flow_form(fid, h, "server", {"errors": {"base": "invalid_auth"}})
            del S["flows"][fid]
            e = add_entry(h, "HA-MCP Server", {"admin_username": data["admin_username"],
                                               "webhook": "/api/webhook/mcp_" + secrets.token_hex(12)})
            return 200, {"type": "create_entry", "flow_id": fid, "handler": h, "title": e["title"],
                         "result": entry_public(e)}
        if f["step"] == "tools":
            del S["flows"][fid]
            e = add_entry(h, "HA-MCP File & YAML Tools")
            return 200, {"type": "create_entry", "flow_id": fid, "handler": h, "title": e["title"],
                         "result": entry_public(e)}
    if h == "vigie":
        if data.get("token") != os.environ.get("HAB_FAKE_VIGIE_TOKEN") or not str(data.get("url", "")).startswith(
                "https://"):
            return 200, flow_form(fid, h, "user", {"errors": {"base": "invalid_auth"}})
        del S["flows"][fid]
        e = add_entry("vigie", "Vigie", {"url": data["url"], "verify_ssl": data.get("verify_ssl")})
        return 200, {"type": "create_entry", "flow_id": fid, "handler": h, "title": "Vigie", "result": entry_public(e)}
    return 400, {"message": "étape simulée inconnue"}


# ───────────────────────────── WebSocket : commandes ─────────────────────────────

class WSError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def need_admin(u):
    if "system-admin" not in u["group_ids"]:
        raise WSError("unauthorized", "Unauthorized")


def ws_command(u: dict, rid: str, m: dict):
    t = m["type"]
    S["calls"].append(t)
    if t == "auth/current_user":
        return {"id": u["id"], "name": u["name"], "is_owner": u["is_owner"],
                "is_admin": "system-admin" in u["group_ids"], "credentials": []}
    if t == "get_config":
        c = S["config"]
        return dict(c, version=VERSION, state="RUNNING",
                    unit_system={"temperature": "°C" if c["unit_system"] == "metric" else "°F"})
    if t == "get_services":
        return {}
    if t == "config/core/update":
        need_admin(u)
        for k, v in m.items():
            if k in S["config"]:
                S["config"][k] = v
        return None
    if t == "config/auth/list":
        need_admin(u)
        return [public_user(x) for x in S["users"].values()]
    if t == "config/auth/create":
        need_admin(u)
        nu = {"id": new_id(), "name": m["name"], "username": None, "pw": None, "is_owner": False, "is_active": True,
              "local_only": bool(m.get("local_only")), "system_generated": False,
              "group_ids": list(m.get("group_ids") or ["system-users"])}
        S["users"][nu["id"]] = nu
        return {"user": public_user(nu)}
    if t == "config/auth/update":
        need_admin(u)
        x = S["users"].get(m["user_id"])
        if not x:
            raise WSError("not_found", "User not found")
        for k in ("name", "is_active", "local_only", "group_ids"):
            if k in m:
                x[k] = m[k]
        return {"user": public_user(x)}
    if t == "config/auth/delete":
        need_admin(u)
        S["users"].pop(m["user_id"], None)
        return None
    if t == "config/auth_provider/homeassistant/create":
        need_admin(u)
        if any(x.get("username") == m["username"] for x in S["users"].values()):
            raise WSError("username_exists", "Username already exists")
        x = S["users"][m["user_id"]]
        x["username"], x["pw"] = m["username"], hpw(m["password"])
        return None
    if t == "config/auth_provider/homeassistant/admin_change_password":
        if not u["is_owner"]:
            raise WSError("unauthorized", "Only owner")
        x = S["users"].get(m["user_id"])
        if not x or not x.get("username"):
            raise WSError("credentials_not_found", "Credentials not found")
        x["pw"] = hpw(m["password"])
        return None
    if t == "person/list":
        return {"storage": list(S["persons"]), "config": []}
    if t == "person/create":
        need_admin(u)
        p = {"id": new_id(), "name": m["name"], "user_id": m.get("user_id")}
        S["persons"].append(p)
        return p
    if t == "auth/refresh_tokens":
        return [{"id": r["id"], "client_id": r["client_id"], "type": r["type"], "client_name": r["client_name"],
                 "is_current": r["id"] == rid} for r in S["refresh"].values() if r["user_id"] == u["id"]]
    if t == "auth/delete_refresh_token":
        r = S["refresh"].get(m["refresh_token_id"])
        if r and r["user_id"] == u["id"]:
            del S["refresh"][r["id"]]
        return {}
    if t == "auth/long_lived_access_token":
        nr = new_id()
        S["refresh"][nr] = {"id": nr, "user_id": u["id"], "client_id": None, "type": "long_lived_access_token",
                            "token": secrets.token_hex(32), "client_name": m["client_name"]}
        acc = "lla_" + secrets.token_hex(24)
        S["access"][acc] = nr
        return acc
    if t == "manifest/get":
        if m["integration"] not in S["loaded"]:
            raise WSError("not_found", "Integration not found")
        return {"domain": m["integration"]}
    if t == "http/config":
        need_admin(u)
        return {"stable": S["http"]["stable"], "pending": S["http"]["pending"], "default": {"server_port": 8123}}
    if t == "http/config/configure":
        need_admin(u)
        S["http"]["pending"] = dict(m["config"])
        threading.Timer(0.3, restart).start()
        return {"restart": True}
    if t == "http/config/promote":
        need_admin(u)
        if S["http"]["pending"]:
            S["http"]["stable"], S["http"]["pending"] = S["http"]["pending"], None
        return {}
    if t == "supervisor/api":
        need_admin(u)
        try:
            return supervisor(m["method"].upper(), m["endpoint"], m.get("data") or {})
        except ApiError as e:
            raise WSError(e.code, e.msg)
    if t.startswith("marketplace/"):
        return marketplace(u, t, m)
    if t == "call_service" and m.get("domain") == "homeassistant" and m.get("service") == "restart":
        need_admin(u)
        threading.Timer(0.2, restart).start()
        return {"context": {}}
    raise WSError("unknown_command", f"Unknown command: {t}")


def marketplace(u, t, m):
    mk = S["market"]
    need_admin(u)
    if t == "marketplace/info":
        return {"stage": "running", "disabled_reason": None, "github_connected": mk["github"],
                "warning_accepted": u["id"] in mk["accepted"], "categories": ["integration", "plugin"]}
    if t == "marketplace/warning/accept":
        if u["id"] not in mk["accepted"]:
            mk["accepted"].append(u["id"])
        return None
    if t == "marketplace/github/connect":
        code, r = flow_start("marketplace", {"source": "reconfigure"})
        return {"flow_id": r["flow_id"]}
    if t == "marketplace/repositories/list":
        return [dict(r, installed_version="9.2.0" if r["installed"] else None) for r in mk["repos"]]
    if t == "marketplace/repositories/add":
        if u["id"] not in mk["accepted"]:
            raise WSError("warning_not_accepted", "warning")
        if not mk["github"]:
            raise WSError("github_not_connected", "GitHub")
        raise WSError("repository_not_found", "dépôt simulé inconnu")
    if t == "marketplace/repository/install":
        if u["id"] not in mk["accepted"]:
            raise WSError("warning_not_accepted", "warning")
        if mk["rate_limited"] and not mk["github"]:
            raise WSError("github_rate_limited", "rate limited")
        r = next((x for x in mk["repos"] if x["id"] == m["repository"]), None)
        if not r:
            raise WSError("repository_not_found", "not found")
        comp = {"homeassistant-ai/ha-mcp": "ha_mcp_tools",
                "custom-components/remote_homeassistant": "remote_homeassistant"}[r["full_name"]]
        d = os.path.join(CFG, "custom_components", comp)
        os.makedirs(d, exist_ok=True)
        json.dump({"domain": comp, "version": "9.2.0"}, open(os.path.join(d, "manifest.json"), "w"))
        r["installed"] = True
        return None
    raise WSError("unknown_command", t)


# ───────────────────────────── serveur HTTP ─────────────────────────────

def ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, raw: bytes | None = None, ctype="application/json"):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if (self.headers.get("Content-Type") or "").startswith("application/x-www-form-urlencoded"):
            return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(), keep_blank_values=True).items()}
        return json.loads(raw or b"{}")

    def _user(self):
        tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        return user_by_token(tok)[0]

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        if path == "/api/websocket" and (self.headers.get("Upgrade") or "").lower() == "websocket":
            return self.websocket()
        body = self._body() if method == "POST" else {}
        with LOCK:
            # pilotage du banc
            if path == "/test/state":
                return self._send(200, {k: v for k, v in S.items() if k not in ("access",)}
                                  | {"users": {i: {k: v for k, v in x.items() if k != "pw"}
                                               for i, x in S["users"].items()}})
            if path == "/test/set":
                for k, v in body.items():
                    if k.startswith("market."):
                        S["market"][k[7:]] = v
                    else:
                        S[k] = v
                return self._send(200, {})
            if path == "/test/password":
                x = next((y for y in S["users"].values() if y.get("username") == body.get("username")), None)
                return self._send(200, {"ok": bool(x and x["pw"] == hpw(body.get("password", "")))})
            if S["down"]:
                return self._send(503, raw=b"503: redemarrage", ctype="text/plain")
            if path == "/auth/providers":
                if not S["onboarding"]["user"]:
                    return self._send(400, {"message": "onboarding"})
                return self._send(200, [{"name": "Home Assistant Local", "id": None, "type": "homeassistant"}])
            if path == "/api/onboarding" and method == "GET":
                if all(S["onboarding"].values()):
                    return self._send(404, {"message": "Not Found"})
                return self._send(200, [{"step": k, "done": v} for k, v in S["onboarding"].items()])
            if path == "/api/onboarding/users" and method == "POST":
                if S["onboarding"]["user"]:
                    return self._send(403, {"message": "User step already done"})
                uid = new_id()
                S["users"][uid] = {"id": uid, "name": body["name"], "username": body["username"],
                                   "pw": hpw(body["password"]), "is_owner": True, "is_active": True,
                                   "local_only": False, "system_generated": False, "group_ids": ["system-admin"]}
                S["persons"].append({"id": new_id(), "name": body["name"], "user_id": uid})
                S["onboarding"]["user"] = True
                code = new_id()
                S["codes"][code] = (uid, body["client_id"])
                return self._send(200, {"auth_code": code})
            if path.startswith("/api/onboarding/") and method == "POST":
                step = path.rsplit("/", 1)[1]
                if not self._user():
                    return self._send(401, {"message": "401: Unauthorized"})
                S["onboarding"][step] = True
                return self._send(200, {"auth_code": new_id()} if step == "integration" else {})
            if path == "/auth/login_flow" and method == "POST":
                fid = new_id()
                S["login_flows"][fid] = {"client_id": body["client_id"]}
                return self._send(200, {"type": "form", "flow_id": fid, "step_id": "init"})
            if path.startswith("/auth/login_flow/") and method == "POST":
                fid = path.rsplit("/", 1)[1]
                f = S["login_flows"].get(fid)
                if not f:
                    return self._send(404, {"message": "flow"})
                x = next((y for y in S["users"].values() if y.get("username") == body.get("username")), None)
                if not x or x["pw"] != hpw(body.get("password", "")) or not x["is_active"]:
                    return self._send(200, {"type": "form", "flow_id": fid, "step_id": "init",
                                            "errors": {"base": "invalid_auth"}})
                code = new_id()
                S["codes"][code] = (x["id"], f["client_id"])
                del S["login_flows"][fid]
                return self._send(200, {"type": "create_entry", "flow_id": fid, "result": code})
            if path == "/auth/token" and method == "POST":
                if body.get("grant_type") == "authorization_code":
                    c = S["codes"].pop(body.get("code"), None)
                    if not c:
                        return self._send(400, {"error": "invalid_request"})
                    return self._send(200, issue_tokens(c[0], c[1]))
                if body.get("grant_type") == "refresh_token":
                    r = next((x for x in S["refresh"].values() if x["token"] == body.get("refresh_token")), None)
                    if not r:
                        return self._send(400, {"error": "invalid_grant"})
                    acc = "acc_" + secrets.token_hex(24)
                    S["access"][acc] = r["id"]
                    return self._send(200, {"access_token": acc, "expires_in": 1800, "token_type": "Bearer"})
                return self._send(400, {"error": "unsupported_grant_type"})
            if path.startswith("/api/hassio_ingress/"):
                return self.ingress(path, body)
            usr = self._user()
            if not usr:
                return self._send(401, raw=b"401: Unauthorized", ctype="text/plain")
            if path == "/api/" and method == "GET":
                return self._send(200, {"message": "API running."})
            if path == "/api/remote_homeassistant/discovery":
                return self._send(404, {"message": "Not Found"})
            if path == "/api/config/config_entries/entry" and method == "GET":
                dom = (q.get("domain") or [None])[0]
                return self._send(200, [entry_public(e) for e in S["entries"] if not dom or e["domain"] == dom])
            if path == "/api/config/config_entries/flow" and method == "POST":
                c, r = flow_start(body["handler"])
                return self._send(c, r)
            if path.startswith("/api/config/config_entries/flow/"):
                fid = path.rsplit("/", 1)[1]
                if method == "DELETE":
                    S["flows"].pop(fid, None)
                    return self._send(200, {"message": "Flow aborted"})
                c, r = flow_step(fid, body if method == "POST" else None)
                return self._send(c, r)
            if path == "/api/config/config_entries/options/flow" and method == "POST":
                e = next((x for x in S["entries"] if x["entry_id"] == body.get("handler")), None)
                if not e:
                    return self._send(404, {"message": "entry"})
                fid = new_id()
                S["options_flows"][fid] = e["entry_id"]
                ph = {"webhook_url": "http://homeassistant.local:8123" + e["data"]["webhook"]} \
                    if e["data"].get("webhook") else None
                return self._send(200, flow_form(fid, e["entry_id"], "init", {"description_placeholders": ph}))
            if path.startswith("/api/config/config_entries/options/flow/") and method == "DELETE":
                S["options_flows"].pop(path.rsplit("/", 1)[1], None)
                return self._send(200, {})
            return self._send(404, {"message": f"simulé : {method} {path} inconnu"})

    # -- File editor (ingress) --
    def ingress(self, path, body):
        sess = None
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "ingress_session":
                sess = v
        if sess not in S["sup"]["sessions"]:
            return self._send(401, raw=b"401: Unauthorized", ctype="text/plain")
        slug = path.split("/")[3].removeprefix("tok_")
        if S["sup"]["addons"].get(slug, {}).get("state") != "started":
            return self._send(502, raw=b"502", ctype="text/plain")
        sub = path.split("/", 4)[4]

        def mp(text):
            return text.replace("/tmp/", TMP + "/").replace("/homeassistant", CFG)
        if sub == "api/save":
            fn = mp(body["filename"])
            text = body["text"]
            if fn.endswith("hab_helper.py"):
                text = mp(text)
            os.makedirs(os.path.dirname(fn), exist_ok=True)
            with open(fn, "w") as f:
                f.write(text)
            return self._send(200, {"error": False, "message": "File saved successfully", "file": fn})
        if sub == "api/exec_command":
            cmd = mp(body["command"]).split()
            env = dict(os.environ)
            if os.environ.get("HAB_FAKE_CA"):
                env["SSL_CERT_FILE"] = os.environ["HAB_FAKE_CA"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=int(body.get("timeout", 15)), env=env)
            return self._send(200, {"error": False, "returncode": r.returncode, "stdout": r.stdout,
                                    "stderr": r.stderr})
        return self._send(404, {})

    # -- WebSocket --
    def websocket(self):
        with LOCK:
            down = S["down"]
        if down:
            return self._send(503, raw=b"503", ctype="text/plain")
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept(self.headers["Sec-WebSocket-Key"]))
        self.end_headers()
        self.wfile.flush()
        sock = self.connection
        with LOCK:
            WS_CONNS.append(sock)
        try:
            self.ws_send(sock, {"type": "auth_required", "ha_version": VERSION})
            msg = json.loads(self.ws_recv(sock))
            with LOCK:
                usr, rid = user_by_token(msg.get("access_token"))
            if not usr:
                self.ws_send(sock, {"type": "auth_invalid", "message": "Invalid access token"})
                return
            self.ws_send(sock, {"type": "auth_ok", "ha_version": VERSION})
            while True:
                m = json.loads(self.ws_recv(sock))
                with LOCK:
                    usr = S["users"].get(usr["id"])
                    try:
                        res = {"id": m["id"], "type": "result", "success": True, "result": ws_command(usr, rid, m)}
                    except WSError as e:
                        res = {"id": m["id"], "type": "result", "success": False,
                               "error": {"code": e.code, "message": e.msg}}
                    except Exception as e:  # noqa: BLE001
                        res = {"id": m.get("id"), "type": "result", "success": False,
                               "error": {"code": "unknown_error", "message": f"{type(e).__name__}: {e}"}}
                self.ws_send(sock, res)
        except (ConnectionError, OSError, ValueError, EOFError):
            pass
        finally:
            with LOCK:
                if sock in WS_CONNS:
                    WS_CONNS.remove(sock)
            self.close_connection = True

    def ws_send(self, sock, obj):
        data = json.dumps(obj).encode()
        n = len(data)
        head = bytes([0x81])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack("!H", n)
        else:
            head += bytes([127]) + struct.pack("!Q", n)
        sock.sendall(head + data)

    def ws_recv(self, sock) -> str:
        def read(n):
            buf = b""
            while len(buf) < n:
                c = self.rfile.read(n - len(buf))
                if not c:
                    raise EOFError
                buf += c
            return buf
        while True:
            b1, b2 = read(2)
            op = b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", read(8))[0]
            mask = read(4) if b2 & 0x80 else b"\0\0\0\0"
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(read(n)))
            if op == 0x8:
                raise EOFError
            if op == 0x9:
                sock.sendall(bytes([0x8A, len(data)]) + data)
                continue
            if op == 0x1:
                return data.decode()


def main():
    global CFG, CLOUD, TMP, S
    port, CFG, CLOUD = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    TMP = os.path.join(CFG, "_tmp")
    os.makedirs(os.path.join(CFG, "custom_components"), exist_ok=True)
    os.makedirs(TMP, exist_ok=True)
    S = fresh_state()
    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
