#!/usr/bin/env python3
"""ha-bootstrap — met en place le socle d'une instance Home Assistant OS, en une fois.

Lancé depuis le shell Proxmox (ou tout Linux du réseau de l'instance) par install.sh.
Python standard uniquement : rien à installer.

Chaque étape vérifie l'état réel avant d'agir : on peut relancer le script autant
de fois que nécessaire, il ne refait que ce qui manque.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import string
import struct
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

VERSION = "1.8.0"

CONF_DIR = os.environ.get("HAB_CONF_DIR") or os.path.join(os.path.expanduser("~"), ".config", "ha-bootstrap")
CF_API = os.environ.get("HAB_CF_API", "https://api.cloudflare.com/client/v4")
GITHUB_API = os.environ.get("HAB_GITHUB_API", "https://api.github.com")
PUBLIC_CHECK = os.environ.get("HAB_PUBLIC_CHECK_URL", "https://{host}/manifest.json")

ANTHROPIC_RANGE = "160.79.104.0/21"
# 1.8.0 : l'exception « Claude » n'ouvre que les chemins de HA-MCP (webhook, découverte et jeton OAuth, /auth/token),
# jamais tout l'hôte. Même forme que Vigie (``vigie/actions/waf_formes.CHEMINS_CLAUDE``), qui la reconnaît « limitée ».
CLAUDE_CHEMINS = ('(starts_with(http.request.uri.path, "/api/webhook/")'
                  ' or starts_with(http.request.uri.path, "/.well-known/")'
                  ' or starts_with(http.request.uri.path, "/api/ha_mcp_tools/oauth/")'
                  ' or http.request.uri.path eq "/auth/token")')
_HOTE_COND = r'http\.host\s+(?:eq\s+"[^"\\]+"|in\s+\{[^{}"\\]*(?:"[^"\\]+"[^{}"\\]*)*\})'
_IP_ANTHROPIC = r'ip\.src\s+in\s+\{\s*160\.79\.104\.0/21\s*\}'
_SKIP_LARGE = re.compile(r'\s*\(\s*(' + _HOTE_COND + r')\s+and\s+' + _IP_ANTHROPIC + r'\s*\)\s*|\s*('
                         + _HOTE_COND + r')\s+and\s+' + _IP_ANTHROPIC + r'\s*')


def claude_limitee(expr: str) -> str:
    """Exception « Claude » (règle skip) ramenée aux seuls chemins de HA-MCP. Une forme large reconnue
    (« hôte(s) et plage d'Anthropic ») est limitée ; toute autre forme est rendue telle quelle (jamais devinée)."""
    m = _SKIP_LARGE.fullmatch(expr or "")
    if not m:
        return expr
    return f"({m.group(1) or m.group(2)} and ip.src in {{{ANTHROPIC_RANGE}}} and {CLAUDE_CHEMINS})"
ACCES_DISTANT_REPO = "Basilik41/hass-acces-distant"
HA_MCP_REPOS = ["homeassistant-ai/ha-mcp", "homeassistant-ai/ha-mcp-integration"]
REMOTE_HA_REPO = "custom-components/remote_homeassistant"
HACS_ADDONS_REPO = "https://github.com/hacs/addons"
CLOUDFLARED_REPOS = ["https://github.com/homeassistant-apps/repository",
                     "https://github.com/brenner-tobias/ha-addons"]
DOCKER_NET = "172.30.33.0/24"  # réseau des apps HAOS (Cloudflared)

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

# Profils. « family » : les personnes de la famille sont reprises d'une instance à l'autre (jamais chez un locataire ou
# un client). « mcp » : comptes claude et ha-mcp (HA-MCP) — "oui" pré-coché, "jamais" refusé même coché,
# "reponse" seulement si la réponse client_ha_mcp le demande, "option" au choix (case HA-MCP).
PROFILES = {
    "principal": {
        "label": "Maison principale (la famille, les appareils de la maison)",
        "name": "Maison", "tenant": False, "family": True, "mcp": "oui",
        "steps": ["general", "updates", "users", "liaison_central", "hacs", "ha_mcp", "cloudflare"],
    },
    "secondaire": {
        "label": "Autre bâtiment ou résidence secondaire",
        "name": "Résidence secondaire", "tenant": False, "family": True, "mcp": "oui",
        "steps": ["general", "updates", "users", "liaison_central", "hacs", "ha_mcp", "cloudflare"],
    },
    "location": {
        "label": "Logement loué (compte du locataire, séparé du reste)",
        "name": "Location", "tenant": True, "family": False, "mcp": "jamais",
        "steps": ["general", "updates", "users", "liaison_central", "hacs", "vigie", "cloudflare"],
    },
    "client": {
        "label": "Client (particulier ou TPE, comptes du client seulement)",
        "name": "Client", "tenant": False, "family": False, "mcp": "reponse",
        "steps": ["general", "updates", "users", "liaison_central", "hacs", "vigie", "cloudflare"],
    },
    "centrale": {
        "label": "Centrale (regarde plusieurs autres instances)",
        "name": "Centrale", "tenant": False, "family": True, "mcp": "option",
        "steps": ["general", "updates", "users", "hacs", "remote_ha", "liaisons", "cloudflare"],
    },
    "perso": {
        "label": "Personnalisé (je coche moi-même)",
        "name": "Home Assistant", "tenant": False, "family": True, "mcp": "option",
        "steps": ["general", "updates", "users"],
    },
}
# Identifiant du locataire : ces mots (chiffres retirés) sont refusés dans chaque partie de l'identifiant.
TENANT_FORBIDDEN = ("locataire", "invite", "guest", "user", "tenant", "vigie")
LIAISON_CENTRAL = "liaison-central"     # compte lu par la centrale (non admin, réseau local seulement)
RESERVED_USERNAMES = {"ha-mcp", LIAISON_CENTRAL, "vigie"}
# Récapitulatif final (lignes JSON lues par Vigie) : schéma fermé.
RECAP_STATUTS = ("fait", "echoue", "a_faire")
RECAP_PROFILS = ("principal", "secondaire", "location", "client", "centrale", "perso", "reprise")

STEP_LABELS = {
    "general": "Réglages généraux (nom, France, €, fuseau, unités)",
    "updates": "Mises à jour (Supervisor, Core, OS)",
    "users": "Comptes des personnes (saisis à l'écran)",
    "liaison_central": "Compte liaison-central (lu par la centrale : non admin, réseau local seulement)",
    "hacs": "Boutique : Marketplace intégrée (ou HACS si HA < 2026.11)",
    "ha_mcp": "HA-MCP : laisser Claude (claude.ai) lire et régler cette instance",
    "acces_distant": "Accès distant (intégration privée Basilik41, jeton GitHub requis)",
    "remote_ha": "Remote Home Assistant (voir les entités d'autres instances)",
    "liaisons": "Relier à mes autres instances (un compte dédié par liaison)",
    "vigie": "Vigie : poser l'intégration et la relier (adresse et jeton donnés par Vigie)",
    "cloudflare": "Accès depuis l'extérieur par Cloudflare (tunnel, DNS, protection)",
}
STEP_ORDER = ["general", "updates", "users", "liaison_central", "hacs", "ha_mcp", "acces_distant", "remote_ha",
              "liaisons", "vigie", "cloudflare"]
# « etape » des lignes du récapitulatif : liste fermée
RECAP_ETAPES = tuple(STEP_ORDER) + ("cible", "connexion", "instantane", "sauvegarde", "sauvegarde_programmee",
                                    "downloads", "restart", "bilan")
VIGIE_URL_RE = re.compile(r"^https://[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(:[0-9]{1,5})?$")
PARTIAL_MODES = {"liaisons": ("hacs", "remote_ha", "liaisons"), "vigie": ("vigie",)}  # reprise : une partie seulement
NOTHING_ENTITY = "sun.hab_liste_blanche_a_definir"  # filtre initial : aucune entité importée


# ───────────────────────────── erreurs ─────────────────────────────

class Abort(Exception):
    """Arrêt demandé (ou réponse manquante en mode test)."""


class StepSkipped(Exception):
    """Étape volontairement passée (raison dans le message)."""


class GitHubPending(Exception):
    """Validation GitHub (code à saisir sur github.com) non faite : la Marketplace / HACS attend, le reste continue."""


class NetError(Exception):
    pass


class HAError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CFError(Exception):
    def __init__(self, status: int, errors: list, path: str):
        msgs = "; ".join(f"[{e.get('code')}] {e.get('message')}" for e in errors if isinstance(e, dict)) or f"HTTP {status}"
        super().__init__(f"Cloudflare {path} : {msgs}")
        self.status = status
        self.codes = {e.get("code") for e in errors if isinstance(e, dict)}
        self.text = msgs.lower()


# ───────────────────────────── journal ─────────────────────────────

class Log:
    def __init__(self):
        self.secrets: set[str] = set()
        self.path = None
        try:
            d = os.path.join(CONF_DIR, "logs")
            os.makedirs(d, mode=0o700, exist_ok=True)
            self.path = os.path.join(d, datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
            with open(self.path, "w") as f:
                f.write(f"ha-bootstrap {VERSION}\n")
            os.chmod(self.path, 0o600)
        except OSError:
            self.path = None

    def hide(self, value: str | None):
        if value and len(value) >= 6:
            self.secrets.add(value)

    def clean(self, text: str) -> str:
        for s in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(s, "•••")
        return text

    def write(self, text: str):
        if not self.path:
            return
        try:
            with open(self.path, "a") as f:
                f.write(datetime.now().strftime("%H:%M:%S ") + self.clean(text) + "\n")
        except OSError:
            pass


LOG = Log()


# ───────────────────────────── interface ─────────────────────────────

class UI:
    """Fenêtres whiptail (comme les scripts community), repli en mode texte.

    En test, HAB_ANSWERS pointe vers un JSON {clé: réponse | [réponses…]}.
    """

    def __init__(self):
        self.answers: dict = {}
        self.scripted = False
        path = os.environ.get("HAB_ANSWERS")
        if path:
            self.scripted = True
            try:
                with open(path) as f:       # un tube (/dev/fd/N, FIFO) : lu une seule fois, rien n'est écrit
                    self.answers = json.load(f)
            except (OSError, ValueError) as e:
                raise Abort(f"réponses HAB_ANSWERS illisibles ({e.__class__.__name__})") from None
            if not isinstance(self.answers, dict):
                raise Abort("réponses HAB_ANSWERS : un objet JSON {clé: réponse} est attendu")
        self.whip = (not self.scripted and shutil.which("whiptail") is not None
                     and sys.stdin.isatty() and sys.stdout.isatty())
        self.asked: list[str] = []

    # -- mode test --
    def _scripted(self, key: str, default):
        self.asked.append(key)
        LOG.write(f"[clé {key}]" + ("" if key in self.answers else " (par défaut)"))  # jamais la valeur
        if key in self.answers:
            v = self.answers[key]
            if isinstance(v, list):
                if not v:
                    raise Abort(f"[test] plus de réponse pour {key}")
                return v.pop(0)
            return v
        if default is not None:
            return default
        raise Abort(f"[test] réponse manquante : {key}")

    # -- whiptail --
    def _size(self, text: str, extra: int = 0) -> tuple[str, str]:
        cols, rows = shutil.get_terminal_size((100, 30))
        w = max(50, min(cols - 4, 100))
        lines = 0
        for line in text.split("\n"):
            lines += max(1, (len(line) + w - 7) // (w - 6))
        h = max(8, min(rows - 2, lines + 7 + extra))
        return str(h), str(w)

    def _whip(self, args: list[str]) -> tuple[int, str]:
        r = subprocess.run(["whiptail", "--backtitle", f"ha-bootstrap {VERSION}"] + args,
                           stderr=subprocess.PIPE)
        return r.returncode, r.stderr.decode("utf-8", "replace").strip()

    def _cancelled(self):
        if self.yesno("_stop", "Arrêter ?", "Tu as annulé. Arrêter le script ?\n\n"
                      "Rien n'est perdu : il reprendra là où il s'est arrêté.", default=False):
            raise Abort("Arrêt demandé")

    # -- API --
    def section(self, title: str):
        LOG.write(f"=== {title}")
        print(f"\n\033[1;36m▶ {title}\033[0m", flush=True)

    def say(self, text: str):
        LOG.write(text)
        print(f"  {text}", flush=True)

    def ok(self, text: str):
        LOG.write("OK " + text)
        print(f"  \033[32m✔\033[0m {text}", flush=True)

    def warn(self, text: str):
        LOG.write("ATTENTION " + text)
        print(f"  \033[33m⚠\033[0m {text}", flush=True)

    def info(self, key: str, title: str, text: str):
        LOG.write(f"[info {key}] {title}: {text}")
        if self.scripted:
            self._scripted(key, "ok")
            print(f"\n== {title} ==\n{text}\n", flush=True)
            return
        if self.whip:
            h, w = self._size(text)
            self._whip(["--title", title, "--scrolltext", "--msgbox", text, h, w])
        else:
            print(f"\n== {title} ==\n{text}\n")
            input("[Entrée pour continuer] ")

    def yesno(self, key: str, title: str, text: str, default: bool = True,
              yes: str = "Oui", no: str = "Non") -> bool:
        if self.scripted:
            v = self._scripted(key, default)
            return bool(v) if not isinstance(v, str) else v.lower() in ("1", "o", "oui", "y", "yes", "true")
        if self.whip:
            h, w = self._size(text)
            args = ["--title", title, "--yes-button", yes, "--no-button", no]
            if not default:
                args.append("--defaultno")
            rc, _ = self._whip(args + ["--yesno", text, h, w])
            return rc == 0
        d = "O/n" if default else "o/N"
        r = input(f"\n{title}\n{text}\n[{d}] ").strip().lower()
        return default if not r else r in ("o", "oui", "y", "yes")

    def ask(self, key: str, title: str, text: str, default: str = "", secret: bool = False,
            validate=None, allow_empty: bool = False) -> str:
        refused = 0
        while True:
            if self.scripted and refused >= 3:
                raise Abort(f"[test] {key} refusé trois fois")
            if self.scripted:
                v = str(self._scripted(key, default if (default or allow_empty) else None))
            elif self.whip:
                h, w = self._size(text, 2)
                kind = "--passwordbox" if secret else "--inputbox"
                args = ["--title", title, "--ok-button", "Valider", "--cancel-button", "Annuler", kind, text, h, w]
                if not secret:
                    args.append(default)
                rc, v = self._whip(args)
                if rc != 0:
                    self._cancelled()
                    continue
            else:
                prompt = f"\n{title}\n{text}\n" + (f"[{default}] " if default and not secret else "> ")
                v = getpass.getpass(prompt) if secret else input(prompt)
            v = v.strip()
            if not v and default and not secret:
                v = default
            if not v and not allow_empty:
                refused += 1
                self.error_box(key, "Valeur vide", "Il faut une valeur.")
                continue
            if validate and v:
                err = validate(v)
                if err:
                    refused += 1
                    self.error_box(key, "Valeur refusée", err)
                    continue
            if secret:
                LOG.hide(v)
            return v

    def error_box(self, key: str, title: str, text: str):
        LOG.write(f"[refus {key}] {text}")
        if self.scripted:
            self.asked.append(f"refus:{key}")
            print(f"  ✖ {text}", flush=True)
            return
        if self.whip:
            h, w = self._size(text)
            self._whip(["--title", title, "--msgbox", text, h, w])
        else:
            print(f"  ✖ {text}")

    def menu(self, key: str, title: str, text: str, items: list[tuple[str, str]], default: str | None = None) -> str:
        tags = [t for t, _ in items]
        while True:
            if self.scripted:
                LOG.write(f"[menu {key}] {title}: {text}")
                print(f"\n== {title} ==\n{text}\n", flush=True)
                v = self._scripted(key, default)
                if v not in tags:
                    raise Abort(f"[test] choix inconnu pour {key} : {v}")
                return v
            if self.whip:
                h, w = self._size(text, len(items) + 2)
                args = ["--title", title, "--ok-button", "Choisir", "--cancel-button", "Annuler"]
                if default in tags:
                    args += ["--default-item", default]
                flat = []
                for t, label in items:
                    flat += [t, label]
                rc, v = self._whip(args + ["--menu", text, h, w, str(min(len(items), 12))] + flat)
                if rc != 0:
                    self._cancelled()
                    continue
                return v
            print(f"\n{title}\n{text}")
            for i, (t, label) in enumerate(items, 1):
                mark = "*" if t == default else " "
                print(f" {mark}{i}) {label}")
            r = input("Numéro : ").strip()
            if not r and default in tags:
                return default
            if r.isdigit() and 1 <= int(r) <= len(items):
                return items[int(r) - 1][0]

    def checklist(self, key: str, title: str, text: str, items: list[tuple[str, str, bool]]) -> list[str]:
        if self.scripted:
            self.asked.append(key)
            LOG.write(f"[clé {key}]" + ("" if key in self.answers else " (par défaut)"))
            print(f"\n== {title} ==\n{text}\n" + "\n".join(f"  [{'x' if on else ' '}] {lab}" for _, lab, on in items),
                  flush=True)
            v = self.answers.get(key, [t for t, _, on in items if on])
            if v and isinstance(v[0], list):  # plusieurs passages : liste de listes
                v = v.pop(0)
            unknown = set(v) - {t for t, _, _ in items}
            if unknown:
                raise Abort(f"[test] choix inconnus pour {key} : {unknown}")
            return list(v)
        if self.whip:
            while True:
                h, w = self._size(text, len(items) + 2)
                flat = []
                for t, label, on in items:
                    flat += [t, label, "ON" if on else "OFF"]
                rc, v = self._whip(["--title", title, "--separate-output", "--ok-button", "Valider",
                                    "--cancel-button", "Annuler", "--checklist", text, h, w,
                                    str(min(len(items), 12))] + flat)
                if rc != 0:
                    self._cancelled()
                    continue
                return [x for x in v.split("\n") if x]
        print(f"\n{title}\n{text}")
        chosen = []
        for t, label, on in items:
            if self.yesno(f"{key}.{t}", title, label, default=on):
                chosen.append(t)
        return chosen


# ───────────────────────────── HTTP ─────────────────────────────

def _ssl_context():
    ctx = ssl.create_default_context()
    ca = os.environ.get("HAB_CA_BUNDLE")
    if ca:
        ctx.load_verify_locations(ca)
    return ctx


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                      urllib.request.HTTPSHandler(context=_ssl_context()))
_INTERNET = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ssl_context()))


class _SansRedirection(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: D102
        return None


_SONDE = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SansRedirection())


