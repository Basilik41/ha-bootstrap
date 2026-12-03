"""Faux Vigie (HTTPS) pour les tests de l'étape « vigie » de ha-bootstrap.

Sert, comme Vigie 3.109.72 : GET /api/ha/v1/integration ({version, sha256, taille}), GET /api/ha/v1/integration.zip,
GET /api/ha/v1/etat (lu par le flux de configuration de l'intégration). Jeton attendu : TOKEN.
Archive construite comme vigie/ha_archive.py (déterministe), depuis le dossier de l'intégration donné.

Usage : python3 fake_vigie.py <port> <certificat.pem> <clé.pem> <dossier custom_components/vigie>
Pilotage : POST /test/mode {"mode": …, "version": …} (sans jeton) ; GET /test/log (requêtes reçues).
Modes : normal, sha_faux, taille_fausse, chemin, extension, lien, gros, manifest_autre, redirection, http500, etat_401.
"""
from __future__ import annotations

import hashlib
import io
import json
import ssl
import sys
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "vgha_jeton-de-test-0123456789abcdef"
ETAT = {"mode": "normal", "version": None}
LOG: list[dict] = []


def archive(src: Path, version: str | None, mode: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        def ecrire(nom: str, data: bytes, attr: int = 0o100644):
            info = zipfile.ZipInfo(nom, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = attr << 16
            z.writestr(info, data)
        for f in sorted(src.rglob("*")):
            if not f.is_file() or "__pycache__" in f.parts or f.suffix == ".pyc":
                continue
            rel = f.relative_to(src).as_posix()
            if rel.startswith("blueprints/"):
                continue
            data = f.read_bytes()
            if rel == "manifest.json" and (version or mode == "manifest_autre"):
                m = json.loads(data)
                if version:
                    m["version"] = version
                if mode == "manifest_autre":
                    m["domain"] = "autre"
                data = json.dumps(m, indent=2).encode()
            ecrire("custom_components/vigie/" + rel, data)
        if mode == "chemin":
            ecrire("custom_components/vigie/../../evil.py", b"print('x')")
        if mode == "extension":
            ecrire("custom_components/vigie/outil.sh", b"#!/bin/sh\n")
        if mode == "lien":
            ecrire("custom_components/vigie/lien.py", b"/etc/passwd", 0o120777)
    data = buf.getvalue()
    if mode == "gros":
        data += b"\0" * (2 * 1024 * 1024)
    return data


def manifest_version(src: Path) -> str:
    return json.loads((src / "manifest.json").read_text())["version"]


class H(BaseHTTPRequestHandler):
    src: Path

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/test/mode":
            ETAT.update(mode=body.get("mode", "normal"), version=body.get("version"))
            LOG.clear()
            return self._json(200, ETAT)
        self._json(404, {"error": "?"})

    def do_GET(self):
        if self.path == "/test/log":
            return self._json(200, LOG)
        LOG.append({"path": self.path, "auth": self.headers.get("Authorization") == f"Bearer {TOKEN}"})
        mode, version = ETAT["mode"], ETAT["version"]
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._json(401, {"error": "Jeton refusé."})
        if mode == "redirection" and self.path.startswith("/api/ha/v1/integration"):
            return self._send(302, b"", extra={"Location": "https://ailleurs.invalid/x"})
        if mode == "http500" and self.path.startswith("/api/ha/v1/integration"):
            return self._json(500, {"error": "boum"})
        if self.path == "/api/ha/v1/integration":
            data = archive(self.src, version, mode)
            sha = hashlib.sha256(data).hexdigest()
            if mode == "sha_faux":
                sha = "0" * 64
            taille = len(data) + (1 if mode == "taille_fausse" else 0)
            return self._json(200, {"version": version or manifest_version(self.src), "sha256": sha, "taille": taille})
        if self.path == "/api/ha/v1/integration.zip":
            return self._send(200, archive(self.src, version, mode), "application/zip")
        if self.path == "/api/ha/v1/etat":
            if mode == "etat_401":
                return self._json(401, {"error": "Jeton refusé."})
            return self._json(200, {"vigie": {"version": "3.110.0", "perimeter": "", "perimeter_label": ""},
                                    "tiles": {}, "alerts": [], "checks": [], "equipments": [], "incidents": []})
        self._json(404, {"error": "inconnu"})


def main():
    port, cert, key, src = int(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
    H.src = src
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