def sonde(url: str, timeout: float = 5) -> tuple[int, str]:
    """GET local SANS suivre de redirection (1.5.3) : (statut, texte) ; une redirection rend son statut 3xx."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": f"ha-bootstrap/{VERSION}"})
    try:
        with _SONDE.open(req, timeout=timeout) as r:
            body, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise NetError(f"GET {url.split('?')[0]} : {getattr(e, 'reason', e)}") from e
    LOG.write(f"GET {url.split('?')[0]} -> {status} (sonde)")
    return status, body.decode("utf-8", "replace")


def http(method: str, url: str, *, json_body=None, form=None, headers=None, timeout: float = 30,
         local: bool = False, raw: bool = False):
    """Requête HTTP. local=True : sans proxy (Home Assistant sur le réseau local)."""
    data = None
    h = {"Accept": "application/json", "User-Agent": f"ha-bootstrap/{VERSION}"}
    h.update(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    opener = _DIRECT if local else _INTERNET
    try:
        with opener.open(req, timeout=timeout) as r:
            body, status, rh = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        body, status, rh = e.read(), e.code, dict(e.headers or {})
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise NetError(f"{method} {url.split('?')[0]} : {getattr(e, 'reason', e)}") from e
    text = body.decode("utf-8", "replace")
    LOG.write(f"{method} {url.split('?')[0]} -> {status}")
    if raw:
        return status, text, rh
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = text
    return status, payload


# ───────────────────────────── WebSocket (RFC 6455, client minimal) ─────────────────────────────

class WSClosed(Exception):
    pass


class WebSocket:
    def __init__(self, url: str, timeout: float = 15):
        u = urllib.parse.urlparse(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        if u.scheme == "wss":
            sock = _ssl_context().wrap_socket(sock, server_hostname=u.hostname)
        self.sock = sock
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host = u.hostname + (f":{u.port}" if u.port else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               f"User-Agent: ha-bootstrap/{VERSION}\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSClosed("connexion fermée pendant la poignée de main")
            head += chunk
        head, self.buf = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise WSClosed(f"refus WebSocket : {lines[0]}")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode(), usedforsecurity=False).digest()).decode()
        hdrs = {l.split(":", 1)[0].strip().lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
        if hdrs.get("sec-websocket-accept") != accept:
            raise WSClosed("clé WebSocket invalide")
        self.closed = False

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise
            except OSError as e:
                self.closed = True
                raise WSClosed(str(e)) from e
            if not chunk:
                self.closed = True
                raise WSClosed("connexion fermée")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes):
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self.sock.sendall(head + mask + masked)
        except OSError as e:
            self.closed = True
            raise WSClosed(str(e)) from e

    def send(self, text: str):
        self._send_frame(0x1, text.encode())

    def recv(self, timeout: float) -> str:
        self.sock.settimeout(timeout)
        parts: list[bytes] = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            if b2 & 0x80:
                mask = self._read(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(n)))
            else:
                data = self._read(n)
            if opcode == 0x8:
                self.closed = True
                raise WSClosed("fermé par Home Assistant")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass
        self.closed = True


# ───────────────────────────── Home Assistant ─────────────────────────────

class HA:
    def __init__(self, base: str, ui: UI):
        self.base = base.rstrip("/")
        self.ui = ui
        self.client_id = self.base + "/"
        self.redirect = self.base + "/?auth_callback=1"
        self.access: str | None = None
        self.refresh: str | None = None
        self.expires = 0.0
        self.ws: WebSocket | None = None
        self.msg_id = 0
        self.last_io = 0.0

    # -- authentification --
    def _store_tokens(self, payload):
        if not isinstance(payload, dict) or "access_token" not in payload:
            raise HAError("auth", f"jeton non obtenu : {payload}")
        self.access = payload["access_token"]
        self.refresh = payload.get("refresh_token") or self.refresh
        self.expires = time.time() + float(payload.get("expires_in", 1800))
        LOG.hide(self.access)
        LOG.hide(self.refresh)

    def _exchange(self, code: str):
        s, p = http("POST", self.base + "/auth/token", local=True,
                    form={"grant_type": "authorization_code", "code": code, "client_id": self.client_id})
        if s != 200:
            raise HAError("auth", f"échange du code refusé (HTTP {s})")
        self._store_tokens(p)

    def token(self) -> str:
        if self.access and time.time() < self.expires - 60:
            return self.access
        if not self.refresh:
            raise HAError("auth", "pas de session")
        s, p = http("POST", self.base + "/auth/token", local=True,
                    form={"grant_type": "refresh_token", "refresh_token": self.refresh, "client_id": self.client_id})
        if s != 200:
            raise HAError("auth", f"session refusée (HTTP {s}) : relance le script")
        self._store_tokens(p)
        return self.access

    def onboarding(self) -> dict[str, bool] | None:
        """{étape: faite} ; None si l'accueil est terminé (vue retirée)."""
        s, p = http("GET", self.base + "/api/onboarding", local=True, timeout=10)
        if s == 404:
            return None
        if s != 200 or not isinstance(p, list):
            raise HAError("onboarding", f"réponse inattendue (HTTP {s})")
        return {x["step"]: bool(x["done"]) for x in p}

    def create_owner(self, name: str, username: str, password: str):
        s, p = http("POST", self.base + "/api/onboarding/users", local=True,
                    json_body={"name": name, "username": username, "password": password,
                               "client_id": self.client_id, "language": "fr"})
        if s != 200:
            raise HAError("onboarding", f"création du compte refusée (HTTP {s}) : {p}")
        self._exchange(p["auth_code"])

    def login(self, username: str, password: str, mfa_code=None) -> str | None:
        """Ouvre une session. Renvoie None si OK, sinon le motif ('invalid_auth', …)."""
        s, p = http("POST", self.base + "/auth/login_flow", local=True,
                    json_body={"client_id": self.client_id, "handler": ["homeassistant", None],
                               "redirect_uri": self.redirect})
        if s != 200:
            raise HAError("auth", f"connexion impossible (HTTP {s})")
        flow = p["flow_id"]
        s, p = http("POST", f"{self.base}/auth/login_flow/{flow}", local=True,
                    json_body={"client_id": self.client_id, "username": username, "password": password})
        for _ in range(3):
            if s != 200:
                return f"HTTP {s}"
            if p.get("type") == "create_entry":
                self._exchange(p["result"])
                return None
            if p.get("type") == "form" and p.get("step_id") == "mfa":
                if mfa_code is None:
                    return "mfa_required"
                s, p = http("POST", f"{self.base}/auth/login_flow/{flow}", local=True,
                            json_body={"client_id": self.client_id, "code": mfa_code()})
                continue
            errors = p.get("errors") or {}
            return errors.get("base") or p.get("type") or "refus"
        return "refus"

    # -- REST --
    def req(self, method: str, path: str, **kw):
        h = kw.pop("headers", {})
        h["Authorization"] = "Bearer " + self.token()
        return http(method, self.base + path, local=True, headers=h, **kw)

    def api_up(self) -> bool:
        try:
            s, _ = self.req("GET", "/api/", timeout=8)
            return s == 200
        except (NetError, HAError):
            return False

    # -- WebSocket --
    def ws_connect(self):
        if self.ws and not self.ws.closed:
            return
        url = self.base.replace("http://", "ws://").replace("https://", "wss://") + "/api/websocket"
        ws = WebSocket(url)
        first = json.loads(ws.recv(15))
        if first.get("type") != "auth_required":
            raise HAError("ws", f"accueil inattendu : {first}")
        ws.send(json.dumps({"type": "auth", "access_token": self.token()}))
        res = json.loads(ws.recv(15))
        if res.get("type") != "auth_ok":
            raise HAError("ws", f"authentification refusée : {res.get('message')}")
        self.ws = ws
        self.last_io = time.time()

    def ws_close(self):
        if self.ws:
            self.ws.close()
            self.ws = None

    def send_only(self, payload: dict) -> int:
        if self.ws and time.time() - self.last_io > 20:
            # HA coupe une connexion qui ne répond pas à ses « ping » (pendant une saisie, par exemple)
            self.ws_close()
        self.ws_connect()
        self.last_io = time.time()
        self.msg_id += 1
        payload = dict(payload, id=self.msg_id)
        self.ws.send(json.dumps(payload))
        return self.msg_id

    def call(self, type_: str, wait: float = 30, **payload):
        # Renvoi seulement si l'envoi lui-même a échoué (connexion périmée) : une commande déjà
        # partie n'est jamais rejouée (mise à jour, redémarrage…).
        for attempt in (1, 2):
            try:
                mid = self.send_only(dict(payload, type=type_))
                break
            except (WSClosed, OSError) as e:
                self.ws = None
                if attempt == 2:
                    raise HAError("ws", f"connexion impossible ({e})")
        deadline = time.time() + wait
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise HAError("timeout", f"{type_} : pas de réponse en {int(wait)} s")
            try:
                raw = self.ws.recv(min(left, 30))
                self.last_io = time.time()
            except socket.timeout:
                continue
            except (WSClosed, OSError) as e:
                self.ws = None
                raise HAError("ws", f"connexion perdue ({e})")
            msgs = json.loads(raw)
            for m in (msgs if isinstance(msgs, list) else [msgs]):
                if m.get("id") == mid and m.get("type") == "result":
                    if m.get("success"):
                        return m.get("result")
                    err = m.get("error") or {}
                    raise HAError(err.get("code", "error"), err.get("message", str(err)))

    def supervisor(self, method: str, endpoint: str, data: dict | None = None, timeout: float = 60):
        kw = {"endpoint": endpoint, "method": method, "timeout": timeout}
        if data is not None:
            kw["data"] = data
        return self.call("supervisor/api", wait=timeout + 20, **kw)

    def config(self) -> dict:
        return self.call("get_config")

    # -- redémarrage --
    def wait_up(self, timeout: float = 900, what: str = "Home Assistant"):
        self.ws_close()
        deadline = time.time() + timeout
        shown = 0.0
        while time.time() < deadline:
            try:
                if self.api_up():
                    self.ws_connect()
                    if self.config().get("state") == "RUNNING":
                        return
            except (HAError, WSClosed, NetError, OSError, ValueError):
                self.ws = None
            if time.time() - shown > 30:
                self.ui.say(f"… attente : {what} ({int(deadline - time.time())} s max)")
                shown = time.time()
            time.sleep(4)
        raise HAError("timeout", f"{what} ne répond pas après {int(timeout)} s")

    def wait_ws_drop(self, timeout: float = 180) -> bool:
        """Attend que Home Assistant coupe la connexion (arrêt effectif). True si c'est arrivé."""
        if not self.ws:
            return True
        deadline = time.time() + timeout
        dropped = False
        while time.time() < deadline:
            try:
                self.ws.recv(5)
            except socket.timeout:
                continue
            except (WSClosed, OSError, ValueError):
                dropped = True
                break
        self.ws = None
        return dropped

    def restart(self, why: str):
        self.ui.say(f"Redémarrage de Home Assistant ({why})…")
        self.wait_up(what="la fin du démarrage")  # HA refuse de redémarrer pendant un démarrage
        mid = self.send_only({"type": "call_service", "domain": "homeassistant", "service": "restart"})
        deadline = time.time() + 180
        dropped = False
        while time.time() < deadline:
            try:
                raw = self.ws.recv(5)
            except socket.timeout:
                continue
            except (WSClosed, OSError, ValueError):
                dropped = True
                break
            for m in (lambda x: x if isinstance(x, list) else [x])(json.loads(raw)):
                if m.get("id") == mid and m.get("type") == "result" and not m.get("success"):
                    err = m.get("error") or {}
                    raise HAError(err.get("code", "restart"), f"redémarrage refusé : {err.get('message')}")
        self.ws = None
        if not dropped:
            raise HAError("restart", "Home Assistant n'a pas redémarré (3 min)")
        self.wait_up(what="le redémarrage")
        self.ui.ok("Home Assistant a redémarré")

    # -- assistants de configuration --
    def flow_start(self, handler: str):
        s, p = self.req("POST", "/api/config/config_entries/flow",
                        json_body={"handler": handler, "show_advanced_options": False}, timeout=60)
        if s != 200:
            raise HAError("flow", f"{handler} : {p}")
        return p

    def flow_step(self, flow_id: str, data: dict | None = None):
        if data is None:
            s, p = self.req("GET", f"/api/config/config_entries/flow/{flow_id}", timeout=60)
        else:
            s, p = self.req("POST", f"/api/config/config_entries/flow/{flow_id}", json_body=data, timeout=120)
        if s == 404:
            return None
        if s != 200:
            raise HAError("flow", f"étape refusée : {p}")
        return p

    def flow_abort(self, flow_id: str, options: bool = False):
        kind = "options/flow" if options else "flow"
        try:
            self.req("DELETE", f"/api/config/config_entries/{kind}/{flow_id}", timeout=15)
        except (NetError, HAError):
            pass

    def entries(self, domain: str) -> list[dict]:
        s, p = self.req("GET", f"/api/config/config_entries/entry?domain={urllib.parse.quote(domain)}")
        if s != 200 or not isinstance(p, list):
            raise HAError("entries", f"lecture des intégrations impossible (HTTP {s})")
        return [e for e in p if e.get("domain") == domain]

    def has_integration(self, domain: str) -> bool:
        try:
            self.call("manifest/get", integration=domain)
            return True
        except HAError:
            return False


# ───────────────────────────── Cloudflare ─────────────────────────────

class Cloudflare:
    def __init__(self, token: str):
        self.token = token
        LOG.hide(token)

    def req(self, method: str, path: str, body=None, params=None):
        url = CF_API + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        s, p = http(method, url, json_body=body, headers={"Authorization": f"Bearer {self.token}"}, timeout=45)
        if isinstance(p, dict) and s < 400 and p.get("success", True):
            return p.get("result")
        errors = (p.get("errors") if isinstance(p, dict) else None) or []
        raise CFError(s, errors, path)

    def find_zone(self, host: str) -> dict:
        labels = host.split(".")
        for i in range(len(labels) - 1):
            name = ".".join(labels[i:])
            res = self.req("GET", "/zones", params={"name": name})
            if res:
                return res[0]
        raise CFError(404, [{"code": 0, "message": f"aucune zone Cloudflare ne contient {host} (ou le jeton n'y a pas accès)"}], "/zones")


# ───────────────────────────── Proxmox ─────────────────────────────

class Proxmox:
    def __init__(self):
        self.available = bool(shutil.which("qm")) and not os.environ.get("HAB_NO_PVE")

    def run(self, *args, timeout=60) -> str:
        r = subprocess.run(["qm", *args], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip() or f"qm {' '.join(args)} a échoué")
        return r.stdout

    def vms(self) -> list[dict]:
        out = []
        for line in self.run("list").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit():
                out.append({"vmid": parts[0], "name": parts[1], "status": parts[2]})
        return out

    def ips(self, vmid: str) -> list[str]:
        raw = self.run("guest", "cmd", vmid, "network-get-interfaces", timeout=30)
        data = json.loads(raw)
        found = []
        for itf in data if isinstance(data, list) else []:
            name = itf.get("name", "")
            if name == "lo" or name.startswith(("docker", "hassio", "veth")):
                continue
            for a in itf.get("ip-addresses", []):
                ip = a.get("ip-address", "")
                if a.get("ip-address-type") == "ipv4" and not ip.startswith(("127.", "172.30.", "172.17.")):
                    found.append(ip)
        return found

    def snapshot(self, vmid: str, name: str, desc: str):
        self.run("snapshot", vmid, name, "--description", desc, timeout=300)

    def backup_storages(self) -> list[tuple[str, str]]:
        """Stockages actifs acceptant les sauvegardes : [(nom, place libre lisible)]."""
        r = subprocess.run(["pvesm", "status", "--content", "backup"], capture_output=True, text=True, timeout=60)
        out = []
        for line in r.stdout.splitlines()[1:]:
            p = line.split()
            if len(p) >= 6 and p[2] == "active":
                try:
                    free = f"{int(p[5]) / 1024 / 1024:.0f} Go libres"
                except ValueError:
                    free = ""
                out.append((p[0], f"{p[1]}, {free}".strip(", ")))
        return out

    def pvesh(self, *args, timeout=60):
        r = subprocess.run(["pvesh", *args, "--output-format", "json"], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip() or "pvesh a échoué")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def backup_jobs(self) -> list[dict]:
        return self.pvesh("get", "/cluster/backup") or []

    def vzdump(self, vmid: str, storage: str, note: str):
        r = subprocess.run(["vzdump", vmid, "--storage", storage, "--mode", "snapshot", "--compress", "zstd",
                            "--notes-template", note], capture_output=True, text=True, timeout=7200)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip()
                               else "vzdump a échoué")


# ───────────────────────────── outils ─────────────────────────────

def gen_password(n: int = 20) -> str:
    alphabet = "".join(c for c in string.ascii_letters + string.digits if c not in "0OolI1")
    while True:
        p = "".join(secrets.choice(alphabet) for _ in range(n))
        if any(c.isdigit() for c in p) and any(c.islower() for c in p) and any(c.isupper() for c in p):
            LOG.hide(p)
            return p


def slugify(text: str) -> str:
    t = text.lower()
    for a, b in (("àâä", "a"), ("éèêë", "e"), ("îï", "i"), ("ôö", "o"), ("ùûü", "u"), ("ç", "c")):
        for ch in a:
            t = t.replace(ch, b)
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t or "ha"


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, data, private: bool = False):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    if private:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# Script exécuté DANS l'app File editor (Python présent dans l'image) pour poser
# une intégration d'un dépôt GitHub privé, sans que le jeton apparaisse dans une commande.
REMOTE_INSTALLER = r'''
import io, json, os, shutil, sys, tarfile, tempfile, urllib.request
P = "/homeassistant/.hab_params.json" if os.path.isdir("/homeassistant") else "/config/.hab_params.json"
try:
    with open(P) as f:
        prm = json.load(f)
finally:
    try:
        os.remove(P)
    except OSError:
        pass
root = "/homeassistant" if os.path.isdir("/homeassistant") else "/config"
comp = prm["component"]
dest = os.path.join(root, "custom_components", comp)
def out(**kw):
    print(json.dumps(kw)); sys.exit(0)
req = urllib.request.Request(prm["api"] + "/repos/" + prm["repo"] + "/tarball/" + prm["ref"],
    headers={"Authorization": "Bearer " + prm["token"], "Accept": "application/vnd.github+json",
             "User-Agent": "ha-bootstrap"})
try:
    data = urllib.request.urlopen(req, timeout=90).read()
except Exception as e:
    out(ok=False, error="téléchargement : %s" % e)
os.makedirs(os.path.join(root, "custom_components"), exist_ok=True)
work = tempfile.mkdtemp(prefix=".hab_", dir=root)
try:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = []
        for m in tar.getmembers():
            name = m.name
            if name.startswith("/") or ".." in name.split("/") or m.issym() or m.islnk() or m.isdev():
                continue
            members.append(m)
        tar.extractall(work, members=members)
    src = None
    for base, dirs, files in os.walk(work):
        if os.path.basename(base) == comp and "manifest.json" in files and os.path.basename(os.path.dirname(base)) == "custom_components":
            src = base
            break
    if not src:
        out(ok=False, error="intégration %s absente de l'archive" % comp)
    with open(os.path.join(src, "manifest.json")) as f:
        version = json.load(f).get("version")
    previous = None
    if os.path.isdir(dest):
        try:
            with open(os.path.join(dest, "manifest.json")) as f:
                previous = json.load(f).get("version")
        except Exception:
            previous = "?"
        if previous == version and not prm.get("force"):
            out(ok=True, version=version, previous=previous, unchanged=True)
        backup = os.path.join(root, ".%s_precedent" % comp)
        shutil.rmtree(backup, ignore_errors=True)
        os.rename(dest, backup)
    shutil.move(src, dest)
    out(ok=True, version=version, previous=previous, unchanged=False)
finally:
    shutil.rmtree(work, ignore_errors=True)
'''


# Pose / retire l'import YAML temporaire des liaisons Remote Home Assistant (dans l'app File editor).
LIAISON_YAML = r'''
import json, os, re, sys
root = "/homeassistant" if os.path.isdir("/homeassistant") else "/config"
P = os.path.join(root, ".hab_params.json")
with open(P) as f:
    prm = json.load(f)
os.remove(P)
conf = os.path.join(root, "configuration.yaml")
inc = os.path.join(root, "hab_liaisons.yaml")
LINE = "remote_homeassistant: !include hab_liaisons.yaml  # ha-bootstrap : import temporaire"
def out(**kw):
    print(json.dumps(kw)); sys.exit(0)
text = open(conf).read() if os.path.exists(conf) else ""
lines = text.splitlines()
if prm["action"] == "add":
    if any(re.match(r"^remote_homeassistant\s*:", l) and l.strip() != LINE for l in lines):
        out(ok=False, error="configuration.yaml contient déjà « remote_homeassistant: » : liaisons à faire à la main")
    with open(inc, "w") as f:
        f.write(prm["yaml"])
    os.chmod(inc, 0o600)
    if LINE not in lines:
        with open(conf, "a") as f:
            f.write(("" if text.endswith("\n") or not text else "\n") + LINE + "\n")
    out(ok=True)
else:
    kept = [l for l in lines if l.strip() != LINE]
    if kept != lines:
        with open(conf, "w") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
    if os.path.exists(inc):
        os.remove(inc)
    out(ok=True)
'''


# Étape « vigie » : programme lancé DANS l'app File editor = copie EXACTE de installer.py de l'intégration Vigie
# (Basilik41/vigie, vigie/ha_integration/vigie/installer.py, Vigie 3.109.72, mêmes règles de vérification et de
# pose que la mise à jour depuis Home Assistant), suivie de _hab_vigie(). Empreinte de la copie vérifiée par les tests.
VIGIE_INSTALLER_SHA256 = "e444267cb4855abb633b21046eef6b39566a86f29a001a631600a8e398b275a3"
VIGIE_INSTALLER = r'''"""Pose d'une nouvelle version de l'intégration Vigie, depuis l'archive servie par Vigie (3.109.72).

Module SANS dépendance à Home Assistant (testé tel quel) : appelé par l'entité de mise à jour, dans un fil à part, après
un clic « Installer » d'un administrateur de Home Assistant. Rien n'est jamais posé automatiquement.

Garde-fous : empreinte SHA-256 annoncée par Vigie comparée à celle de l'archive reçue ; seuls des fichiers ordinaires
``custom_components/vigie/…`` aux noms simples et aux extensions d'une liste fermée ; taille et nombre bornés ;
``manifest.json`` du domaine « vigie » à la version annoncée ; dossier remplacé d'un bloc (l'ancien gardé en
``.vigie-precedent``), remis si le remplacement échoue.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import zipfile
from pathlib import Path

PREFIXE = "custom_components/vigie/"
EXTENSIONS = (".py", ".json", ".yaml")
NOM_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
ARCHIVE_MAX = 2 * 1024 * 1024
DECOMPRESSE_MAX = 4 * 1024 * 1024
FICHIERS_MAX = 100
VERSION_RE = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}")


class RefusInstallation(Exception):
    """Archive refusée : rien n'a été changé."""


def version_tuple(v: str) -> tuple[int, ...]:
    if not isinstance(v, str) or not VERSION_RE.fullmatch(v):
        raise RefusInstallation("Version illisible.")
    return tuple(int(x) for x in v.split("."))


def plus_recente(proposee: str, installee: str) -> bool:
    try:
        return version_tuple(proposee) > version_tuple(installee)
    except RefusInstallation:
        return False


def verifier(data: bytes, sha256: str, version: str) -> dict[str, bytes]:
    """{chemin relatif : contenu} des fichiers de l'intégration ; RefusInstallation sinon (rien n'est écrit)."""
    version_tuple(version)
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > ARCHIVE_MAX:
        raise RefusInstallation("Archive vide ou trop grosse.")
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha256 or "")) or hashlib.sha256(data).hexdigest() != sha256:
        raise RefusInstallation("Empreinte de l'archive différente de celle annoncée par Vigie.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as err:
        raise RefusInstallation("Archive illisible.") from err
    fichiers: dict[str, bytes] = {}
    total = 0
    with z:
        for info in z.infolist():
            nom = info.filename
            if not nom.startswith(PREFIXE):
                continue                        # modèles d'automatisation, etc. : jamais posés par cette voie
            if info.is_dir():
                continue
            rel = nom[len(PREFIXE):]
            parties = rel.split("/")
            if len(parties) > 2 or not all(NOM_RE.fullmatch(p) for p in parties) or not rel.endswith(EXTENSIONS):
                raise RefusInstallation(f"Fichier inattendu dans l'archive : {rel[:80]}")
            if (info.external_attr >> 16) & 0o170000 not in (0, 0o100000):
                raise RefusInstallation(f"Fichier non ordinaire dans l'archive : {rel[:80]}")
            total += info.file_size
            if total > DECOMPRESSE_MAX or len(fichiers) >= FICHIERS_MAX:
                raise RefusInstallation("Archive trop grosse une fois décompressée.")
            if rel in fichiers:
                raise RefusInstallation(f"Fichier en double dans l'archive : {rel[:80]}")
            fichiers[rel] = z.read(info)
    try:
        man = json.loads(fichiers["manifest.json"])
    except (KeyError, ValueError) as err:
        raise RefusInstallation("manifest.json absent ou illisible.") from err
    if not isinstance(man, dict) or man.get("domain") != "vigie" or man.get("version") != version:
        raise RefusInstallation("manifest.json d'un autre domaine ou d'une autre version que celle annoncée.")
    if "__init__.py" not in fichiers:
        raise RefusInstallation("__init__.py absent de l'archive.")
    return fichiers


def poser(dossier: Path, fichiers: dict[str, bytes]) -> None:
    """Remplace ``dossier`` (…/custom_components/vigie) par ces fichiers, d'un bloc ; l'ancien reste en ``.vigie-precedent``."""
    dossier = Path(dossier)
    if dossier.name != "vigie" or dossier.parent.name != "custom_components":
        raise RefusInstallation("Dossier de l'intégration inattendu.")
    parent = dossier.parent
    parent.mkdir(exist_ok=True)
    neuf = parent / ".vigie-nouveau"
    ancien = parent / ".vigie-precedent"
    shutil.rmtree(neuf, ignore_errors=True)
    neuf.mkdir()
    try:
        for rel, contenu in fichiers.items():
            cible = neuf / rel
            cible.parent.mkdir(exist_ok=True)
            with open(cible, "wb") as f:
                f.write(contenu)
                f.flush()
                os.fsync(f.fileno())
    except OSError:
        shutil.rmtree(neuf, ignore_errors=True)
        raise
    if not dossier.exists():                    # première pose (reprise d'un Home Assistant existant, 3.110.0)
        os.rename(neuf, dossier)
        return
    shutil.rmtree(ancien, ignore_errors=True)
    os.rename(dossier, ancien)
    try:
        os.rename(neuf, dossier)
    except OSError:
        os.rename(ancien, dossier)              # l'ancienne version reste en place
        shutil.rmtree(neuf, ignore_errors=True)
        raise
'''

VIGIE_PROGRAMME = VIGIE_INSTALLER + r'''

def _hab_vigie():
    # Ajouté par ha-bootstrap (étape « vigie ») à la copie de installer.py ci-dessus : télécharge l'archive servie
    # par Vigie, la vérifie et la pose avec les règles de installer.py. Jamais le jeton ni l'adresse en sortie.
    import json as _json
    import os as _os
    import ssl as _ssl
    import sys as _sys
    import urllib.error as _ue
    import urllib.request as _ur
    racine = "/homeassistant" if _os.path.isdir("/homeassistant") else "/config"
    dossier = _os.path.join(racine, ".hab_prive")
    chemin = _os.path.join(dossier, "params.json")

    def sortie(**kw):
        print(_json.dumps(kw, ensure_ascii=True))
        _sys.exit(0)
    try:
        with open(chemin) as f:
            prm = _json.load(f)
    finally:
        try:
            _os.remove(chemin)
        except OSError:
            pass
    url, jeton, verif = str(prm.get("url") or ""), str(prm.get("token") or ""), prm.get("verify") is not False
    if not url.startswith("https://") or not jeton:
        sortie(ok=False, erreur="paramètres incomplets")
    ctx = _ssl.create_default_context() if verif else _ssl._create_unverified_context()

    class _SansRedirection(_ur.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    ouvreur = _ur.build_opener(_ur.HTTPSHandler(context=ctx), _SansRedirection())

    def lire(chemin_api, maxi):
        req = _ur.Request(url + chemin_api, headers={"Authorization": "Bearer " + jeton, "User-Agent": "ha-bootstrap"})
        try:
            with ouvreur.open(req, timeout=60) as r:
                data = r.read(maxi + 1)
        except _ue.HTTPError as e:
            if e.code in (401, 403):
                sortie(ok=False, erreur="jeton refusé par Vigie")
            if 300 <= e.code < 400:
                sortie(ok=False, erreur="Vigie a répondu HTTP %d (redirection refusée)" % e.code)
            if e.code == 404:
                sortie(ok=False, erreur="Vigie ne sert pas l'intégration (HTTP 404 : Vigie trop ancien ?)")
            sortie(ok=False, erreur="Vigie a répondu HTTP %d" % e.code)
        except _ue.URLError as e:
            if isinstance(e.reason, _ssl.SSLCertVerificationError):
                sortie(ok=False, erreur="certificat de Vigie refusé (vérification du certificat demandée)")
            sortie(ok=False, erreur="Vigie injoignable depuis Home Assistant (%s)" % type(e.reason).__name__)
        except (OSError, ValueError) as e:
            sortie(ok=False, erreur="Vigie injoignable depuis Home Assistant (%s)" % type(e).__name__)
        if len(data) > maxi:
            sortie(ok=False, erreur="réponse de Vigie trop grosse")
        return data
    try:
        inf = _json.loads(lire("/api/ha/v1/integration", 65536).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        sortie(ok=False, erreur="réponse de Vigie illisible (version de l'intégration)")
    if not isinstance(inf, dict):
        sortie(ok=False, erreur="réponse de Vigie illisible (version de l'intégration)")
    version, sha = inf.get("version"), inf.get("sha256")
    try:
        version_tuple(version)
    except RefusInstallation:
        sortie(ok=False, erreur="version annoncée par Vigie illisible")
    dest = Path(racine) / "custom_components" / "vigie"
    avant = None
    try:
        with open(dest / "manifest.json") as f:
            avant = _json.load(f).get("version")
    except Exception:
        avant = None
    if avant == version:
        sortie(ok=True, version=version, avant=avant, deja=True)
    data = lire("/api/ha/v1/integration.zip", ARCHIVE_MAX)
    taille = inf.get("taille")
    if isinstance(taille, int) and taille != len(data):
        sortie(ok=False, erreur="archive refusée : taille différente de celle annoncée par Vigie")
    try:
        poser(dest, verifier(data, sha, version))
    except RefusInstallation as e:
        sortie(ok=False, erreur="archive refusée : " + str(e)[:200])
    except OSError as e:
        sortie(ok=False, erreur="écriture impossible (" + e.__class__.__name__ + ")")
    sortie(ok=True, version=version, avant=avant, deja=False)


_hab_vigie()
'''


def yaml_str(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)  # une chaîne JSON est une chaîne YAML valide


# ───────────────────────────── le script ─────────────────────────────

class Bootstrap:
    def __init__(self):
        self.ui = UI()
        self.pve = Proxmox()
        self.conf = load_json(os.path.join(CONF_DIR, "config.json"), {})
        self.vault = load_json(os.path.join(CONF_DIR, "secrets.json"), {})
        for v in self.vault.values():
            if isinstance(v, str):
                LOG.hide(v)
        self.ha: HA | None = None
        self.ha_ip = ""
        self.vmid: str | None = None
        self.profile = "perso"
        self.instance_name = ""
        self.instance_slug = ""
        self.steps: list[str] = []
        self.report: list[tuple[str, str, str, str]] = []     # (étape, titre, ok|passé|erreur, détail)
        self.secrets_out: list[tuple[str, str]] = []
        self.need_restart = False
        self.webhook_path: str | None = None
        self.public_host: str | None = None
        self.next_steps: list[tuple[str, str]] = []          # (étape, texte)
        self.revealed: list[tuple[str, str]] = []
        self.cur_step = "cible"

    # -- bilan --
    def rep(self, sid: str, title: str, state: str, detail: str):
        self.report.append((sid, title, state, detail))

    def todo(self, text: str, sid: str | None = None, first: bool = False):
        item = (sid or self.cur_step, text)
        if item not in self.next_steps:
            self.next_steps.insert(0, item) if first else self.next_steps.append(item)

    def account_password(self, key: str, who: str) -> tuple[str, bool]:
        """Mot de passe d'un compte technique. Lancé par Vigie (HAB_ANSWERS) : lu dans la réponse `key` (12 caractères
        au moins), jamais affiché. À l'écran : généré. Renvoie (mot de passe, fourni_par_les_réponses)."""
        if self.ui.scripted:
            return self.ui.ask(key, "Mot de passe", f"Mot de passe du compte {who} :", secret=True,
                               validate=lambda v: None if len(v) >= 12 else "12 caractères minimum."), True
        return gen_password(), False

    # -- sauvegardes locales --
    def save_conf(self):
        save_json(os.path.join(CONF_DIR, "config.json"), self.conf)

    def remember_secret(self, key: str, value: str, what: str) -> None:
        if self.vault.get(key) == value:
            return
        if self.ui.yesno(f"remember.{key}", "Garder le jeton ?",
                         f"Garder {what} sur ce serveur pour les prochaines instances ?\n\n"
                         f"Fichier {os.path.join(CONF_DIR, 'secrets.json')} lisible par root seulement.\n"
                         "Sinon il te sera redemandé à chaque lancement.", default=True):
            self.vault[key] = value
            save_json(os.path.join(CONF_DIR, "secrets.json"), self.vault, private=True)

    def reveal(self, items: list[tuple[str, str]], key: str):
        """Affiche des mots de passe AUSSITÔT créés, en grand, et attend « noté »."""
        if not items:
            return
        if self.ui.scripted:
            # Lancé par Vigie : aucun mot de passe sur la sortie (lue et gardée par Vigie). Ceux que Vigie ne
            # connaît pas (générés ici) sont signalés « à faire » dans le récapitulatif, sans leur valeur.
            for who, _ in items:
                self.todo(f"Mot de passe de « {who} » créé mais non transmis : le renouveler "
                          "(Paramètres → Personnes → Utilisateurs) ou le fournir dans les réponses.")
            return
        block = "\n".join(f"  {who}\n      ➜  {pwd}" for who, pwd in items)
        bar = "═" * 64
        print(f"\n\033[1;33m{bar}\n  ⚠  MOTS DE PASSE À NOTER MAINTENANT (enregistrés nulle part)\n{bar}\033[0m\n"
              f"{block}\n\033[1;33m{bar}\033[0m\n", flush=True)
        self.revealed += [i for i in items if i not in self.revealed]
        while not self.ui.yesno(f"{key}.noted", "⚠ MOTS DE PASSE À NOTER MAINTENANT",
                                f"{block}\n\nIls ne sont enregistrés nulle part.\n"
                                "Note-les maintenant dans ton gestionnaire de mots de passe.\n\n"
                                "As-tu bien tout noté ?",
                                default=self.ui.scripted, yes="C'est noté", no="Pas encore"):
            pass

    # -- exécution d'une étape avec reprise --
    def run_step(self, sid: str, title: str, fn, optional: bool = False) -> bool:
        """`optional` : étape facultative (boutique) ; lancé par Vigie sans réponse error.<sid>, un échec est noté et
        l'installation continue au lieu de s'arrêter."""
        self.cur_step = sid
        while True:
            self.ui.section(title)
            try:
                res = fn()
                self.rep(sid, title, "ok", res or "fait")
                return True
            except StepSkipped as e:
                self.ui.warn(f"passé : {e}")
                self.rep(sid, title, "passé", str(e))
                return False
            except Abort:
                raise
            except Exception as e:  # noqa: BLE001 — toute erreur d'étape est proposée à la reprise
                LOG.write(traceback.format_exc())
                msg = LOG.clean(str(e))
                self.ui.warn(msg)
                default = ("skip" if optional else None) if self.ui.scripted else "retry"
                choice = self.ui.menu(f"error.{sid}", "Problème", f"{title}\n\n{msg}\n\nQue faire ?",
                                      [("retry", "Réessayer"), ("skip", "Passer cette étape"),
                                       ("stop", "Arrêter (relançable plus tard)")], default)
                if choice == "skip":
                    self.rep(sid, title, "erreur", msg)
                    return False
                if choice == "stop":
                    raise Abort(f"Arrêt sur : {title}")
                tries = getattr(self, "_tries", {})
                tries[sid] = tries.get(sid, 0) + 1
                self._tries = tries
                if self.ui.scripted and tries[sid] >= 3:  # « retry » sans fin impossible sans personne devant l'écran
                    self.rep(sid, title, "erreur", msg)
                    raise Abort(f"Arrêt sur : {title} (trois essais)")

    # ═════════════ 1. cible ═════════════
    def choose_target(self):
        base = os.environ.get("HAB_URL")
        if not base and self.pve.available:
            vms = self.pve.vms()
            items = [(v["vmid"], f"{v['name']} ({v['status']})") for v in vms]
            items += [("new", "Créer une nouvelle VM Home Assistant OS"), ("url", "Saisir l'adresse à la main")]
            guess = next((v["vmid"] for v in reversed(vms) if "haos" in v["name"].lower() or "home" in v["name"].lower()), None)
            choice = self.ui.menu("target", "Quelle instance ?", "Choisis la VM Home Assistant à préparer :", items, guess or "url")
            if choice == "new":
                if self.ui.scripted:
                    raise Abort("création de VM impossible en mode réponses : donner target (vmid) ou HAB_URL")
                choice = self.create_vm()
            if choice != "url":
                self.vmid = choice
                vm = next((v for v in self.pve.vms() if v["vmid"] == choice), None)
                if vm and vm["status"] != "running":
                    if self.ui.yesno("start_vm", "VM arrêtée", f"La VM {choice} est arrêtée. La démarrer ?"):
                        self.pve.run("start", choice)
                        time.sleep(5)
                ip = self.vm_ip(choice)
                if ip:
                    base = self.probe_base(ip)
        if not base:
            def check(v):
                return None if re.match(r"^https?://[^/\s]+$", v) else "Forme attendue : http://192.168.1.50:8123"
            base = self.ui.ask("url", "Adresse de Home Assistant",
                               "Adresse locale de l'instance, telle que tu l'ouvres dans le navigateur\n"
                               "(ex. http://192.168.1.50:8123, ou http://192.168.1.50 si HA est sur le port 80) :",
                               default="http://", validate=check)
        self.ha_ip = urllib.parse.urlparse(base).hostname or ""
        self.ha = HA(base, self.ui)
        self.ui.ok(f"Instance : {base}" + (f" (VM {self.vmid})" if self.vmid else ""))

    def probe_base(self, ip: str) -> str | None:
        """Trouve le port de Home Assistant (8123 par défaut, parfois 80)."""
        cands = [f"http://{ip}:8123", f"http://{ip}"]
        for _ in range(3):
            for base in cands:
                # 1.5.3 : sonde SANS suivre de redirection. HAOS 18 renvoie 8123 vers le port 80 (307, même chemin) :
                # en la suivant, une lecture passait mais toute écriture (POST) recevait 307. Une redirection = pas ici.
                for chemin in ("/auth/providers", "/api/onboarding"):
                    try:
                        s, txt = sonde(base + chemin)
                    except NetError:
                        break
                    if chemin == "/auth/providers" and s == 200 and "homeassistant" in txt:
                        return base
                    # instance NEUVE (accueil pas fini) : /auth/providers répond 400 ; la liste des étapes fait foi
                    if chemin == "/api/onboarding" and s == 200 and txt.lstrip().startswith("[") and '"step"' in txt:
                        return base
            time.sleep(5)
        self.ui.warn(f"Home Assistant ne répond ni sur {ip}:8123 ni sur {ip}:80 pour l'instant.")
        return None if not self.ui.scripted else cands[0]

    def vm_ip(self, vmid: str) -> str | None:
        self.ui.say("Lecture de l'adresse IP par l'agent QEMU…")
        for _ in range(40):
            try:
                ips = self.pve.ips(vmid)
                if ips:
                    if len(ips) == 1:
                        return ips[0]
                    return self.ui.menu("vm_ip", "Plusieurs adresses", "Quelle adresse utiliser ?",
                                        [(ip, ip) for ip in ips], ips[0])
            except (RuntimeError, ValueError, subprocess.TimeoutExpired):
                pass
            time.sleep(6)
        self.ui.warn("Agent QEMU muet : adresse à saisir.")
        return None

    def create_vm(self) -> str:
        before = {v["vmid"] for v in self.pve.vms()}
        self.ui.info("new_vm", "Nouvelle VM",
                     "Le script officiel community-scripts va s'ouvrir.\n\n"
                     "Conseils : mode Advanced, 2 vCPU, 4 Go de RAM, 64 Go de disque, "
                     "bridge et VLAN du réseau serveurs, « Start VM when completed » coché.\n\n"
                     "Quand il a fini, ha-bootstrap reprend tout seul.")
        url = "https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main/vm/haos-vm.sh"
        rc = subprocess.call(["bash", "-c", f'bash -c "$(curl -fsSL {url})"'])
        after = [v for v in self.pve.vms() if v["vmid"] not in before]
        if rc != 0 or not after:
            raise Abort("La VM n'a pas été créée.")
        return after[-1]["vmid"]

    def snapshot(self, label: str, desc: str, key: str, default=True):
        if not (self.vmid and self.pve.available):
            return
        if not self.ui.yesno(key, "Instantané Proxmox", f"Prendre un instantané de la VM {self.vmid} ({desc}) ?\n\n"
                             "C'est le point de retour si quelque chose tourne mal.", default=default):
            return
        name = f"hab_{label}_{datetime.now().strftime('%Y%m%d_%H%M')}"
        try:
            self.pve.snapshot(self.vmid, name, f"ha-bootstrap : {desc}")
            self.ui.ok(f"Instantané {name}")
            self.rep("instantane", f"Instantané « {desc} »", "ok", name)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            self.ui.warn(f"instantané impossible : {e}")
            unsupported = "not available" in str(e) or "not supported" in str(e)
            why = ("Le disque de cette VM est sur un stockage qui ne sait pas faire d'instantanés\n"
                   "(LVM classique, ou fichier « raw » dans un dossier).\n\n" if unsupported else f"{e}\n\n")
            items = [("backup", "Faire une sauvegarde complète de la VM à la place (recommandé)"),
                     ("continue", "Continuer sans point de retour"),
                     ("stop", "Arrêter")]
            if unsupported:
                why += ("Pour avoir des instantanés plus tard : Proxmox → VM → Matériel → disque →\n"
                        "Action disque → Déplacer le stockage, vers un stockage LVM-Thin, ZFS,\n"
                        "ou un dossier au format qcow2 (possible VM allumée).\n\n")
            choice = self.ui.menu(f"{key}.fallback", "Instantané impossible", why + "Que faire ?", items,
                                  "backup" if label == "avant" else "continue")
            if choice == "stop":
                raise Abort("Arrêt : pas de point de retour")
            if choice == "backup":
                self.full_backup(desc, key)

    def full_backup(self, desc: str, key: str):
        try:
            stores = self.pve.backup_storages()
        except (OSError, subprocess.TimeoutExpired) as e:
            stores = []
            self.ui.warn(f"stockages illisibles : {e}")
        if not stores:
            if not self.ui.yesno(f"{key}.nobackup", "Pas de stockage de sauvegarde",
                                 "Aucun stockage Proxmox n'accepte les sauvegardes (contenu « VZDump »).\n\n"
                                 "Continuer sans point de retour ?", default=False):
                raise Abort("Arrêt : pas de point de retour")
            return
        store = stores[0][0] if len(stores) == 1 else self.ui.menu(
            f"{key}.storage", "Où sauvegarder ?", "Stockage de la sauvegarde :",
            [(n, f"{n} ({info})") for n, info in stores], self.conf.get("backup_storage", stores[0][0]))
        self.conf["backup_storage"] = store
        self.save_conf()
        self.ui.say(f"Sauvegarde complète de la VM {self.vmid} sur {store} (VM allumée, quelques minutes)…")
        try:
            self.pve.vzdump(self.vmid, store, f"ha-bootstrap : {desc}")
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            self.ui.warn(f"sauvegarde impossible : {e}")
            if not self.ui.yesno(f"{key}.continue", "Sauvegarde impossible", f"{e}\n\nContinuer sans point de retour ?",
                                 default=False):
                raise Abort("Arrêt : pas de point de retour")
            return
        self.ui.ok(f"Sauvegarde complète sur {store}")
        self.rep("sauvegarde", f"Sauvegarde « {desc} »", "ok", f"stockage {store} (Proxmox → VM → Sauvegarde → Restaurer)")

    def backup_schedule(self):
        """Sauvegarde automatique de la VM par Proxmox (une bonne fois pour toutes)."""
        self.cur_step = "sauvegarde_programmee"
        if not (self.vmid and self.pve.available and shutil.which("pvesh")):
            return
        try:
            jobs = self.pve.backup_jobs()
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            self.ui.warn(f"sauvegardes programmées illisibles : {e}")
            return
        vm = str(self.vmid)

        def covers(j):
            if not j.get("enabled", 1) or str(j.get("enabled", 1)) == "0":
                return False
            if str(j.get("all", 0)) == "1":
                return vm not in str(j.get("exclude", "")).replace(" ", "").split(",")
            return vm in str(j.get("vmid", "")).replace(" ", "").split(",")
        cover = [j for j in jobs if covers(j)]
        if cover:
            j = cover[0]
            self.ui.ok(f"Sauvegarde programmée déjà en place pour la VM {vm} ({j.get('schedule')} → {j.get('storage')})")
            self.rep("sauvegarde_programmee", "Sauvegarde programmée", "ok", f"déjà en place : {j.get('schedule')} → {j.get('storage')}")
            return
        if any(j.get("pool") for j in jobs):
            self.ui.warn("une sauvegarde programmée vise un pool : vérifie qu'il contient cette VM")
        if not self.ui.yesno("backup_job", "Sauvegarde automatique",
                             f"Aucune sauvegarde programmée ne couvre la VM {vm}.\n\n"
                             "En programmer une maintenant, une bonne fois pour toutes ?\n"
                             "(Proxmox la fera tout seul, VM allumée, et gardera un historique.)", default=True):
            self.todo(f"Aucune sauvegarde programmée pour la VM {vm} : Proxmox → Centre de données → Sauvegarde.")
            return
        try:
            stores = self.pve.backup_storages()
        except (OSError, subprocess.TimeoutExpired):
            stores = []
        if not stores:
            self.todo("Sauvegarde programmée impossible : aucun stockage Proxmox n'accepte les sauvegardes "
                                   "(Centre de données → Stockage → contenu « Sauvegarde VZDump »).")
            return
        others = [j for j in jobs if not j.get("all") and j.get("vmid") and str(j.get("enabled", 1)) != "0"]
        target = "new"
        if others:
            items = [(j["id"], f"Ajouter à « {j.get('comment') or j['id']} » ({j.get('schedule')} → {j.get('storage')}, "
                               f"VM {j.get('vmid')})") for j in others]
            items.append(("new", "Créer une sauvegarde programmée pour cette VM"))
            target = self.ui.menu("backup_job.target", "Sauvegarde automatique",
                                  "Tu as déjà des sauvegardes programmées :", items, others[0]["id"])
        try:
            if target != "new":
                j = next(x for x in others if x["id"] == target)
                vmids = [v for v in str(j["vmid"]).replace(" ", "").split(",") if v] + [vm]
                self.pve.pvesh("set", f"/cluster/backup/{target}", "--vmid", ",".join(vmids))
                detail = f"VM ajoutée à « {j.get('comment') or target} » ({j.get('schedule')} → {j.get('storage')})"
            else:
                store = stores[0][0] if len(stores) == 1 else self.ui.menu(
                    "backup_job.storage", "Où sauvegarder ?", "Stockage des sauvegardes :",
                    [(n, f"{n} ({info})") for n, info in stores], self.conf.get("backup_storage", stores[0][0]))
                when = self.ui.menu("backup_job.when", "Quand ?", "Fréquence des sauvegardes :",
                                    [("03:00", "Chaque nuit à 3 h (recommandé)"),
                                     ("sun 03:00", "Chaque dimanche à 3 h"),
                                     ("mon..fri 03:00", "Du lundi au vendredi à 3 h")], "03:00")
                keep = self.ui.menu("backup_job.keep", "Combien en garder ?", "Historique gardé :",
                                    [("keep-daily=7,keep-weekly=4,keep-monthly=3",
                                      "7 jours + 4 semaines + 3 mois (recommandé)"),
                                     ("keep-last=3", "Les 3 dernières seulement (peu de place)"),
                                     ("keep-daily=14,keep-weekly=8,keep-monthly=12", "14 jours + 8 semaines + 12 mois")],
                                    "keep-daily=7,keep-weekly=4,keep-monthly=3")
                self.pve.pvesh("create", "/cluster/backup", "--vmid", vm, "--storage", store, "--schedule", when,
                               "--mode", "snapshot", "--compress", "zstd", "--enabled", "1",
                               "--prune-backups", keep, "--comment", f"ha-bootstrap : {self.instance_name or 'Home Assistant'}"[:200],
                               "--notes-template", "{{guestname}}")
                self.conf["backup_storage"] = store
                self.save_conf()
                detail = f"{when} → {store} ({keep})"
        except (RuntimeError, ValueError, StopIteration, subprocess.TimeoutExpired) as e:
            self.ui.warn(f"sauvegarde programmée non créée : {e}")
            self.todo(f"Sauvegarde programmée à créer : Proxmox → Centre de données → Sauvegarde ({e}).")
            return
        self.ui.ok(f"Sauvegarde programmée : {detail}")
        self.rep("sauvegarde_programmee", "Sauvegarde programmée", "ok", detail)

    # ═════════════ 2. connexion ═════════════
    def wait_reachable(self):
        deadline = time.time() + 1800
        shown = 0.0
        host = urllib.parse.urlparse(self.ha.base).hostname
        port = urllib.parse.urlparse(self.ha.base).port or 8123
        while True:
            try:
                return self.ha.onboarding()
            except (NetError, HAError) as e:
                if time.time() > deadline:
                    raise Abort("Home Assistant injoignable depuis 30 min : vérifie la VM et le réseau.")
                if time.time() - shown > 30:
                    shown = time.time()
                    msg = str(e)
                    if "refused" in msg.lower():
                        try:  # l'Observer (port 4357) répond si l'OS tourne
                            http("GET", f"http://{host}:4357/", local=True, timeout=5, raw=True)
                            self.ui.warn(f"la VM répond, mais Home Assistant (port {port}) est arrêté ou redémarre. "
                                         f"État : http://{host}:4357 — console de la VM : « ha core info », "
                                         "« ha core start », « ha core logs ».")
                        except NetError:
                            self.ui.warn(f"rien ne répond sur {host} (port {port} fermé, Observer muet) : "
                                         "la VM démarre-t-elle ? Est-ce la bonne adresse ?")
                    else:
                        self.ui.say(f"… Home Assistant ne répond pas encore ({msg[-90:]}). "
                                    "Le premier démarrage peut prendre 20 min.")
                time.sleep(10)

    def connect(self):
        self.cur_step = "connexion"
        self.ui.section("Connexion")
        status = self.wait_reachable()
        if status is not None and not status.get("user"):
            self.ui.info("owner_intro", "Instance neuve",
                         "Aucun compte n'existe encore : on crée ton compte administrateur.\n\n"
                         "Si tu as déjà d'autres instances Home Assistant, mets le MÊME identifiant "
                         "de connexion : elles te reconnaîtront.")
            name = self.ui.ask("owner_name", "Ton compte", "Ton prénom (nom affiché) :")
            username = self.ui.ask("owner_username", "Ton compte", "Identifiant de connexion :",
                                   default=self.conf.get("owner_username", ""), validate=self.check_username)
            pwd = self.new_password("owner")
            self.ha.create_owner(name, username, pwd)
            self.conf["owner_username"] = username
            self.save_conf()
            self.ui.ok(f"Compte {username} créé")
        else:
            default_user = self.conf.get("owner_username", "")
            for attempt in range(1, 4):
                username = self.ui.ask("login_username", "Connexion", "Ton identifiant Home Assistant :",
                                       default=default_user)
                pwd = self.ui.ask("login_password", "Connexion", f"Mot de passe de {username} :", secret=True)
                res = self.ha.login(username, pwd, mfa_code=lambda: self.ui.ask(
                    "login_mfa", "Double authentification", "Code à 6 chiffres :"))
                if res is None:
                    break
                self.ui.error_box("login", "Connexion refusée",
                                  f"Connexion refusée ({res}). Essai {attempt}/3.")
            else:
                raise Abort("Connexion impossible")
            self.conf["owner_username"] = username
            self.save_conf()
        if self.ha.config().get("state") != "RUNNING":
            self.ha.wait_up(what="la fin du démarrage")
        me = self.ha.call("auth/current_user")
        if not me.get("is_admin"):
            raise Abort(f"Le compte {me.get('name')} n'est pas administrateur.")
        self.me = me
        self.finish_onboarding(status)
        cfg = self.ha.config()
        self.ui.ok(f"Connecté en tant que {me.get('name')} — Home Assistant {cfg.get('version')}")
        self.uuid = self.instance_uuid(self.ha)

    @staticmethod
    def instance_uuid(ha: "HA") -> str | None:
        try:
            s, p = ha.req("GET", "/api/remote_homeassistant/discovery", timeout=10)
            if s == 200 and isinstance(p, dict):
                return p.get("uuid")
        except (NetError, HAError):
            pass
        return None

    def remember_instance(self):
        insts = [i for i in self.conf.get("instances", []) if i.get("base") != self.ha.base]
        insts.append({"name": self.instance_name, "slug": self.instance_slug, "base": self.ha.base})
        self.conf["instances"] = insts
        self.save_conf()

    def new_password(self, key: str) -> str:
        while True:
            p1 = self.ui.ask(f"{key}_password", "Mot de passe", "Mot de passe (12 caractères minimum) :", secret=True,
                             validate=lambda v: None if len(v) >= 12 else "12 caractères minimum.")
            # lancé par Vigie : la confirmation est facultative (reprend la première réponse)
            p2 = self.ui.ask(f"{key}_password2", "Mot de passe", "Encore une fois :", secret=True,
                             default=p1 if self.ui.scripted else "")
            if p1 == p2:
                return p1
            self.ui.error_box(key, "Différents", "Les deux saisies ne correspondent pas.")

    @staticmethod
    def check_username(v: str):
        if not USERNAME_RE.match(v):
            return "Minuscules, chiffres, point, tiret ou souligné ; 2 à 32 caractères."
        return None

    def finish_onboarding(self, status):
        if status is None:
            return
        if not status.get("core_config"):
            self.ha.req("POST", "/api/onboarding/core_config", json_body={})
        if not status.get("analytics"):
            self.ha.req("POST", "/api/onboarding/analytics", json_body={})
        if not status.get("integration"):
            self.ha.req("POST", "/api/onboarding/integration",
                        json_body={"client_id": self.ha.client_id, "redirect_uri": self.ha.redirect})
        self.ui.ok("Écran d'accueil terminé")

    # ═════════════ 3. choix ═════════════
    def choose_plan(self):
        args = sys.argv[1:]
        mode = "liaisons" if "--liaisons" in args else "vigie" if "--vigie" in args else self.ui.menu(
            "mode", "Que faire ?", "Que veux-tu faire sur cette instance ?",
            [("all", "Préparer ou vérifier toute l'instance"),
             ("liaisons", "Seulement la relier à mes autres instances"),
             ("vigie", "Seulement poser et relier l'intégration Vigie")], "all")
        if mode in PARTIAL_MODES:
            cfg = self.ha.config()
            self.instance_name = cfg.get("location_name") or "Home Assistant"
            self.instance_slug = slugify(self.instance_name)
            self.steps = list(PARTIAL_MODES[mode])
            self.remember_instance()
            return
        items = [(k, v["label"]) for k, v in PROFILES.items()]
        self.profile = self.ui.menu("profile", "Type d'instance", "Quel rôle pour cette instance ?", items,
                                    self.conf.get("last_profile", "principal"))
        prof = PROFILES[self.profile]
        cfg = self.ha.config()
        current = cfg.get("location_name") or ""
        default_name = current if current and current != "Home" else prof["name"]
        self.instance_name = self.ui.ask("instance_name", "Nom", "Nom de l'instance (affiché dans l'app) :",
                                         default=default_name)
        self.instance_slug = slugify(self.instance_name)
        remembered = self.conf.get(f"steps.{self.profile}")
        if self.ui.scripted or not isinstance(remembered, list):
            chosen = list(prof["steps"])      # lancé par Vigie : toujours les étapes du profil (ou la réponse steps)
        else:
            chosen = list(remembered)
            if not self.conf.get(f"steps.{self.profile}.v"):  # choix retenu avant 1.7.0 : nouvelles étapes du profil
                chosen += [x for x in ("liaison_central", "ha_mcp") if x in prof["steps"] and x not in chosen]
        if self.ui.scripted and self.ui.answers.get("vigie_url") and "vigie" not in chosen:
            chosen.append("vigie")  # Vigie a donné son adresse : étape vigie pré-cochée, quel que soit le profil
        if prof["mcp"] == "jamais":
            chosen = [s for s in chosen if s != "ha_mcp"]
        items = [(s, STEP_LABELS[s], s in chosen) for s in STEP_ORDER
                 if self.ui.scripted or not (s == "ha_mcp" and prof["mcp"] in ("jamais", "reponse"))]
        self.steps = self.ui.checklist("steps", "Ce qui sera fait",
                                       "Espace pour cocher / décocher, Entrée pour valider.\n"
                                       "Tout est relançable : une étape déjà faite est simplement vérifiée.", items)
        if not self.steps:
            raise Abort("Rien de coché.")
        # comptes claude et ha-mcp (HA-MCP) selon le profil
        if prof["mcp"] == "jamais" and "ha_mcp" in self.steps:
            self.steps.remove("ha_mcp")
            self.ui.warn("HA-MCP retiré : jamais de compte claude ni ha-mcp dans un logement loué")
        elif prof["mcp"] == "reponse":
            self.steps = [s for s in self.steps if s != "ha_mcp"]
            if self.ui.yesno("client_ha_mcp", "Accès de Claude",
                             "Ce client veut-il que Claude (claude.ai) lise et règle son Home Assistant ?\n\n"
                             "Oui : comptes claude et ha-mcp, et HA-MCP. Non (par défaut) : aucun des deux.",
                             default=False):
                self.steps.append("ha_mcp")
        self.steps = [s for s in STEP_ORDER if s in self.steps]
        if "liaisons" in self.steps and "remote_ha" not in self.steps:
            self.steps.append("remote_ha")  # une liaison a besoin de Remote Home Assistant ici
        self.conf["last_profile"] = self.profile
        self.conf[f"steps.{self.profile}"] = self.steps
        self.conf[f"steps.{self.profile}.v"] = VERSION
        self.save_conf()
        self.remember_instance()

    # ═════════════ étapes ═════════════
    def step_general(self):
        cfg = self.ha.config()
        coords = None
        cur = (cfg.get("latitude"), cfg.get("longitude"))
        default = self.conf.get(f"coords.{self.instance_slug}", "")
        if not default and cur[0] is not None and abs(cur[0] - 52.3731) > 0.01:
            default = f"{cur[0]}, {cur[1]}"

        def check(v):
            m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*[,; ]\s*(-?\d+(?:\.\d+)?)\s*$", v)
            if not m or not (-90 <= float(m.group(1)) <= 90 and -180 <= float(m.group(2)) <= 180):
                return "Forme attendue : 47.6012, 1.3335 (clic droit sur Google Maps → copier)"
            return None
        txt = self.ui.ask("coords", "Position", "Coordonnées GPS de l'instance (météo, soleil, gel) :\n"
                          "clic droit sur Google Maps → cliquer sur les chiffres pour les copier.\n"
                          "Laisse vide pour ne pas changer.", default=default, validate=check, allow_empty=True)
        if txt:
            a, b = re.split(r"[,; ]+", txt.strip(), maxsplit=1)
            coords = (round(float(a), 5), round(float(b), 5))
            self.conf[f"coords.{self.instance_slug}"] = f"{coords[0]}, {coords[1]}"
            self.save_conf()
        data = {"location_name": self.instance_name, "country": "FR", "language": "fr", "currency": "EUR",
                "time_zone": "Europe/Paris", "unit_system": "metric",
                "internal_url": self.ha.base}
        if coords:
            data.update(latitude=coords[0], longitude=coords[1])
        self.ha.call("config/core/update", **data)
        return f"{self.instance_name}, France, €, Europe/Paris" + (f", {coords[0]}, {coords[1]}" if coords else "")

    def step_updates(self):
        done = []
        try:
            sup = self.ha.supervisor("GET", "/supervisor/info")
        except HAError as e:
            raise StepSkipped(f"pas de Supervisor (installation non HAOS ?) : {e.message}")
        if sup.get("update_available"):
            self.ui.say(f"Supervisor {sup.get('version')} → {sup.get('version_latest')}…")
            try:
                self.ha.supervisor("POST", "/supervisor/update", timeout=600)
            except HAError as e:  # le Supervisor redémarre pendant la réponse
                LOG.write(f"mise à jour du Supervisor : {e}")
            self._wait_supervisor()
            after = self.ha.supervisor("GET", "/supervisor/info")
            if after.get("update_available"):
                raise HAError("update", f"Supervisor toujours en {after.get('version')}")
            done.append(f"Supervisor {after.get('version')}")
        core = self.ha.supervisor("GET", "/core/info")
        if core.get("update_available"):
            self.ui.say(f"Core {core.get('version')} → {core.get('version_latest')} (quelques minutes)…")
            self._update_and_wait("/core/update", {"backup": False}, "la mise à jour du Core")
            after = self.ha.supervisor("GET", "/core/info")
            if after.get("update_available"):
                raise HAError("update", f"Core toujours en {after.get('version')} : regarde le journal du Supervisor")
            done.append(f"Core {after.get('version')}")
        osinfo = self.ha.supervisor("GET", "/os/info")
        if osinfo.get("update_available"):
            self.ui.say(f"OS {osinfo.get('version')} → {osinfo.get('version_latest')} (la VM redémarre)…")
            self._update_and_wait("/os/update", None, "le redémarrage de la VM")
            after = self.ha.supervisor("GET", "/os/info")
            if after.get("update_available"):
                raise HAError("update", f"OS toujours en {after.get('version')} : regarde le journal du Supervisor")
            done.append(f"OS {after.get('version')}")
        return ", ".join(done) or "tout est à jour"

    def _update_and_wait(self, endpoint: str, data, what: str):
        """Lance une mise à jour qui redémarre Home Assistant et attend la NOUVELLE instance."""
        try:
            self.ha.supervisor("POST", endpoint, data, timeout=1800)
        except HAError as e:
            if e.code not in ("ws", "timeout"):
                raise
        else:
            if not self.ha.wait_ws_drop(900):
                raise HAError("update", f"{endpoint} : Home Assistant n'a pas redémarré en 15 min")
        self.ha.wait_up(1800, what)

    def _wait_supervisor(self):
        time.sleep(10)
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                self.ha.supervisor("GET", "/supervisor/ping", timeout=10)
                return
            except HAError:
                time.sleep(5)
        raise HAError("timeout", "le Supervisor ne répond plus")

    # -- comptes --
    def ask_person(self, tenant: bool, taken: set) -> dict:
        role = "locataire" if tenant else "personne"
        name = self.ui.ask("people.name", "Nouveau compte", f"Prénom ou nom affiché de la {role} :")
        hint = ("Identifiant PROPRE AU LOGEMENT, nom puis logement (ex. dupont-bien1) : jamais « locataire »,\n"
                "« invite », « guest », « user », « tenant » ni « vigie », sinon deux logements reliés à la même\n"
                "centrale confondraient les comptes."
                if tenant else
                "Identifiant de connexion. Si cette personne a déjà un compte sur une autre de tes\n"
                "instances Home Assistant, mets le MÊME (les instances se reconnaissent par lui).")

        def check(v):
            err = self.check_username(v)
            if err:
                return err
            if v.casefold() in taken:
                return "Cet identifiant est déjà pris."
            if v.casefold() in RESERVED_USERNAMES or v.casefold() == self.conf.get("claude_username", "claude"):
                return "Identifiant réservé à un compte technique."
            if tenant:
                return self.check_tenant_username(v)
            return None
        base = slugify(name)[:20] + (f"-{self.instance_slug}" if tenant else "")
        username = self.ui.ask("people.username", f"Compte de {name}", hint, default=base[:32], validate=check)
        admin = False if tenant else self.ui.yesno(
            "people.admin", f"Compte de {name}", f"{name} peut-il tout régler (administrateur) ?\n\n"
            "Non = il utilise les tableaux de bord sans pouvoir casser la configuration.", default=False)
        remote = self.ui.yesno("people.remote", f"Compte de {name}",
                               f"{name} peut-il se connecter depuis l'extérieur (4G, ailleurs) ?\n\n"
                               "Non = seulement sur le Wi-Fi de la maison.", default=True)
        p = {"name": name, "username": username, "admin": admin, "local_only": not remote, "person": True}
        if self.ui.scripted and self.ui.answers.get("people.password") not in (None, [], ""):  # donné par Vigie : jamais affiché
            p["given"] = True
            p["password"] = self.ui.ask("people.password", f"Compte de {name}", "Mot de passe :", secret=True,
                                        validate=lambda v: None if len(v) >= 12 else "12 caractères minimum.")
        return p

    @staticmethod
    def check_tenant_username(v: str) -> str | None:
        """Identifiant du locataire propre au logement : au moins deux parties (nom, logement), aucune générique."""
        parts = [x for x in re.split(r"[._-]+", v.casefold()) if x]
        for x in parts:
            if x.rstrip("0123456789") in TENANT_FORBIDDEN or x.lstrip("0123456789") in TENANT_FORBIDDEN:
                return (f"« {x} » est interdit (locataire, invite, guest, user, tenant, vigie) : "
                        "l'identifiant doit être propre au logement, ex. dupont-bien1.")
        if len(parts) < 2 or not any(any(c.isalpha() for c in x) for x in parts):
            return "Forme attendue : nom puis logement, ex. dupont-bien1."
        return None

    def step_users(self):
        users = self.ha.call("config/auth/list")
        by_name = {(u.get("username") or "").casefold(): u for u in users if u.get("username")}
        persons = self.ha.call("person/list")
        person_users = {p.get("user_id") for p in (persons.get("storage") or []) + (persons.get("config") or [])}
        tenant = PROFILES[self.profile]["tenant"]
        family = PROFILES[self.profile]["family"]
        wanted: list[dict] = []
        present = [u for u in users if u.get("username") and not u.get("system_generated")]
        current = ", ".join(f"{u['name']} ({u['username']})" for u in present) or "aucun"
        last = [] if not family else [p for p in self.conf.get("people", [])
                                      if p.get("username", "").casefold() not in by_name]
        if last:
            liste = "\n".join(f"  • {p['name']} ({p['username']}{', admin' if p.get('admin') else ''})" for p in last)
            if self.ui.yesno("people.reuse", "Mêmes personnes ?",
                             f"Comptes déjà présents : {current}\n\n"
                             f"Lors d'une instance précédente, tu as créé :\n{liste}\n\n"
                             "Créer les mêmes comptes ici (mêmes identifiants) ?", default=True):
                wanted += [dict(p, person=True) for p in last]
        renewable = [u for u in present if not u.get("is_owner") and u["username"].casefold() not in RESERVED_USERNAMES]
        while renewable and self.ui.yesno("people.renew", "Mot de passe perdu ?",
                                          f"Comptes déjà présents : {current}\n\n"
                                          "Donner un nouveau mot de passe à l'un d'eux (mot de passe perdu ou jamais vu) ?",
                                          default=False):
            if not self.me.get("is_owner"):
                self.ui.error_box("people.renew", "Impossible", "Seul le compte propriétaire peut changer le mot de passe "
                                  "d'un autre compte : relance le script avec ton compte.")
                break
            who = self.ui.menu("people.renew.who", "Quel compte ?", "Nouveau mot de passe pour :",
                               [(u["username"], f"{u['name']} ({u['username']})") for u in renewable])
            u = next(x for x in renewable if x["username"] == who)
            pwd = gen_password()
            self.ha.call("config/auth_provider/homeassistant/admin_change_password", user_id=u["id"], password=pwd)
            item = (f"{u['name']} — identifiant : {u['username']} (nouveau)", pwd)
            self.secrets_out.append(item)
            self.reveal([item], "secret")
        taken = set(by_name) | {w["username"] for w in wanted}
        first = True
        while self.ui.yesno("people.add", "Comptes",
                            f"Comptes déjà présents : {current}"
                            + (f"\nÀ créer : {', '.join(w['username'] for w in wanted)}" if wanted else "")
                            + ("\n\nAjouter le compte du locataire ?" if tenant and first else "\n\nAjouter une personne ?"),
                            default=first and not wanted and (tenant or len(present) <= 1)):
            p = self.ask_person(tenant, taken)
            wanted.append(p)
            taken.add(p["username"])
            first = False
        if family:
            known = {p["username"]: p for p in self.conf.get("people", [])}
            for w in wanted:
                known[w["username"]] = {k: w[k] for k in ("name", "username", "admin", "local_only") if k in w}
            self.conf["people"] = list(known.values())
        if "ha_mcp" in self.steps and PROFILES[self.profile]["mcp"] != "jamais":
            claude_user = self.conf.get("claude_username", "claude")
            if claude_user.casefold() not in by_name:
                claude_user = self.ui.ask("claude_username", "Compte pour claude.ai",
                                          "Identifiant du compte que claude.ai utilisera pour se connecter\n"
                                          "(tu le saisiras en ajoutant le connecteur) :",
                                          default=claude_user, validate=lambda v: self.check_username(v) or (
                                              "Déjà pris." if v in taken or v in RESERVED_USERNAMES else None))
            self.conf["claude_username"] = claude_user
            cpwd, cgiven = self.account_password("claude_password", claude_user)
            spwd, sgiven = self.account_password("ha_mcp_password", "ha-mcp")
            wanted.append({"name": "Claude", "username": claude_user, "admin": True, "local_only": False,
                           "person": False, "show": True, "enforce": True,
                           "password": cpwd, "given": cgiven})
            wanted.append({"name": "HA-MCP Server", "username": "ha-mcp", "admin": True, "local_only": True,
                           "person": False, "show": False, "service": True, "enforce": True,
                           "password": spwd, "given": sgiven})
        self.save_conf()
        made, kept, shown = [], [], False
        for w in wanted:
            created, user_id = self.ensure_account(w, by_name)
            (made if created else kept).append(w["username"])
            shown = shown or (created and w.get("show", True) and not w.get("given") and not w.get("service"))
            if w.get("person") and user_id not in person_users:
                self.ha.call("person/create", name=w["name"], user_id=user_id)
        if shown and not self.ui.scripted:
            self.todo("Donne à chacun son mot de passe provisoire (écran suivant) ; il le changera dans son profil.")
        return f"créés : {', '.join(made) or 'aucun'} ; déjà là : {', '.join(kept) or 'aucun'}"

    def ensure_account(self, w: dict, by_name: dict | None = None) -> tuple[bool, str]:
        """Crée le compte `w` s'il manque. Compte technique (`enforce`) déjà présent : droits remis comme attendu
        (administrateur ou non, réseau local seulement ou non) et, si le mot de passe vient des réponses, il est
        remis à cette valeur (le compte propriétaire seul le peut). Renvoie (créé, user_id)."""
        if by_name is None:
            by_name = {(u.get("username") or "").casefold(): u for u in self.ha.call("config/auth/list")
                       if u.get("username")}
        group = "system-admin" if w["admin"] else "system-users"
        existing = by_name.get(w["username"].casefold())
        if existing:
            user_id = existing["id"]
            if w.get("enforce"):
                if existing.get("group_ids") != [group] or bool(existing.get("local_only")) != bool(w["local_only"]) \
                        or existing.get("is_active") is False:
                    self.ha.call("config/auth/update", user_id=user_id, group_ids=[group],
                                 local_only=bool(w["local_only"]), is_active=True)
                    self.ui.ok(f"Compte {w['username']} remis en « {'administrateur' if w['admin'] else 'non administrateur'}"
                               f"{', réseau local seulement' if w['local_only'] else ''} »")
                if w.get("given"):
                    if not self.me.get("is_owner"):
                        raise HAError("users", f"le compte {w['username']} existe : seul le compte propriétaire peut "
                                      "lui remettre le mot de passe donné")
                    self.ha.call("config/auth_provider/homeassistant/admin_change_password", user_id=user_id,
                                 password=w["password"])
                    if w.get("service"):
                        self.service_password = w["password"]
            return False, user_id
        pwd = w.get("password") or gen_password()
        res = self.ha.call("config/auth/create", name=w["name"], group_ids=[group], local_only=bool(w.get("local_only")))
        user_id = res["user"]["id"]
        try:
            self.ha.call("config/auth_provider/homeassistant/create", user_id=user_id,
                         username=w["username"], password=pwd)
        except HAError:
            self.ha.call("config/auth/delete", user_id=user_id)  # pas de compte orphelin
            raise
        if w.get("service"):
            self.service_password = pwd
        elif w.get("show", True) and not w.get("given"):
            item = (f"{w['name']} — identifiant : {w['username']}", pwd)
            self.secrets_out.append(item)
            self.reveal([item], "secret")
        return True, user_id

    # -- compte lu par la centrale --
    def step_liaison_central(self):
        """Compte liaison-central : non administrateur, réseau local seulement, sans personne. La centrale s'en sert
        pour lire cette instance (Remote Home Assistant). Mot de passe lu dans les réponses quand Vigie lance."""
        pwd, given = self.account_password("liaison_central_password", LIAISON_CENTRAL)
        w = {"name": "Liaison Centrale", "username": LIAISON_CENTRAL, "admin": False, "local_only": True,
             "person": False, "show": True, "enforce": True, "password": pwd, "given": given}
        created, _ = self.ensure_account(w)
        return (f"{LIAISON_CENTRAL} {'créé' if created else 'déjà là, vérifié'} "
                "(non administrateur, réseau local seulement)")

    # -- apps (add-ons) --
    def store_addon(self, base_slug: str, repo_urls: list[str] | None = None) -> dict:
        def find():
            store = self.ha.supervisor("GET", "/store", timeout=60)
            for a in store.get("addons") or []:
                slug = a.get("slug", "")
                if slug == base_slug or slug.endswith("_" + base_slug):
                    if a.get("installed") or not repo_urls or self._repo_match(store, a.get("repository"), repo_urls):
                        return a
            return None
        a = find()
        if a:
            return a
        for url in repo_urls or []:
            try:
                self.ha.supervisor("POST", "/store/repositories", {"repository": url}, timeout=120)
            except HAError as e:
                if "already" not in e.message.lower() and "exist" not in e.message.lower():
                    self.ui.warn(f"dépôt {url} : {e.message}")
                    continue
            a = find()
            if a:
                return a
        raise HAError("store", f"app « {base_slug} » introuvable dans la boutique")

    @staticmethod
    def _repo_match(store: dict, repo_slug, urls: list[str]) -> bool:
        for r in store.get("repositories") or []:
            if r.get("slug") == repo_slug:
                src = (r.get("source") or r.get("url") or "").rstrip("/").lower()
                return any(src == u.rstrip("/").lower() for u in urls)
        return False

    def ensure_addon(self, base_slug: str, label: str, repo_urls=None, options: dict | None = None,
                     start: bool = True, boot: str | None = "auto") -> dict:
        a = self.store_addon(base_slug, repo_urls)
        slug = a["slug"]
        if not a.get("installed"):
            self.ui.say(f"Installation de l'app {label}…")
            self.ha.supervisor("POST", f"/store/addons/{slug}/install", {"background": True}, timeout=60)
            deadline = time.time() + 900
            while True:
                info = self.ha.supervisor("GET", f"/addons/{slug}/info")
                if info.get("version"):
                    break
                if time.time() > deadline:
                    raise HAError("timeout", f"installation de {label} trop longue")
                time.sleep(5)
            self.ui.ok(f"{label} installée")
        info = self.ha.supervisor("GET", f"/addons/{slug}/info")
        body = {}
        if options is not None:
            merged = dict(info.get("options") or {})
            merged.update(options)
            if merged != (info.get("options") or {}):
                body["options"] = merged
        if boot and info.get("boot") != boot:
            body["boot"] = boot
        if boot == "auto" and info.get("watchdog") is False:
            body["watchdog"] = True
        if body:
            self.ha.supervisor("POST", f"/addons/{slug}/options", body)
        if start:
            if info.get("state") == "started" and "options" in body:
                self.ha.supervisor("POST", f"/addons/{slug}/restart", timeout=180)
            elif info.get("state") != "started":
                self.ha.supervisor("POST", f"/addons/{slug}/start", timeout=180)
        return self.ha.supervisor("GET", f"/addons/{slug}/info")

    # -- boutique : Marketplace intégrée (HA 2026.11+) ou HACS (avant) --
    def store_kind(self) -> str:
        if not hasattr(self, "_store_kind"):
            self._store_kind = "marketplace" if self.ha.has_integration("marketplace") else "hacs"
        return self._store_kind

    def step_store(self):
        """Facultative : sans validation GitHub, l'installation continue et le note dans le récapitulatif."""
        try:
            if self.store_kind() == "marketplace":
                return self.marketplace_ready()
            return self.legacy_hacs()
        except GitHubPending as e:
            self.todo(str(e))
            raise StepSkipped(str(e))

    def marketplace_ready(self) -> str:
        deadline = time.time() + 600
        shown = 0.0
        info = {}
        while time.time() < deadline:
            loaded = [e for e in self.ha.entries("marketplace") if e.get("state") == "loaded"]
            if loaded:
                try:
                    info = self.ha.call("marketplace/info")
                except HAError:
                    info = {}
                if info.get("disabled_reason"):
                    raise HAError("marketplace", f"Marketplace désactivée : {info['disabled_reason']}")
                if info.get("stage") == "running" and self.ha.call("marketplace/repositories/list", wait=60):
                    break
            elif any(e.get("disabled_by") for e in self.ha.entries("marketplace")):
                raise HAError("marketplace", "Marketplace désactivée dans Paramètres → Intégrations")
            if time.time() - shown > 30:
                self.ui.say("… la Marketplace charge son catalogue")
                shown = time.time()
            time.sleep(5)
        else:
            raise HAError("marketplace", "catalogue de la Marketplace non chargé en 10 min (accès Internet de la VM ?)")
        if not info.get("warning_accepted"):
            if not self.ui.yesno("store_warning", "Marketplace",
                                 "La Marketplace (l'ancien HACS, intégré à Home Assistant) installe du code "
                                 "communautaire que Home Assistant ne vérifie pas.\n\n"
                                 "Accepter cet avertissement pour ton compte ?\n"
                                 "(Nécessaire pour installer HA-MCP et Remote Home Assistant.)"):
                raise StepSkipped("avertissement de la Marketplace non accepté")
            self.ha.call("marketplace/warning/accept")
        gh = "GitHub relié" if info.get("github_connected") else "GitHub non relié (inutile pour le catalogue)"
        return f"Marketplace prête, {gh}"

    def legacy_hacs(self) -> str:
        if not self.ha.has_integration("hacs"):
            a = self.ensure_addon("get", "Get HACS", [HACS_ADDONS_REPO], start=False, boot=None)
            slug = a["slug"]
            self.ui.say("Téléchargement de HACS par l'app Get HACS…")
            self.ha.supervisor("POST", f"/addons/{slug}/start", timeout=180)
            deadline = time.time() + 300
            while time.time() < deadline:
                time.sleep(4)
                if self.ha.supervisor("GET", f"/addons/{slug}/info").get("state") != "started":
                    break
            self.ha.restart("chargement de HACS")
            if not self.ha.has_integration("hacs"):
                raise HAError("hacs", "HACS n'a pas été posé : ouvre le journal de l'app Get HACS")
        if not self.ha.entries("hacs"):
            r = self.ha.flow_start("hacs")
            if r.get("type") == "abort":
                raise HAError("hacs", f"assistant interrompu : {r.get('reason')}")
            fid = r["flow_id"]
            if r.get("type") == "form" and r.get("step_id") == "user":
                r = self.ha.flow_step(fid, {"acc_logs": True, "acc_addons": True, "acc_untested": True,
                                            "acc_disable": True})
            self.github_device(fid, r, lambda: bool(self.ha.entries("hacs")), "HACS")
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                if self.ha.call("hacs/info").get("stage") == "running" and \
                        self.ha.call("hacs/repositories/list", wait=60):
                    return "HACS installé et relié à GitHub"
            except HAError:
                pass
            time.sleep(5)
        raise HAError("hacs", "catalogue HACS non chargé en 10 min")

    def github_device(self, fid: str, r: dict, done, who: str):
        """Fait suivre le code GitHub à saisir, attend l'autorisation. Sans validation (lancé par Vigie sans
        github_attendre, ou délai dépassé) : GitHubPending, l'installation continue."""
        pending = (f"Relier {who} à GitHub : Paramètres → Appareils et services → {who.removeprefix('la ')} → Reconfigurer "
                   "(code à saisir sur github.com/login/device), puis relancer ha-bootstrap pour finir.")
        if self.ui.scripted and not self.ui.yesno("github_attendre", "GitHub",
                                                  "Attendre la validation GitHub (code sur github.com) ?",
                                                  default=False):
            self.ha.flow_abort(fid)
            raise GitHubPending(pending)
        try:
            if not r or r.get("type") not in ("progress", "progress_done"):
                raise HAError("github", f"étape inattendue : {r}")
            ph = r.get("description_placeholders") or {}
            code, url = ph.get("code", "?"), ph.get("url", "https://github.com/login/device")
            print(f"\n   \033[1;33mCode GitHub : {code}\033[0m   ({url})\n", flush=True)
            self.ui.info("github_code", f"Relier {who} à GitHub (1 min)",
                         f"1. Ouvre {url}\n   (connecté avec ton compte GitHub)\n"
                         f"2. Saisis le code :   {code}\n3. Clique « Authorize ».\n\n"
                         "Puis valide ici : le script vérifie tout seul.")
            deadline = time.time() + 900
            while time.time() < deadline:
                r = self.ha.flow_step(fid)
                if r is None or r.get("type") == "create_entry" or \
                        (r.get("type") == "abort" and r.get("reason") in ("reconfigure_successful", "reauth_successful")):
                    break
                if r.get("type") == "progress_done":
                    r = self.ha.flow_step(fid, {})
                    continue
                if r.get("type") == "abort":
                    raise HAError("github", f"GitHub a refusé : {r.get('reason')}")
                time.sleep(4)
            if not done():
                raise GitHubPending(pending)
        except Exception:
            self.ha.flow_abort(fid)
            raise
        self.ui.ok(f"GitHub relié à {who}")

    def marketplace_github(self):
        if self.ha.call("marketplace/info").get("github_connected"):
            return
        fid = self.ha.call("marketplace/github/connect")["flow_id"]
        r = self.ha.flow_step(fid)
        if r and r.get("type") == "form":
            r = self.ha.flow_step(fid, {})
        self.github_device(fid, r, lambda: self.ha.call("marketplace/info").get("github_connected"), "la Marketplace")

    def store_install(self, names: list[str], category: str = "integration") -> str:
        """Installe le premier dépôt trouvé parmi `names` (catalogue, puis ajout en dépôt personnalisé)."""
        mk = self.store_kind() == "marketplace"
        pre = "marketplace" if mk else "hacs"

        def lookup():
            for r in self.ha.call(f"{pre}/repositories/list", wait=60) or []:
                if (r.get("full_name") or "").lower() in [n.lower() for n in names]:
                    return r
            return None
        repo = lookup()
        if not repo:
            if mk:
                self.marketplace_github()  # un dépôt personnalisé exige GitHub relié
            try:
                self.ha.call(f"{pre}/repositories/add", repository=names[-1], category=category, wait=120)
            except HAError as e:
                if e.code != "repository_exists":
                    raise
            for _ in range(30):
                repo = lookup()
                if repo:
                    break
                time.sleep(2)
        if not repo:
            raise HAError("store", f"{names[-1]} introuvable dans la boutique")
        if repo.get("installed"):
            return f"{repo['full_name']} déjà installé ({repo.get('installed_version')})"
        self.ui.say(f"Installation de {repo['full_name']}…")
        for attempt in (1, 2):
            try:
                if mk:
                    self.ha.call("marketplace/repository/install", repository=str(repo["id"]), wait=600)
                else:
                    self.ha.call("hacs/repository/download", repository=str(repo["id"]), wait=600)
                break
            except HAError as e:
                if mk and e.code == "github_rate_limited" and attempt == 1:
                    self.ui.warn("GitHub limite les téléchargements anonymes : on relie la Marketplace à ton compte GitHub")
                    self.marketplace_github()
                    continue
                raise
        self.need_restart = True
        return f"{repo['full_name']} installé"

    def require_store(self):
        if self.store_kind() == "marketplace":
            if not self.ha.call("marketplace/info").get("warning_accepted"):
                raise StepSkipped("Marketplace pas prête (étape Boutique)")
        elif not self.ha.entries("hacs"):
            raise StepSkipped("HACS n'est pas en place")

    # -- téléchargements groupés, puis un seul redémarrage --
    def step_downloads(self):
        out, pending = [], False
        for sid, dom, names in (("ha_mcp", "ha_mcp_tools", HA_MCP_REPOS), ("remote_ha", "remote_homeassistant",
                                                                             [REMOTE_HA_REPO])):
            if sid not in self.steps or self.ha.has_integration(dom):
                continue
            try:
                self.require_store()
                out.append(self.store_install(names))
            except (GitHubPending, StepSkipped) as e:   # boutique facultative : on continue sans cette intégration
                self.todo(f"{names[0]} non installé : {e}", sid)
                out.append(f"{names[0]} : en attente de la boutique")
                pending = True
        if "acces_distant" in self.steps:
            out.append(self.install_acces_distant())
        if pending:   # noté « à faire » ; le redémarrage prévu pour le reste a lieu quand même
            raise StepSkipped("; ".join(out))
        return "; ".join(out) or "rien à télécharger"

    def install_acces_distant(self) -> str:
        token = self.vault.get("github_token")
        while True:
            if not token:
                token = self.ui.ask("github_token", "Jeton GitHub",
                                    f"Le dépôt {ACCES_DISTANT_REPO} est privé.\n\n"
                                    "Colle le jeton GitHub « fine-grained » en lecture seule sur ce dépôt\n"
                                    "(fourni par l'auteur de l'intégration).\n\n"
                                    "GitHub → Settings → Developer settings → Fine-grained tokens.",
                                    secret=True)
            s, p = http("GET", f"{GITHUB_API}/repos/{ACCES_DISTANT_REPO}/commits/main",
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
            if s == 200:
                break
            self.ui.error_box("github_token", "Jeton refusé",
                              f"GitHub refuse ce jeton (HTTP {s}) : expiré, ou sans accès à {ACCES_DISTANT_REPO}.")
            token = None
            self.vault.pop("github_token", None)
        self.remember_secret("github_token", token, "le jeton GitHub (lecture seule)")
        sha = (p.get("sha") or "")[:7]
        out = self.file_editor_python(REMOTE_INSTALLER, {"token": token, "repo": ACCES_DISTANT_REPO,
                                                         "ref": "main", "component": "acces_distant",
                                                         "api": GITHUB_API})
        if not out.get("ok"):
            raise HAError("acces_distant", out.get("error", "échec"))
        if out.get("unchanged"):
            return f"Accès distant {out.get('version')} déjà à jour"
        self.need_restart = True
        prev = f" (ancienne {out['previous']} gardée en .acces_distant_precedent)" if out.get("previous") else ""
        return f"Accès distant {out.get('version')} posé, commit {sha}{prev}"

    def file_editor_python(self, code: str, params: dict, prive: bool = False) -> dict:
        """Lance `code` dans l'app File editor avec `params`. `prive` : paramètres écrits dans un dossier 700, le
        fichier passé en 600 avant le lancement, lu puis effacé par le programme lui-même (étape « vigie »)."""
        info = self.ensure_addon("configurator", "File editor", start=True, boot="auto")
        entry = info.get("ingress_entry") or info.get("ingress_url")
        if not entry:
            raise HAError("file_editor", "accès ingress du File editor introuvable")
        entry = entry.rstrip("/")
        for _ in range(30):
            if self.ha.supervisor("GET", f"/addons/{info['slug']}/info").get("state") == "started":
                break
            time.sleep(2)
        sess = self.ha.supervisor("POST", "/ingress/session")
        session = sess.get("session")
        LOG.hide(session)
        headers = {"Cookie": f"ingress_session={session}"}

        def post(path: str, form: dict, timeout=60):
            for _ in range(10):
                s, p = http("POST", f"{self.ha.base}{entry}{path}", form=form, headers=headers,
                            local=True, timeout=timeout)
                if s == 200 and isinstance(p, dict):
                    return p
                if s in (502, 503):  # app encore en démarrage
                    time.sleep(3)
                    continue
                raise HAError("file_editor", f"{path} : HTTP {s}")
            raise HAError("file_editor", "File editor ne répond pas")
        # dossier de configuration vu par l'app : /homeassistant (récent) ou /config (ancien)
        root = None
        try:
            if prive:
                for cand in ("/homeassistant", "/config"):
                    r = post("/api/exec_command", {"command": f"mkdir -m 700 {cand}/.hab_prive"})
                    if not r.get("error") and not r.get("returncode"):
                        root = cand
                        break
                    post("/api/exec_command", {"command": f"rm -rf {cand}/.hab_prive"})
                    r = post("/api/exec_command", {"command": f"mkdir -m 700 {cand}/.hab_prive"})
                    if not r.get("error") and not r.get("returncode"):
                        root = cand
                        break
                if root is None:
                    raise HAError("file_editor", "dossier privé des paramètres impossible à créer")
                fparams = f"{root}/.hab_prive/params.json"
                p = post("/api/save", {"filename": fparams, "text": json.dumps(params)})
                if p.get("error"):
                    raise HAError("file_editor", p.get("message", "écriture refusée"))
                r = post("/api/exec_command", {"command": f"chmod 600 {fparams}"})
                if r.get("error") or r.get("returncode"):
                    raise HAError("file_editor", "paramètres impossibles à protéger (chmod 600)")
            else:
                for cand in ("/homeassistant", "/config"):
                    p = post("/api/save", {"filename": f"{cand}/.hab_params.json", "text": json.dumps(params)})
                    if not p.get("error"):
                        root = cand
                        break
                else:
                    raise HAError("file_editor", p.get("message", "écriture refusée"))
            p = post("/api/save", {"filename": f"{root}/.hab_helper.py", "text": code})
            if p.get("error"):
                raise HAError("file_editor", p.get("message", "écriture refusée"))
            res = post("/api/exec_command", {"command": f"python3 {root}/.hab_helper.py", "timeout": "150"}, timeout=180)
        finally:
            if root:
                post("/api/exec_command", {"command": f"rm -f {root}/.hab_helper.py {root}/.hab_params.json"})
                if prive:
                    post("/api/exec_command", {"command": f"rm -rf {root}/.hab_prive"})
        if res.get("error"):
            raise HAError("file_editor", res.get("message", "commande refusée"))
        lines = [l for l in (res.get("stdout") or "").strip().splitlines() if l.startswith("{")]
        if not lines:
            raise HAError("file_editor", f"aucun résultat : {LOG.clean(res.get('stderr') or '')[-300:]}")
        return json.loads(lines[-1])

    # -- point de redémarrage (+ proxy inverse pour le tunnel) --
    def restart_point(self):
        want_proxy = "cloudflare" in self.steps
        if want_proxy:
            changed = self.ensure_reverse_proxy()
            if changed:
                self.need_restart = False
                return "proxy inverse autorisé (redémarré)"
        if self.need_restart:
            self.ha.restart("nouvelles intégrations")
            self.need_restart = False
            return "redémarré"
        return "aucun redémarrage nécessaire"

    def ensure_reverse_proxy(self) -> bool:
        """Autorise le proxy Cloudflared (172.30.33.0/24). True si un redémarrage a eu lieu."""
        try:
            cur = self.ha.call("http/config")
        except HAError as e:
            if e.code == "unknown_command":
                raise HAError("http", "Home Assistant trop ancien pour régler le proxy sans YAML : fais d'abord la mise à jour")
            raise
        if cur.get("pending") and not cur["pending"].get("error"):
            # un essai précédent attend sa confirmation
            pend = cur["pending"]
            if pend.get("use_x_forwarded_for") and DOCKER_NET in (pend.get("trusted_proxies") or []):
                self.ha.call("http/config/promote")
                self.ui.ok("Réglage du proxy confirmé")
                return False
        stable = cur.get("stable") or {}
        if stable.get("use_x_forwarded_for") and DOCKER_NET in (stable.get("trusted_proxies") or []):
            return False
        allowed = ("server_host", "server_port", "ssl_certificate", "ssl_peer_certificate", "ssl_key",
                   "cors_allowed_origins", "use_x_forwarded_for", "trusted_proxies", "login_attempts_threshold",
                   "ip_ban_enabled", "ssl_profile", "use_x_frame_options")
        base = stable or cur.get("default") or {}
        new = {k: v for k, v in base.items() if k in allowed}
        new.setdefault("server_port", 8123)
        new["use_x_forwarded_for"] = True
        new["trusted_proxies"] = sorted(set((new.get("trusted_proxies") or []) + [DOCKER_NET]))
        self.ui.say("Autorisation du proxy Cloudflared (Home Assistant redémarre)…")
        self.ha.ws_connect()
        res = self.ha.call("http/config/configure", config=new)
        if res.get("restart"):
            self.ha.wait_ws_drop()
            self.ha.wait_up(what="le redémarrage")
        after = self.ha.call("http/config")
        pend = after.get("pending")
        if pend and pend.get("error"):
            raise HAError("http", f"réglage refusé au démarrage : {pend.get('error_message') or pend.get('error')}")
        if pend:
            self.ha.call("http/config/promote")
        self.ui.ok("Proxy Cloudflared autorisé et confirmé")
        return True

    # -- Vigie --
    def vigie_params(self) -> dict:
        """Adresse, jeton et vérification du certificat, demandés une fois (HAB_ANSWERS quand Vigie lance le script).
        Le jeton n'est jamais gardé sur ce serveur, jamais en argument ni au journal."""
        if getattr(self, "vigie", None):
            return self.vigie

        def check(v):
            v = v.rstrip("/")
            if not VIGIE_URL_RE.match(v):
                return "Forme attendue : https://vigie.exemple.fr (https, sans chemin)."
            try:
                port = urllib.parse.urlparse(v).port
            except ValueError:
                return "Port invalide."
            return None if port is None or 0 < port < 65536 else "Port invalide."
        url = self.ui.ask("vigie_url", "Vigie", "Adresse de Vigie (https, sans chemin), donnée par Vigie :",
                          validate=check).rstrip("/")
        token = self.ui.ask("vigie_token", "Vigie", "Jeton de ce Home Assistant, donné par Vigie :", secret=True)
        verify = self.ui.yesno("vigie_verify_ssl", "Vigie", "Vérifier le certificat de Vigie ?\n\n"
                               "Réponds « Non » seulement si Vigie a un certificat auto-signé.", default=True)
        host = urllib.parse.urlparse(url).hostname or ""
        for v in (url, host, token):
            LOG.hide(v)
        self.vigie = {"url": url, "token": token, "verify": bool(verify), "host": host}
        return self.vigie

    def vigie_propre(self, text: str) -> str:
        """Message d'erreur sans jeton ni adresse (ligne JSON de fin d'étape)."""
        p = getattr(self, "vigie", None) or {}
        text = str(text)
        for v in sorted((x for x in (p.get("token"), p.get("url"), p.get("host")) if x), key=len, reverse=True):
            text = text.replace(v, "•••")
        text = LOG.clean(text)
        text = re.sub(r"https?://\S+", "•••", text)
        text = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b", "•••", text)
        return " ".join(text.split())[:300] or "échec"

    @staticmethod
    def vigie_ligne(**kw):
        """Ligne JSON fermée lue par Vigie : {"etape": "vigie", "ok": …, "version"/"deja" ou "erreur"}."""
        print(json.dumps({"etape": "vigie", **kw}, ensure_ascii=True, separators=(",", ":")), flush=True)

    def step_vigie(self):
        try:
            version, deja, entree = self._vigie()
        except Exception as e:  # noqa: BLE001 — la ligne d'échec part toujours, puis l'erreur suit son cours
            msg = e.message if isinstance(e, HAError) and e.code == "vigie" else (str(e) or e.__class__.__name__)
            self.vigie_ligne(ok=False, erreur=self.vigie_propre(msg))
            self.vigie = None          # « Réessayer » redemande adresse, jeton et certificat (un jeton refusé se corrige)
            raise
        self.vigie_ligne(ok=True, version=version, deja=deja)
        return (f"intégration Vigie {version} " + ("déjà posée" if deja else "posée")) + f", {entree}"

    def _vigie(self) -> tuple[str, bool, str]:
        p = self.vigie_params()
        self.ui.say("Pose de l'intégration Vigie par le File editor (téléchargée depuis Vigie, vérifiée)…")
        out = self.file_editor_python(VIGIE_PROGRAMME, {"url": p["url"], "token": p["token"], "verify": p["verify"]},
                                      prive=True)
        if not out.get("ok"):
            raise HAError("vigie", str(out.get("erreur") or "échec de la pose"))
        version, deja = str(out.get("version") or ""), out.get("deja") is True
        if deja:
            self.ui.ok(f"Intégration Vigie {version} déjà posée")
        else:
            prev = f" (ancienne {out['avant']} gardée en .vigie-precedent)" if out.get("avant") else ""
            self.ui.ok(f"Intégration Vigie {version} posée{prev}")
        if not deja or not self.ha.has_integration("vigie"):
            self.ha.restart("intégration Vigie")
            if not self.ha.has_integration("vigie"):
                raise HAError("vigie", "intégration posée mais non chargée après le redémarrage")
        present = [e for e in self.ha.entries("vigie") if e.get("source") != "ignore"]
        if present:
            self.ui.ok("Intégration Vigie déjà ajoutée : rien changé")
            return version, deja, "déjà ajoutée"
        flow = self.ha.flow_start("vigie")
        if flow.get("type") == "abort":
            if flow.get("reason") == "already_configured":
                return version, deja, "déjà ajoutée"
            raise HAError("vigie", f"ajout refusé ({flow.get('reason')})")
        if flow.get("type") != "form" or flow.get("step_id") != "user":
            self.ha.flow_abort(flow.get("flow_id", ""))
            raise HAError("vigie", "formulaire d'ajout inattendu")
        res = self.ha.flow_step(flow["flow_id"], {"url": p["url"], "token": p["token"], "verify_ssl": p["verify"]})
        if res and res.get("type") == "create_entry":
            self.ui.ok("Intégration Vigie ajoutée")
            return version, deja, "ajoutée"
        if res and res.get("type") == "abort" and res.get("reason") == "already_configured":
            return version, deja, "déjà ajoutée"
        err = ((res or {}).get("errors") or {}).get("base")
        self.ha.flow_abort((res or flow).get("flow_id", flow.get("flow_id", "")))
        raise HAError("vigie", {"invalid_auth": "ajout refusé : jeton refusé par Vigie",
                                "cannot_connect": "ajout refusé : Vigie injoignable depuis Home Assistant"}.get(
            err, f"ajout refusé ({err or (res or {}).get('reason') or (res or {}).get('type')})"))

    # -- HA-MCP --
    def step_ha_mcp(self):
        if not self.ha.has_integration("ha_mcp_tools"):
            raise StepSkipped("intégration HA-MCP absente (étape HACS ?)")
        entries = self.mcp_server_entries()
        if not entries:
            pwd = getattr(self, "service_password", None)
            if not pwd:
                users = self.ha.call("config/auth/list")
                svc = next((u for u in users if (u.get("username") or "") == "ha-mcp"), None)
                if not svc:
                    raise HAError("ha_mcp", "compte de service ha-mcp absent : coche l'étape Comptes")
                if not svc.get("local_only") or "system-admin" not in (svc.get("group_ids") or []):
                    raise HAError("ha_mcp", "le compte ha-mcp existe mais n'est pas « administrateur, accès local "
                                  "seulement » : corrige-le dans Paramètres → Personnes, puis Réessayer")
                if not self.me.get("is_owner"):
                    raise HAError("ha_mcp", "seul le compte propriétaire peut renouveler le mot de passe du compte "
                                  "ha-mcp : relance le script avec ton compte")
                pwd = gen_password()
                self.ha.call("config/auth_provider/homeassistant/admin_change_password", user_id=svc["id"], password=pwd)
            r = self.ha.flow_start("ha_mcp_tools")
            fid = r.get("flow_id")
            try:
                if r.get("type") == "menu":
                    r = self.ha.flow_step(fid, {"next_step_id": "server"})
                if r.get("type") == "abort":
                    raise HAError("ha_mcp", f"refus : {r.get('reason')}")
                if r.get("type") != "form":
                    raise HAError("ha_mcp", f"étape inattendue : {r}")
                r = self.ha.flow_step(fid, {"admin_username": "ha-mcp", "admin_password": pwd,
                                            "remote_access": "ha_auth", "bind_host": "127.0.0.1"})
                if not r or r.get("type") != "create_entry":
                    raise HAError("ha_mcp", f"création refusée : {(r or {}).get('errors') or r}")
            except Exception:
                if fid:
                    self.ha.flow_abort(fid)
                raise
            self.ui.ok("Serveur HA-MCP créé (connexion Home Assistant pour claude.ai)")
            entries = self.mcp_server_entries()
        entry = entries[0]
        extra = ""
        if not any(e["entry_id"] != entry["entry_id"] for e in self.ha.entries("ha_mcp_tools")):
            # entrée « File & YAML Tools » : lecture des fichiers et du YAML par Claude
            r = self.ha.flow_start("ha_mcp_tools")
            fid = r.get("flow_id")
            try:
                if r.get("type") == "menu":
                    r = self.ha.flow_step(fid, {"next_step_id": "tools"})
                if r and r.get("type") == "form":
                    r = self.ha.flow_step(fid, {})
                if r and r.get("type") == "create_entry":
                    extra = " + outils fichiers/YAML"
                elif r and r.get("type") == "abort" and r.get("reason") == "already_configured":
                    pass
                else:
                    self.ui.warn(f"outils fichiers/YAML non ajoutés : {r}")
            except HAError as e:
                self.ui.warn(f"outils fichiers/YAML non ajoutés : {e.message}")
                if fid:
                    self.ha.flow_abort(fid)
        for _ in range(12):  # le chemin n'existe qu'une fois le serveur démarré
            self.webhook_path = self.mcp_webhook(entry["entry_id"])
            if self.webhook_path:
                break
            time.sleep(5)
        else:
            self.todo("HA-MCP : chemin du webhook non lu ; il est dans Intégrations → HA-MCP Server → Configurer.")
        if self.webhook_path:
            self.conf[f"webhook.{self.instance_slug}"] = self.webhook_path
            self.save_conf()
        return "serveur actif" + extra + (f", chemin {self.webhook_path[:22]}…" if self.webhook_path else "")

    def mcp_server_entries(self) -> list:
        """Entrée « serveur » de HA-MCP (titre d'origine « HA-MCP Server » ; l'autre est « File & YAML Tools »)."""
        return [e for e in self.ha.entries("ha_mcp_tools")
                if "server" in (e.get("title") or "").lower() or "tools" not in (e.get("title") or "").lower()]

    def mcp_webhook(self, entry_id: str) -> str | None:
        s, r = self.ha.req("POST", "/api/config/config_entries/options/flow",
                           json_body={"handler": entry_id, "show_advanced_options": False}, timeout=60)
        if s != 200 or not isinstance(r, dict):
            return None
        try:
            blob = json.dumps(r.get("description_placeholders") or {})
            m = re.search(r"/api/webhook/([A-Za-z0-9_\-]{8,})", blob)
            return f"/api/webhook/{m.group(1)}" if m else None
        finally:
            if r.get("flow_id"):
                self.ha.flow_abort(r["flow_id"], options=True)

    # -- liaisons vers d'autres instances --
    def step_liaisons(self):
        if not self.ha.has_integration("remote_homeassistant"):
            raise StepSkipped("Remote Home Assistant n'est pas installé ici (étape Boutique ?)")
        links = self.conf.setdefault("links", {}).setdefault(self.instance_slug, {})
        local_entries = self.ha.entries("remote_homeassistant")
        titles = {e.get("title", "").removesuffix(" (YAML)") for e in local_entries}
        targets = []
        self.ui.say("Recherche des autres instances (réseau local, ce serveur Proxmox, instances déjà vues)…")
        cands = self.discover_instances()
        add_more = not cands
        if cands:
            items = [(base, label + (" — déjà reliée (cocher pour la refaire)" if label.split(" ·")[0] in titles else ""),
                      label.split(" ·")[0] not in titles and "· VM" not in label)
                     for base, label in cands.items()]
            items.append(("+", "➕ Ajouter une autre adresse…", False))
            picked = self.ui.checklist("liaison.known", "Relier à…",
                                       f"Instances trouvées. Coche celles que {self.instance_name} doit voir.\n"
                                       "Le vrai nom de chacune est vérifié à la connexion.", items)
            add_more = "+" in picked
            targets += [t for t in picked if t != "+"]
        first = True
        while add_more and self.ui.yesno("liaison.add", "Relier à une autre instance",
                            ("Choisies : " + ", ".join(targets) + "\n\n" if targets else "")
                            + ("Ajouter l'adresse d'une instance ?" if first else "Ajouter encore une autre adresse ?"),
                            default=first):
            first = False
            url = self.ui.ask("liaison.url", "Adresse de l'autre instance",
                              "Adresse locale, telle qu'on l'ouvre dans le navigateur\n"
                              "(ex. http://10.20.20.126:8123, ou http://10.10.1.108 si elle est sur le port 80) :",
                              default="http://",
                              validate=lambda v: None if re.match(r"^https?://[^/\s]+$", v) else "Forme attendue : http://10.20.20.126:8123")
            targets.append(url.rstrip("/"))
        if not targets:
            return "aucune nouvelle liaison"
        local_only = self.ui.yesno("liaison.local_only", "Comptes de liaison",
                                   "Les comptes de liaison ne serviront que sur ton réseau local ?\n\n"
                                   "Oui (recommandé) : même avec son jeton, personne ne peut s'en servir depuis Internet.\n"
                                   "Non : seulement si les instances se joignent par Internet.", default=True)
        instances, done = [], []
        for base in targets:
            res = self.link_prepare(base, local_only, titles)
            if res is None:
                continue
            if res.get("already"):
                done.append(f"{res['name']} (déjà reliée)")
                continue
            instances.append(res)
        if not instances:
            return ", ".join(done) or "aucune nouvelle liaison"
        made = self.link_import(instances)
        for inst in instances:
            links[inst["uuid"] or inst["name"]] = {"name": inst["name"], "base": inst["base"], "account": inst["account"],
                                                    "prefix": inst["entity_prefix"]}
        self.save_conf()
        if any(not i.get("keep") for i in instances):
            self.todo(
                "Liaisons créées SANS rien importer (filtre restrictif). Choisis ce que cette instance doit voir : "
                "Paramètres → Intégrations → Remote Home-Assistant → Configurer, ou demande-le à Claude.")
        for i in instances:
            if i.get("keep"):
                self.todo(f"{i['name']} : la liaison utilise maintenant le compte « {i['account']} ». "
                                       f"Si l'ancienne utilisait un autre compte (ex. « Liaison ») sur {i['name']}, "
                                       "son ancien jeton ne sert plus : supprime-le dans le profil de ce compte → Sécurité.")
        self.todo("Couper une liaison : supprime le compte " + ", ".join(
            sorted({f"« {i['account']} » sur {i['name']}" for i in instances})) + " (Paramètres → Personnes → Utilisateurs).")
        return ", ".join(made + done)

    def discover_instances(self) -> dict:
        """{adresse: nom} des autres Home Assistant visibles : mDNS (via Remote HA), Proxmox, déjà vus."""
        found: dict[str, str] = {}
        me = urllib.parse.urlparse(self.ha.base)
        # 1. annoncées sur le réseau (mDNS) : Remote HA ouvre une découverte pour chacune
        try:
            for f in self.ha.call("config_entries/flow/progress") or []:
                if f.get("handler") != "remote_homeassistant" or (f.get("context") or {}).get("source") != "zeroconf":
                    continue
                r = self.ha.flow_step(f["flow_id"]) or {}
                d = {x.get("name"): x.get("default") for x in r.get("data_schema") or [] if isinstance(x, dict)}
                if d.get("host"):
                    scheme = "https" if d.get("secure") else "http"
                    port = d.get("port") or (443 if scheme == "https" else 80)
                    base = f"{scheme}://{d['host']}" + ("" if port in (80, 443) else f":{port}")
                    name = ((f.get("context") or {}).get("title_placeholders") or {}).get("name") or d["host"]
                    found[base] = f"{name} · annoncée sur le réseau"
        except HAError as e:
            LOG.write(f"découverte mDNS : {e}")
        # 2. autres VM de ce serveur Proxmox qui font tourner Home Assistant
        if self.pve.available:
            try:
                for vm in self.pve.vms():
                    if vm["vmid"] == self.vmid or vm["status"] != "running":
                        continue
                    try:
                        ips = self.pve.ips(vm["vmid"])
                    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
                        continue
                    for ip in ips[:2]:
                        base = self.quick_probe(ip)
                        if base and base not in found:
                            found[base] = f"Home Assistant · VM {vm['vmid']} « {vm['name']} » de ce Proxmox"
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                pass
        # 3. instances déjà préparées depuis ce serveur
        for i in self.conf.get("instances", []):
            found.setdefault(i["base"], f"{i['name']} · préparée depuis ce serveur")
        return {b: n for b, n in found.items()
                if urllib.parse.urlparse(b).hostname != me.hostname or urllib.parse.urlparse(b).port != me.port}

    @staticmethod
    def quick_probe(ip: str) -> str | None:
        for base in (f"http://{ip}:8123", f"http://{ip}"):
            try:
                s, txt, _ = http("GET", base + "/auth/providers", local=True, timeout=3, raw=True)
            except NetError:
                continue
            if s == 200 and "homeassistant" in txt:
                return base
        return None

    def link_prepare(self, base: str, local_only: bool, titles: set) -> dict | None:
        """Sur l'autre instance : compte dédié + jeton longue durée. Renvoie la ligne d'import."""
        u = urllib.parse.urlparse(base)
        if not u.port and u.scheme == "http":
            found = self.probe_base(u.hostname)
            base = found or base
            u = urllib.parse.urlparse(base)
        r = HA(base, self.ui)
        try:
            s, txt, _ = http("GET", base + "/auth/providers", local=True, timeout=8, raw=True)
        except NetError as e:
            raise HAError("liaison", f"{base} injoignable depuis ce serveur : {e}")
        if s != 200 or "homeassistant" not in txt:
            raise HAError("liaison", f"{base} n'est pas un Home Assistant (HTTP {s})")
        user = self.ui.ask("liaison.username", f"Connexion à {base}",
                           f"Identifiant d'un administrateur de {base}\n(il sert une seule fois, à créer le compte de liaison) :",
                           default=self.conf.get("owner_username", ""))
        for attempt in range(3):
            pwd = self.ui.ask("liaison.password", f"Connexion à {base}", f"Mot de passe de {user} sur {base} :", secret=True)
            res = r.login(user, pwd, mfa_code=lambda: self.ui.ask("liaison.mfa", "Double authentification",
                                                                   f"Code à 6 chiffres pour {base} :"))
            if res is None:
                break
            self.ui.error_box("liaison.password", "Connexion refusée", f"{base} refuse la connexion ({res}).")
        else:
            raise HAError("liaison", f"connexion impossible à {base}")
        try:
            me = r.call("auth/current_user")
            if not me.get("is_admin"):
                raise HAError("liaison", f"{user} n'est pas administrateur de {base}")
            name = r.config().get("location_name") or base
            keep = None
            if name in titles:
                if not self.ui.yesno("liaison.replace", f"« {name} » est déjà reliée",
                                     f"Cette instance a déjà une liaison « {name} ».\n\n"
                                     f"La refaire vers {base}, avec un compte dédié et un jeton neuf ?\n"
                                     "Sa liste blanche, son préfixe et ses réglages sont gardés à l'identique\n"
                                     "(les entités gardent leurs noms : rien ne casse dans les tableaux de bord).",
                                     default=False):
                    return {"name": name, "already": True}
                entry = next(e for e in self.ha.entries("remote_homeassistant")
                             if e.get("title", "").removesuffix(" (YAML)") == name)
                keep = self.read_rha_options(entry["entry_id"])
            uuid = self.instance_uuid(r)
            if not uuid:
                uuid = self.link_enable_remote(r, base, name)
            if uuid and uuid == getattr(self, "uuid", None):
                raise HAError("liaison", f"{base} est cette instance elle-même")
            account = f"liaison-{self.instance_slug}"[:32].rstrip("-")
            users = r.call("config/auth/list")
            existing = next((x for x in users if (x.get("username") or "").casefold() == account), None)
            lpwd = gen_password(24)
            if existing:
                if not me.get("is_owner"):
                    raise HAError("liaison", f"le compte {account} existe déjà sur {name} : seul son propriétaire peut le "
                                  "renouveler (connecte-toi avec le compte propriétaire)")
                r.call("config/auth_provider/homeassistant/admin_change_password", user_id=existing["id"], password=lpwd)
            else:
                created = r.call("config/auth/create", name=f"Liaison {self.instance_name}",
                                 group_ids=["system-users"], local_only=local_only)
                try:
                    r.call("config/auth_provider/homeassistant/create", user_id=created["user"]["id"],
                           username=account, password=lpwd)
                except HAError:
                    r.call("config/auth/delete", user_id=created["user"]["id"])
                    raise
            t = HA(base, self.ui)
            res = t.login(account, lpwd)
            if res is not None:
                raise HAError("liaison", f"le compte {account} ne peut pas se connecter à {name} ({res})")
            client_name = f"Remote HA ({self.instance_name})"
            for tk in t.call("auth/refresh_tokens") or []:  # jetons d'un essai précédent : retirés
                if tk.get("type") == "long_lived_access_token" and tk.get("client_name") == client_name:
                    t.call("auth/delete_refresh_token", refresh_token_id=tk["id"])
            token = t.call("auth/long_lived_access_token", client_name=client_name, lifespan=3650)
            LOG.hide(token)
            try:
                for tk in t.call("auth/refresh_tokens") or []:
                    if tk.get("is_current"):
                        t.call("auth/delete_refresh_token", refresh_token_id=tk["id"])
            except HAError:
                pass
            t.ws_close()
            self.ui.ok(f"{name} : compte « {account} » ({'réseau local seulement' if local_only else 'accès Internet permis'}) et jeton créés")
            prefix = slugify(name).replace("-", "_") + "_"
            if keep and keep.get("entity_prefix") is not None:
                prefix = keep["entity_prefix"]
            return {"name": name, "base": base, "uuid": uuid, "account": account, "host": u.hostname,
                    "port": u.port or (443 if u.scheme == "https" else 80), "secure": u.scheme == "https",
                    "token": token, "entity_prefix": prefix, "keep": keep}
        finally:
            r.ws_close()

    def rha_guard(self) -> None:
        """Remote HA 4.6 plante au déchargement si le cache des descriptions de services n'existe pas encore
        (KeyError 'service_description_cache' sur HA 2026.11) : la liaison reste cassée jusqu'au redémarrage.
        Demander la liste des services crée ce cache, comme le fait l'interface quand on l'ouvre."""
        try:
            self.ha.call("get_services", wait=120)
        except Exception as ex:  # pas bloquant
            LOG.write(f"get_services : {ex}")

    def read_rha_options(self, entry_id: str) -> dict:
        """Relit les réglages d'une liaison Remote HA en parcourant son assistant d'options, puis l'abandonne."""
        def defaults(r):
            out = {}
            for f in (r or {}).get("data_schema") or []:
                v = f.get("default")
                if v is None:
                    v = (f.get("description") or {}).get("suggested_value")
                if v is not None:
                    out[f["name"]] = v
            return out
        self.rha_guard()
        for _ in range(10):  # la liaison vient peut-être de (re)démarrer
            s, r = self.ha.req("POST", "/api/config/config_entries/options/flow",
                               json_body={"handler": entry_id, "show_advanced_options": False}, timeout=60)
            if s == 200 and isinstance(r, dict) and r.get("type") == "form":
                break
            time.sleep(3)
        if s != 200 or not isinstance(r, dict) or r.get("type") != "form":
            raise HAError("liaison", f"réglages de la liaison illisibles (est-elle connectée ?) : {r}")
        fid = r["flow_id"]
        opts: dict = {}
        try:
            d1 = defaults(r)
            opts.update(d1)

            def step(data):
                st, res = self.ha.req("POST", f"/api/config/config_entries/options/flow/{fid}", json_body=data, timeout=60)
                if st != 200 or not isinstance(res, dict) or res.get("type") != "form":
                    raise HAError("liaison", f"lecture des réglages interrompue : {res}")
                return res
            r2 = step(d1)
            d2 = defaults(r2)
            opts.update(d2)
            r3 = step(d2)
            d3 = defaults(r3)
            filters = []
            for item in d3.get("filter") or []:
                m = re.match(r"^\d+\. (.*), unit: (.*), above: (.*), below: (.*)$", item)
                if m:
                    f = {}
                    for k, v in zip(("entity_id", "unit_of_measurement", "above", "below"), m.groups()):
                        if v not in ("None", ""):
                            f[k] = float(v) if k in ("above", "below") else v
                    if f:
                        filters.append(f)
            opts["filter"] = filters
            r4 = step({"filter": d3.get("filter") or []})
            opts["subscribe_events"] = defaults(r4).get("subscribe_events") or []
        finally:
            self.ha.flow_abort(fid, options=True)
        return opts

    def link_enable_remote(self, r: "HA", base: str, name: str) -> str | None:
        """L'autre instance n'expose pas encore Remote HA : l'installer et l'activer (avec accord)."""
        if not self.ui.yesno("liaison.install_remote", f"Préparer {name}",
                             f"{name} n'a pas Remote Home Assistant, nécessaire pour être lue.\n\n"
                             f"L'installer sur {name} et l'activer en « nœud distant » ?\n"
                             f"{name} redémarrera une fois (une minute environ).", default=True):
            raise StepSkipped(f"{name} non préparée")
        saved, saved_kind = self.ha, getattr(self, "_store_kind", None)
        try:
            self.ha = r
            if hasattr(self, "_store_kind"):
                del self._store_kind
            if not r.has_integration("remote_homeassistant"):
                self.marketplace_ready() if self.store_kind() == "marketplace" else self.legacy_hacs()
                self.store_install([REMOTE_HA_REPO])
                r.restart(f"Remote Home Assistant sur {name}")
        finally:
            self.ha = saved
            if saved_kind:
                self._store_kind = saved_kind
            elif hasattr(self, "_store_kind"):
                del self._store_kind
        if not any(e.get("title") == "Remote instance" for e in r.entries("remote_homeassistant")):
            f = r.flow_start("remote_homeassistant")
            res = r.flow_step(f["flow_id"], {"type": "Setup as remote node"})
            if not res or res.get("type") not in ("create_entry", "abort"):
                raise HAError("liaison", f"activation de Remote HA sur {name} refusée : {res}")
        for _ in range(20):
            uuid = self.instance_uuid(r)
            if uuid:
                return uuid
            time.sleep(3)
        raise HAError("liaison", f"{name} ne publie pas son identifiant Remote HA")

    def link_import(self, instances: list[dict]) -> list[str]:
        """Crée les liaisons ici par un import YAML ponctuel : le filtre existe avant la 1re connexion."""
        lines = ["instances:"]
        for i in instances:
            lines += [f"  - host: {yaml_str(i['host'])}", f"    port: {i['port']}",
                      f"    secure: {'true' if i['secure'] else 'false'}", "    verify_ssl: false",
                      f"    access_token: {yaml_str(i['token'])}", f"    entity_prefix: {yaml_str(i['entity_prefix'])}"]
            k = i.get("keep")
            if k:  # liaison refaite : tous ses réglages actuels, à l'identique
                lines.append(f"    service_prefix: {yaml_str(k.get('service_prefix') or i['entity_prefix'])}")
                if k.get("entity_friendly_name_prefix"):
                    lines.append(f"    entity_friendly_name_prefix: {yaml_str(k['entity_friendly_name_prefix'])}")
                for key in ("load_components", "services", "subscribe_events"):
                    if k.get(key):
                        lines.append(f"    {key}: {json.dumps(k[key])}")
                lines += ["    include:", f"      entities: {json.dumps(k.get('include_entities') or [])}",
                          f"      domains: {json.dumps(k.get('include_domains') or [])}",
                          "    exclude:", f"      entities: {json.dumps(k.get('exclude_entities') or [])}",
                          f"      domains: {json.dumps(k.get('exclude_domains') or [])}"]
                if k.get("filter"):
                    lines.append(f"    filter: {json.dumps(k['filter'])}")
            else:
                lines += [f"    service_prefix: {yaml_str(i['entity_prefix'])}",
                          "    include:", f"      entities: [{NOTHING_ENTITY}]"]
        text = "\n".join(lines) + "\n"
        before = {e["entry_id"] for e in self.ha.entries("remote_homeassistant")}
        out = self.file_editor_python(LIAISON_YAML, {"action": "add", "yaml": text})
        if not out.get("ok"):
            raise HAError("liaison", out.get("error", "écriture refusée"))
        try:
            s, chk = self.ha.req("POST", "/api/config/core/check_config", timeout=120)
            if s != 200 or (isinstance(chk, dict) and chk.get("result") != "valid"):
                raise HAError("liaison", f"configuration refusée : {chk}")
            self.ha.restart("création des liaisons")
            new = []
            fresh = [i for i in instances if not i.get("keep")]
            for _ in range(30):
                new = [e for e in self.ha.entries("remote_homeassistant") if e["entry_id"] not in before]
                if len(new) >= len(fresh):
                    break
                time.sleep(3)
            time.sleep(5)  # une liaison refaite est rechargée après sa mise à jour
        finally:
            self.file_editor_python(LIAISON_YAML, {"action": "remove"})  # jeton retiré des fichiers
        made = []
        self.rha_guard()  # renommer recharge la liaison
        for e in new:
            title = e.get("title", "").removesuffix(" (YAML)")
            if title != e.get("title"):
                self.ha.call("config_entries/update", entry_id=e["entry_id"], title=title)
            made.append(f"{title} reliée ({e.get('state')})")
        for i in instances:
            if i.get("keep"):
                e = next((x for x in self.ha.entries("remote_homeassistant")
                          if x.get("title", "").removesuffix(" (YAML)") == i["name"]), None)
                made.append(f"{i['name']} refaite vers {i['base']} ({(e or {}).get('state')}), réglages gardés")
        missing = len(fresh) - len(new)
        if missing:
            raise HAError("liaison", f"{missing} liaison(s) non créée(s) : regarde le journal de Home Assistant")
        if fresh:
            self.ui.ok("Liaisons créées, rien importé tant que la liste blanche n'est pas choisie")
        return made

    # -- Accès distant --
    def step_acces_distant(self):
        if not self.ha.has_integration("acces_distant"):
            raise StepSkipped("fichiers Accès distant absents")
        if self.ha.entries("acces_distant"):
            return "déjà configurée"
        r = self.ha.flow_start("acces_distant")
        fid = r.get("flow_id")
        try:
            if r.get("type") == "menu":
                r = self.ha.flow_step(fid, {"next_step_id": "reglages"})
            if r.get("type") == "form":
                r = self.ha.flow_step(fid, {})
            if not r or r.get("type") != "create_entry":
                raise HAError("acces_distant", f"création refusée : {r}")
        except Exception:
            if fid:
                self.ha.flow_abort(fid)
            raise
        self.todo("Accès distant : code des réglages, Wi-Fi et sites reliés → je m'en occupe par le MCP.")
        return "mode « réglages » (certificats gérés par l'instance principale)"

    # -- Cloudflare --
    def step_cloudflare(self):
        cf = self.cloudflare_client()
        zone = self.choose_zone(cf)
        zname = zone["name"]
        remembered = self.conf.get(f"host.{self.instance_slug}", "")
        default_label = remembered[: -len(zname) - 1] if remembered.endswith("." + zname) else f"ha-{self.instance_slug}"
        label = self.ui.ask("host_label", "Adresse publique",
                            f"Début de l'adresse publique de cette instance :\n\n    <début>.{zname}\n\n"
                            "Lettres minuscules, chiffres et tirets (ex. ha-centrale).",
                            default=default_label,
                            validate=lambda v: None if re.match(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$", v.lower())
                            else "Minuscules, chiffres et tirets ; ni espace ni point au début ou à la fin.").lower()
        host = f"{label}.{zname}"
        zid, zname = zone["id"], zone["name"]
        acc = (zone.get("account") or {}).get("id")
        if not acc:
            raise HAError("cloudflare", "compte Cloudflare de la zone introuvable")
        self.conf["zone"] = zname
        self.conf[f"host.{self.instance_slug}"] = host
        self.save_conf()
        self.public_host = host
        tname = host
        self.cf_mode = self.ui.menu(
            "cf_mode", "Protection de l'accès extérieur", f"Comment protéger {host} ?",
            [("mtls", "Certificat obligatoire sur chaque appareil (recommandé)"),
             ("login", "Mot de passe Home Assistant seulement (plus simple, moins sûr)")],
            self.conf.get(f"cf_mode.{self.instance_slug}", "mtls"))
        self.conf[f"cf_mode.{self.instance_slug}"] = self.cf_mode
        self.save_conf()
        self.preflight(cf, zid, acc, host)
        if self.webhook_path is None:
            self.webhook_path = self.conf.get(f"webhook.{self.instance_slug}")

        # 0. le sous-domaine est-il libre ? (lecture seule, avant toute modification)
        recs = cf.req("GET", f"/zones/{zid}/dns_records", params={"name": host}) or []
        rec = recs[0] if recs else None
        if rec and not (rec.get("type") == "CNAME" and str(rec.get("content", "")).endswith(".cfargotunnel.com")
                        and self._tunnel_named(cf, acc, rec["content"], tname)):
            if not self.ui.yesno("dns_replace", "Enregistrement DNS existant",
                                 f"{host} existe déjà ({rec.get('type')} → {rec.get('content')}).\n\n"
                                 "Le remplacer par le tunnel de cette instance ?", default=False):
                raise StepSkipped(f"{host} déjà utilisé : choisis un autre sous-domaine")
        steps = []
        # 1. protections AVANT d'ouvrir l'accès
        if self.cf_mode == "mtls":
            steps.append(self.cf_mtls(cf, zid, host))
        steps.append(self.cf_waf(cf, zid, host))
        # 2. tunnel
        tunnels = cf.req("GET", f"/accounts/{acc}/cfd_tunnel", params={"name": tname, "is_deleted": "false"}) or []
        if tunnels:
            tid = tunnels[0]["id"]
        else:
            t = cf.req("POST", f"/accounts/{acc}/cfd_tunnel", {"name": tname, "config_src": "cloudflare"})
            tid = t["id"]
            self.ui.ok(f"Tunnel {tname} créé")
        cf.req("PUT", f"/accounts/{acc}/cfd_tunnel/{tid}/configurations",
               {"config": {"ingress": [{"hostname": host, "service": f"http://homeassistant:{self.ha_server_port()}",
                                        "originRequest": {}},
                                       {"service": "http_status:404"}]}})
        ttoken = cf.req("GET", f"/accounts/{acc}/cfd_tunnel/{tid}/token")
        LOG.hide(ttoken)
        # 3. DNS
        target = f"{tid}.cfargotunnel.com"
        if rec is None:
            cf.req("POST", f"/zones/{zid}/dns_records",
                   {"type": "CNAME", "name": host, "content": target, "proxied": True,
                    "comment": f"ha-bootstrap : tunnel {tname}"})
        elif not (rec.get("type") == "CNAME" and rec.get("content") == target):
            cf.req("PATCH", f"/zones/{zid}/dns_records/{rec['id']}",
                   {"type": "CNAME", "name": host, "content": target, "proxied": True})
        steps.append("DNS")
        # 4. app Cloudflared
        self.ensure_addon("cloudflared", "Cloudflared", CLOUDFLARED_REPOS, options={"tunnel_token": ttoken})
        deadline = time.time() + 240
        status = "?"
        while time.time() < deadline:
            status = (cf.req("GET", f"/accounts/{acc}/cfd_tunnel/{tid}") or {}).get("status")
            if status == "healthy":
                break
            time.sleep(6)
        if status != "healthy":
            raise HAError("cloudflare", f"tunnel « {status} » : regarde le journal de l'app Cloudflared")
        steps.append("tunnel actif")
        # 5. adresses connues de Home Assistant
        self.ha.call("config/core/update", external_url=f"https://{host}", internal_url=self.ha.base)
        # 6. contrôle : sans certificat, Cloudflare doit refuser
        verdict = self.public_check(host)
        steps.append(verdict)
        if self.cf_mode == "mtls":
            if "acces_distant" in self.steps:
                self.todo("Certificats des appareils : avec l'intégration Accès distant de l'instance principale.")
            else:
                made = self.device_certs(cf, zid, host)
                if made:
                    steps.append(f"{made} certificat(s) d'appareil")
        return ", ".join(s for s in steps if s)

    @staticmethod
    def _tunnel_named(cf: Cloudflare, acc: str, cname: str, name: str) -> bool:
        tid = cname.split(".cfargotunnel.com")[0]
        try:
            t = cf.req("GET", f"/accounts/{acc}/cfd_tunnel/{tid}") or {}
        except CFError:
            return False
        return t.get("name") == name and not t.get("deleted_at")

    def ha_server_port(self) -> int:
        """Port réel du serveur web de HA (vu par Cloudflared, sur le réseau interne de HAOS)."""
        try:
            port = ((self.ha.call("http/config") or {}).get("stable") or {}).get("server_port")
            if port:
                return int(port)
        except HAError:
            pass
        return urllib.parse.urlparse(self.ha.base).port or (443 if self.ha.base.startswith("https") else 80)

    def choose_zone(self, cf: Cloudflare) -> dict:
        """Domaines visibles par le jeton : un seul → pris d'office, sinon choix dans une liste."""
        zones, page = [], 1
        while True:
            res = cf.req("GET", "/zones", params={"per_page": 50, "page": page, "status": "active"}) or []
            zones += res
            if len(res) < 50:
                break
            page += 1
        if not zones:
            raise HAError("cloudflare", "le jeton ne voit aucun domaine actif : ajoute la zone dans ses ressources")
        if len(zones) == 1:
            self.ui.ok(f"Domaine Cloudflare : {zones[0]['name']}")
            return zones[0]
        names = sorted(z["name"] for z in zones)
        pick = self.ui.menu("zone", "Domaine", "Sur quel domaine publier cette instance ?",
                            [(n, n) for n in names], self.conf.get("zone") if self.conf.get("zone") in names else names[0])
        return next(z for z in zones if z["name"] == pick)

    def cloudflare_client(self) -> Cloudflare:
        token = self.vault.get("cloudflare_token")
        while True:
            if not token:
                token = self.ui.ask("cf_token", "Jeton Cloudflare",
                                    "Crée UNE FOIS un jeton : Cloudflare → Mon profil → Jetons API → Créer un jeton\n"
                                    "→ « Créer un jeton personnalisé », nom « ha-bootstrap », permissions :\n\n"
                                    "  Compte · Cloudflare Tunnel · Modifier (Edit)\n"
                                    "  Zone · Zone · Lire (Read)\n"
                                    "  Zone · DNS · Modifier (Edit)\n"
                                    "  Zone · SSL et certificats (SSL and Certificates) · Modifier (Edit)\n"
                                    "  Zone · WAF de zone (Zone WAF) · Modifier (Edit)\n\n"
                                    "Ressources : ton compte, et la zone de tes sous-domaines.\n\n"
                                    "Colle le jeton :", secret=True)
            cf = Cloudflare(token)
            try:
                cf.req("GET", "/zones", params={"per_page": 1})
                break
            except CFError as e:
                self.ui.error_box("cf_token", "Jeton refusé", f"Cloudflare refuse ce jeton :\n{e}")
                token = None
                self.vault.pop("cloudflare_token", None)
        self.remember_secret("cloudflare_token", token, "le jeton Cloudflare")
        return cf

    def preflight(self, cf: Cloudflare, zid: str, acc: str, host: str):
        missing = []
        for label, method, path, params in (
                ("Compte · Cloudflare Tunnel", "GET", f"/accounts/{acc}/cfd_tunnel", {"per_page": 1}),
                ("Zone · DNS", "GET", f"/zones/{zid}/dns_records", {"name": host}),
                ("Zone · SSL et certificats", "GET", f"/zones/{zid}/certificate_authorities/hostname_associations", None),
                ("Zone · WAF de zone", "GET", f"/zones/{zid}/rulesets", None)):
            try:
                cf.req(method, path, params=params)
            except CFError as e:
                if e.status in (401, 403) or e.codes & {9109, 10000}:
                    missing.append(label)
        if missing:
            raise HAError("cloudflare", "le jeton n'a pas ces permissions : " + ", ".join(missing)
                          + ". Ajoute-les au jeton (Mon profil → Jetons API → Modifier), puis Réessayer.")

    def cf_mtls(self, cf: Cloudflare, zid: str, host: str) -> str:
        cur = cf.req("GET", f"/zones/{zid}/certificate_authorities/hostname_associations") or {}
        hosts = list(cur.get("hostnames") or [])
        if host in hosts:
            return "certificat déjà demandé"
        cf.req("PUT", f"/zones/{zid}/certificate_authorities/hostname_associations", {"hostnames": hosts + [host]})
        self.ui.ok(f"Cloudflare demande maintenant le certificat client sur {host}")
        return "certificat client demandé"

    # règles WAF : on clone tes deux règles existantes pour le nouvel hôte
    HOST_COND = re.compile(r'http\.host\s+(?:eq\s+"[^"]+"|in\s+\{[^}]*\})')
    WEBHOOK_COND = re.compile(r'http\.request\.uri\.path\s+eq\s+"/api/webhook/[^"]+"')

    def _host_of(self, expr: str) -> str | None:
        m = re.search(r'http\.host\s+eq\s+"([^"]+)"', expr) or re.search(r'http\.host\s+in\s+\{\s*"([^"]+)"', expr)
        return m.group(1) if m else None

    def _clone_expr(self, expr: str, host: str) -> str:
        e = self.HOST_COND.sub(f'http.host eq "{host}"', expr, count=1)
        if self.webhook_path:
            e = self.WEBHOOK_COND.sub(f'http.request.uri.path eq "{self.webhook_path}"', e)
        else:
            e = self.WEBHOOK_COND.sub('starts_with(http.request.uri.path, "/api/webhook/")', e)
        return e

    def _gen_block(self, host: str) -> str:
        e = (f'(http.host eq "{host}")\n'
             "and not (cf.tls_client_auth.cert_verified and not cf.tls_client_auth.cert_revoked)\n"
             'and not (http.request.uri.path eq "/auth/token")')
        if "ha_mcp" in self.steps:
            w = (f'http.request.uri.path eq "{self.webhook_path}"' if self.webhook_path
                 else 'starts_with(http.request.uri.path, "/api/webhook/")')
            e += (f"\nand not (ip.src in {{{ANTHROPIC_RANGE}}}\n         and ({w}\n"
                  '              or starts_with(http.request.uri.path, "/.well-known/")\n'
                  '              or starts_with(http.request.uri.path, "/api/ha_mcp_tools/oauth/")))')
        return e

    def cf_waf(self, cf: Cloudflare, zid: str, host: str) -> str:
        try:
            rs = cf.req("GET", f"/zones/{zid}/rulesets/phases/http_request_firewall_custom/entrypoint")
        except CFError as e:
            if e.status == 404:
                rs = None
            else:
                raise
        rules = (rs or {}).get("rules") or []
        mine = lambda r: "— ha-bootstrap" in (r.get("description") or "")  # noqa: E731
        tblock = next((r for r in rules if r.get("action") == "block" and "cf.tls_client_auth" in r.get("expression", "")
                       and self._host_of(r.get("expression", "")) and self._host_of(r["expression"]) != host
                       and not mine(r)), None)
        tskip = next((r for r in rules if r.get("action") == "skip" and ANTHROPIC_RANGE in r.get("expression", "")
                      and self._host_of(r.get("expression", "")) and self._host_of(r["expression"]) != host
                      and not mine(r)), None)
        backup_dir = os.path.join(CONF_DIR, "backups")
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
        bpath = os.path.join(backup_dir, f"waf-{zid[:8]}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        save_json(bpath, rs or {"rules": []}, private=True)

        plan = []
        skip_params = {"ruleset": "current", "phases": ["http_request_sbfm"]}
        if self.cf_mode == "mtls":
            if tblock:   # on reprend tes règles existantes (même logique, autre hôte)
                expr = self._clone_expr(tblock["expression"], host)
                desc = f"{(tblock.get('description') or 'Certificat obligatoire')} {host} — ha-bootstrap"
            else:        # aucune règle existante : règle complète générée
                expr = self._gen_block(host)
                desc = f"Certificat obligatoire {host} — ha-bootstrap"
            plan.append(("block", tblock, {"action": "block", "expression": expr, "description": desc, "enabled": True}))
        if "ha_mcp" in self.steps:
            if tskip:
                nskip = {"action": "skip", "expression": claude_limitee(self._clone_expr(tskip["expression"], host)),
                         "description": f"{(tskip.get('description') or 'Claude')} {host} — ha-bootstrap",
                         "enabled": True, "action_parameters": tskip.get("action_parameters") or skip_params}
                if tskip.get("logging"):
                    nskip["logging"] = tskip["logging"]
            else:
                nskip = {"action": "skip",
                         "expression": f'(http.host eq "{host}" and ip.src in {{{ANTHROPIC_RANGE}}} and {CLAUDE_CHEMINS})',
                         "description": f"Claude {host} — ha-bootstrap", "enabled": True,
                         "action_parameters": skip_params, "logging": {"enabled": True}}
            plan.append(("skip", tskip, nskip))
        if not plan:
            return "aucune règle nécessaire"

        if tblock and self.conf.get(f"waf_merge.{zid}"):
            return self.cf_waf_merge(cf, zid, host, bpath)
        existing = {r.get("description"): r for r in rules}
        todo = []
        for kind, tpl, new in plan:
            cur = existing.get(new["description"])
            if cur and cur.get("expression") == new["expression"] and cur.get("action") == new["action"] \
                    and cur.get("enabled", True):
                continue
            todo.append((kind, tpl, new, cur))
        if not todo:
            return "règles WAF déjà en place"
        what = ("copiées de tes règles existantes (qui ne changent pas)" if tblock or tskip
                else "créées pour cette instance (tes autres règles ne changent pas)")
        preview = "\n\n".join(f"« {n['description']} » ({'nouvelle' if not c else 'mise à jour'}, action {n['action']}) :\n"
                              f"{n['expression']}" for _, _, n, c in todo)
        if not self.ui.yesno("waf_confirm", "Règles WAF",
                             f"Règles pour {host}, {what} :\n\n{preview}\n\nSauvegarde : {bpath}\n\nAppliquer ?"):
            if self.cf_mode == "mtls":
                raise HAError("waf", "sans ces règles, le certificat ne serait pas exigé : tunnel non ouvert")
            raise StepSkipped("règles WAF refusées")
        if rs is None:  # aucune règle personnalisée dans la zone : on crée la liste
            path = f"/zones/{zid}/rulesets/phases/http_request_firewall_custom/entrypoint"
            try:
                cf.req("PUT", path, {"rules": [n for _, _, n, _ in todo]})
            except CFError as e:
                if not any(n["action"] == "skip" for _, _, n, _ in todo) or "limit" in e.text:
                    raise
                for _, _, n, _ in todo:  # offre sans « Super Bot Fight Mode »
                    if n["action"] == "skip":
                        n["action_parameters"] = {"ruleset": "current"}
                cf.req("PUT", path, {"rules": [n for _, _, n, _ in todo]})
            self.ui.ok(f"Règles WAF en place pour {host}")
            return f"règles WAF ({len(todo)}) créées"
        rsid = rs["id"]
        after_id = tblock["id"] if tblock else None
        for kind, tpl, new, cur in todo:
            pos = {"after": after_id} if after_id else {"index": 1}
            try:
                if cur:
                    res = cf.req("PATCH", f"/zones/{zid}/rulesets/{rsid}/rules/{cur['id']}", new)
                else:
                    try:
                        res = cf.req("POST", f"/zones/{zid}/rulesets/{rsid}/rules", dict(new, position=pos))
                    except CFError as e:
                        if kind != "skip" or "limit" in e.text or "maximum" in e.text:
                            raise
                        # offre sans « Super Bot Fight Mode » : on saute seulement les règles personnalisées
                        new["action_parameters"] = {"ruleset": "current"}
                        res = cf.req("POST", f"/zones/{zid}/rulesets/{rsid}/rules", dict(new, position=pos))
            except CFError as e:
                if any(w in e.text for w in ("limit", "maximum", "quota", "exceed")):
                    if tblock and self.ui.menu(
                            "waf_limit", "Limite de règles atteinte",
                            "Ton offre Cloudflare refuse une règle de plus (5 règles personnalisées en offre gratuite).\n\n"
                            f"Solution : ajouter {host} dans tes règles existantes « {tblock.get('description')} »"
                            + (f" et « {tskip.get('description')} »" if tskip else "") + ", sans règle de plus.",
                            [("merge", "Ajouter l'hôte dans mes règles existantes (recommandé)"),
                             ("stop", "Ne rien faire (je libère une règle moi-même)")], "merge") == "merge":
                        return self.cf_waf_merge(cf, zid, host, bpath)
                    raise HAError("waf", "Cloudflare refuse une règle de plus (limite de ton offre). "
                                  "Libère une règle dans Cloudflare (Sécurité → Règles de sécurité), puis Réessayer.")
                raise
            mine = next((r for r in (res or {}).get("rules") or [] if r.get("description") == new["description"]), None)
            if mine:
                after_id = mine["id"]
        self.ui.ok(f"Règles WAF en place pour {host}")
        return f"règles WAF ({len(todo)}) ajoutées"

    @staticmethod
    def _merge_set(expr: str, field_re: str, field: str, value: str, prefix: str | None = None) -> str:
        """Ajoute `value` à la condition `field eq "x"` ou `field in {...}` (la première qui convient)."""
        for m in re.finditer(field_re + r'\s+(eq\s+"([^"]+)"|in\s+\{([^}]*)\})', expr):
            items = [m.group(2)] if m.group(2) else re.findall(r'"([^"]+)"', m.group(3) or "")
            if prefix and not all(i.startswith(prefix) for i in items):
                continue
            if value in items:
                return expr
            joined = " ".join(f'"{i}"' for i in items + [value])
            return expr[:m.start()] + f"{field} in {{{joined}}}" + expr[m.end():]
        return expr

    def _merge_expr(self, expr: str, host: str) -> str:
        e = self._merge_set(expr, r"http\.host", "http.host", host)
        if self.webhook_path:
            e = self._merge_set(e, r"http\.request\.uri\.path", "http.request.uri.path", self.webhook_path,
                                prefix="/api/webhook/")
        else:  # chemin inconnu : tous les webhooks, toujours limités aux adresses d'Anthropic
            e = self.WEBHOOK_COND.sub('starts_with(http.request.uri.path, "/api/webhook/")', e)
        return e

    def cf_waf_merge(self, cf: Cloudflare, zid: str, host: str, bpath: str) -> str:
        """Pas de règle de plus : l'hôte est ajouté dans les règles existantes, nos ajouts partiels sont retirés."""
        rs = cf.req("GET", f"/zones/{zid}/rulesets/phases/http_request_firewall_custom/entrypoint")
        rules = rs.get("rules") or []
        mine = lambda r: "— ha-bootstrap" in (r.get("description") or "")  # noqa: E731
        partial = [r for r in rules if mine(r) and (r.get("description") or "").endswith(f"{host} — ha-bootstrap")]
        tblock = next((r for r in rules if r.get("action") == "block" and "cf.tls_client_auth" in r.get("expression", "")
                       and not mine(r)), None)
        tskip = next((r for r in rules if r.get("action") == "skip" and ANTHROPIC_RANGE in r.get("expression", "")
                      and not mine(r)), None)
        changes = []
        if self.cf_mode == "mtls" and tblock:
            changes.append((tblock, self._merge_expr(tblock["expression"], host)))
        if "ha_mcp" in self.steps and tskip:
            # 1.8.0 : la règle existante ne s'élargit jamais à tout l'hôte ; une forme large reconnue est limitée aux
            # chemins de HA-MCP pour tous ses hôtes (le résumé le montre avant de l'appliquer)
            changes.append((tskip, claude_limitee(self._merge_expr(tskip["expression"], host))))
        changes = [(r, e) for r, e in changes if e != r["expression"]]
        if not changes and not partial:
            return f"{host} déjà présent dans tes règles"
        preview = "\n\n".join(f"« {r.get('description')} » devient :\n{e}" for r, e in changes)
        if partial:
            preview += "\n\nRetirée (ajoutée tout à l'heure par ha-bootstrap, devenue inutile) :\n" + \
                "\n".join(f"  « {r.get('description')} »" for r in partial)
        if not self.ui.yesno("waf_merge_confirm", "Ajout dans tes règles",
                             f"{preview}\n\nSauvegarde : {bpath}\n\nAppliquer ?"):
            raise HAError("waf", "modification refusée : tunnel non ouvert")
        rsid = rs["id"]
        for r, e in changes:  # d'abord étendre (la protection existe à chaque instant)
            body = {k: r[k] for k in ("action", "description", "enabled", "action_parameters", "logging") if k in r}
            body["expression"] = e
            cf.req("PATCH", f"/zones/{zid}/rulesets/{rsid}/rules/{r['id']}", body)
        for r in partial:  # puis retirer nos règles en double
            cf.req("DELETE", f"/zones/{zid}/rulesets/{rsid}/rules/{r['id']}")
        self.conf[f"waf_merge.{zid}"] = True
        self.save_conf()
        names = " et ".join(f"« {r.get('description')} »" for r, _ in changes) or "tes règles"
        self.todo(f"Règles Cloudflare : {host} est maintenant dans {names}. Si tu remplaces un jour ces "
                               "règles à la main (ex. depuis une carte Accès distant), relance ha-bootstrap : il remettra l'hôte.")
        self.ui.ok(f"{host} ajouté dans tes règles existantes")
        return f"{host} ajouté dans {len(changes)} règle(s) existante(s)" + (f", {len(partial)} doublon retiré" if partial else "")

    def device_certs(self, cf: Cloudflare, zid: str, host: str) -> int:
        if not shutil.which("openssl"):
            self.todo("Certificats : openssl absent ; crée-les dans Cloudflare → SSL/TLS → Certificats clients.")
            return 0
        d = os.path.join(CONF_DIR, "certificats", host)
        made = 0
        while self.ui.yesno("cert.add", "Certificats des appareils",
                            "Chaque téléphone, tablette ou PC qui ouvrira Home Assistant depuis l'extérieur "
                            "a besoin de son certificat.\n\nCréer un certificat pour un appareil ?",
                            default=made == 0 and not self.ui.scripted):
            name = self.ui.ask("cert.name", "Certificat", "Nom de l'appareil (ex. telephone-paul) :",
                               validate=lambda v: None if re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,40}$", v)
                               else "Lettres, chiffres, point, tiret ; sans espace.")
            os.makedirs(d, mode=0o700, exist_ok=True)
            key, csr, crt, p12 = (os.path.join(d, f"{name}.{x}") for x in ("key", "csr", "crt", "p12"))
            pwd = gen_password(12)
            env = dict(os.environ, HAB_P12=pwd)
            try:
                subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                                "-out", csr, "-subj", f"/CN={name}"], check=True, capture_output=True, timeout=60)
                os.chmod(key, 0o600)
                res = cf.req("POST", f"/zones/{zid}/client_certificates",
                             {"csr": open(csr).read(), "validity_days": 3650})
                with open(crt, "w") as f:
                    f.write(res["certificate"])
                subprocess.run(["openssl", "pkcs12", "-export", "-inkey", key, "-in", crt, "-name", name,
                                "-out", p12, "-passout", "env:HAB_P12", "-keypbe", "PBE-SHA1-3DES",
                                "-certpbe", "PBE-SHA1-3DES", "-macalg", "sha1"],
                               check=True, capture_output=True, timeout=60, env=env)
                os.chmod(p12, 0o600)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                err = getattr(e, "stderr", b"") or b""
                raise HAError("certificat", f"openssl : {err.decode(errors='replace')[-300:]}")
            finally:
                for f in (key, csr):
                    if os.path.exists(f):
                        os.remove(f)
            made += 1
            item = (f"Certificat {name} ({p12})", pwd)
            self.secrets_out.append(item)
            self.reveal([item], "secret")
        if made:
            self.todo(
                f"Certificats : fichiers .p12 dans {d}. Copie chacun sur son appareil (câble, WinSCP…), puis :\n"
                "   Android : Paramètres → Sécurité → Chiffrement → Installer un certificat → « Certificat utilisateur » ;\n"
                "   PC : double-clic sur le .p12. Le mot de passe est affiché à l'écran suivant. Efface ensuite le fichier.")
        return made

    def public_check(self, host: str) -> str:
        url = PUBLIC_CHECK.format(host=host)
        for _ in range(12):
            try:
                s, _, h = http("GET", url, timeout=15, raw=True)
            except NetError:
                time.sleep(10)
                continue
            if s == 403:
                if self.cf_mode == "login":
                    self.todo(f"{host} refuse l'accès : une autre règle Cloudflare bloque (pays ?).")
                    return "⚠ accès refusé par Cloudflare"
                return "vérifié : refusé sans certificat ✔"
            if s in (200, 401):
                if self.cf_mode == "mtls":
                    self.todo(f"ATTENTION : {host} répond SANS certificat. Vérifie la règle WAF.")
                    return "⚠ accessible sans certificat"
                return "vérifié : joignable (mot de passe Home Assistant)"
            time.sleep(10)
        self.todo(f"Vérifie depuis ton téléphone (4G, avec certificat) que https://{host} s'ouvre.")
        return "contrôle public impossible d'ici (DNS pas encore propagé)"

    # ═════════════ fin ═════════════
    def finish(self):
        self.cur_step = "bilan"
        self.ui.section("Bilan")
        lines = []
        for _sid, title, state, detail in self.report:
            mark = {"ok": "✔", "passé": "–", "erreur": "✖"}.get(state, "?")
            lines.append(f"{mark} {title} : {detail}")
        if self.public_host and self.webhook_path:
            self.todo("Ajouter Claude : claude.ai → Paramètres → Connecteurs → Ajouter un connecteur "
                      f"personnalisé\n   Nom : HA {self.instance_name}\n"
                      f"   URL : https://{self.public_host}{self.webhook_path}\n"
                      f"   Connexion avec le compte « {self.conf.get('claude_username', 'claude')} »"
                      + (" (depuis un appareil qui a son certificat)." if getattr(self, "cf_mode", "") == "mtls" else "."),
                      "ha_mcp", first=True)
        self.todo("Active la double authentification sur ton compte (Profil → Sécurité).")
        if any(sid == "ha_mcp" and st == "ok" for sid, _, st, _ in self.report):
            self.todo("Dis à Claude « c'est branché » : il peut alors lire et régler cette instance.", "ha_mcp")
        text = "\n".join(lines) + "\n\nÀ faire maintenant :\n" + "\n".join(f"• {t}" for _, t in self.next_steps)
        for line in text.split("\n"):
            print("  " + line)
        rep_dir = os.path.join(CONF_DIR, "rapports")
        os.makedirs(rep_dir, mode=0o700, exist_ok=True)
        rpath = os.path.join(rep_dir, f"{self.instance_slug or 'ha'}-{datetime.now().strftime('%Y%m%d-%H%M')}.txt")
        with open(rpath, "w") as f:
            f.write(LOG.clean(text) + "\n")
        os.chmod(rpath, 0o600)
        self.ui.info("summary", f"Terminé — {self.instance_name}", text + f"\n\nRapport : {rpath}")
        if self.secrets_out and not self.ui.scripted:
            sec = "\n".join(f"{who} :\n   {pwd}" for who, pwd in self.secrets_out)
            self.ui.info("secrets", "Rappel des mots de passe créés",
                         sec + "\n\nDernier affichage : ils ne sont enregistrés nulle part.")
        self.snapshot("socle", "socle prêt", "snapshot_after", default=True)
        self.recap()
        self.close_session()

    # -- récapitulatif pour Vigie --
    def recap_items(self, arret: str | None = None) -> list[dict]:
        """Lignes du récapitulatif, schéma fermé : {"type": "recap", "statut": "fait"|"echoue"|"a_faire",
        "etape": <RECAP_ETAPES>, "detail": texte ≤ 300 caractères sans secret}."""
        items = []
        conv = {"ok": "fait", "erreur": "echoue", "passé": "a_faire"}
        for sid, title, state, detail in self.report:
            items.append(("fait" if state not in conv else conv[state], sid, f"{title} : {detail}"))
        for sid, text in self.next_steps:
            items.append(("a_faire", sid, text))
        if arret:
            items.append(("echoue", self.cur_step, f"arrêt : {arret}"))
        return [{"type": "recap", "statut": st, "etape": sid if sid in RECAP_ETAPES else "bilan",
                 "detail": self.sans_secret(d)} for st, sid, d in items]

    def sans_secret(self, text: str) -> str:
        """Texte sans aucun secret : valeurs masquées du journal (mots de passe, jetons, adresse de Vigie)."""
        text = LOG.clean(str(text))
        for who, pwd in self.secrets_out:
            text = text.replace(pwd, "•••")
        text = re.sub(r"vgha_[A-Za-z0-9_\-]+", "•••", text)
        return " ".join(text.split())[:300] or "-"

    def recap(self, arret: str | None = None):
        """Lignes JSON (une par élément, puis une ligne de fin), sur la sortie standard. Lues par Vigie."""
        items = self.recap_items(arret)
        for it in items:
            print(json.dumps(it, ensure_ascii=True, separators=(",", ":")), flush=True)
        n = {k: sum(1 for i in items if i["statut"] == k) for k in RECAP_STATUTS}
        profil = "reprise" if tuple(self.steps) in PARTIAL_MODES.values() else self.profile
        print(json.dumps({"type": "fin", "version": VERSION, "profil": profil if profil in RECAP_PROFILS else "perso",
                          "termine": arret is None, **n}, ensure_ascii=True, separators=(",", ":")), flush=True)

    def close_session(self):
        self._closed = True
        try:
            for t in self.ha.call("auth/refresh_tokens") or []:
                if t.get("is_current"):
                    self.ha.send_only({"type": "auth/delete_refresh_token", "refresh_token_id": t["id"]})
                    break
        except (HAError, WSClosed, OSError):
            pass
        self.ha.ws_close()

    def run(self):
        print(f"\n\033[1mha-bootstrap {VERSION}\033[0m — socle Home Assistant en une fois\n")
        if LOG.path:
            print(f"  Journal : {LOG.path}")
        self.choose_target()
        self.snapshot("avant", "avant ha-bootstrap", "snapshot_before")
        self.connect()
        self.choose_plan()
        if tuple(self.steps) not in PARTIAL_MODES.values():
            self.backup_schedule()
        s = self.steps
        if "general" in s:
            self.run_step("general", "Réglages généraux", self.step_general)
        if "updates" in s:
            self.run_step("updates", "Mises à jour", self.step_updates)
        if "users" in s:
            self.run_step("users", "Comptes", self.step_users)
        if "liaison_central" in s:
            self.run_step("liaison_central", "Compte liaison-central", self.step_liaison_central)
        if "hacs" in s:
            self.run_step("hacs", "Boutique (Marketplace / HACS)", self.step_store, optional=True)
        if {"ha_mcp", "remote_ha", "acces_distant"} & set(s):
            self.run_step("downloads", "Téléchargement des intégrations", self.step_downloads,
                          optional="acces_distant" not in s)
        self.run_step("restart", "Prise en compte (redémarrage)", self.restart_point)
        if "ha_mcp" in s:
            self.run_step("ha_mcp", "HA-MCP (accès de Claude)", self.step_ha_mcp)
        if "acces_distant" in s:
            self.run_step("acces_distant", "Accès distant", self.step_acces_distant)
        if "liaisons" in s:
            self.run_step("liaisons", "Liaisons avec mes autres instances", self.step_liaisons)
        if "vigie" in s:
            self.run_step("vigie", "Vigie", self.step_vigie)
        if "cloudflare" in s:
            self.run_step("cloudflare", "Cloudflare", self.step_cloudflare)
        self.finish()


def main():
    boot = None
    try:
        boot = Bootstrap()
        boot.run()
    except Abort as e:
        try:
            if boot:
                boot.recap(arret=str(e))
            else:  # arrêt avant tout travail (réponses illisibles…) : récapitulatif minimal, même schéma
                print(json.dumps({"type": "recap", "statut": "echoue", "etape": "cible",
                                  "detail": LOG.clean(f"arrêt : {e}")[:300]}, ensure_ascii=True, separators=(",", ":")))
                print(json.dumps({"type": "fin", "version": VERSION, "profil": "perso", "termine": False, "fait": 0,
                                  "echoue": 1, "a_faire": 0}, ensure_ascii=True, separators=(",", ":")), flush=True)
        except Exception:  # noqa: BLE001 — le récapitulatif ne doit pas masquer l'arrêt
            pass
        if boot and boot.secrets_out and not boot.ui.scripted:
            pend = [i for i in boot.secrets_out if i not in boot.revealed]
            if pend:
                print("\n  MOTS DE PASSE CRÉÉS AVANT L'ARRÊT (à noter) :\n" + "\n".join(f"  {w} ➜ {p}" for w, p in pend))
        print(f"\n  ■ {e}\n  Relance le script quand tu veux : il reprendra là où il s'est arrêté.")
        if LOG.path:
            print(f"  Journal : {LOG.path}")
        sys.exit(2)
    except KeyboardInterrupt:
        print("\n  ■ Interrompu. Relance quand tu veux.")
        sys.exit(130)
    finally:
        if boot and boot.ha and boot.ha.access and not getattr(boot, "_closed", False):
            try:
                boot.close_session()
            except Exception:  # noqa: BLE001 — nettoyage au mieux
                pass


if __name__ == "__main__":
    main()
