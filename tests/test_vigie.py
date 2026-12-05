"""Tests de l'étape « vigie » (sans Home Assistant) : copie de installer.py, programme lancé dans File editor joué pour
de vrai contre un faux Vigie HTTPS, validations, ligne JSON de fin d'étape.

Usage : python3 tests/test_vigie.py <dossier custom_components/vigie du dépôt Vigie>
        (variable HAB_VIGIE_INSTALLER : installer.py du dépôt Vigie, comparé octet pour octet à la copie)
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("HAB_CONF_DIR", "/tmp/hab_units_vigie")
import ha_bootstrap as hb  # noqa: E402
from fake_vigie import TOKEN  # noqa: E402

RES: list[bool] = []


def t(name, cond, detail=""):
    RES.append(bool(cond))
    print(("✔ " if cond else "✖ ") + name + (f" — {str(detail)[:500]}" if detail and not cond else ""), flush=True)


def certs(work: str):
    """CA de test + certificat de 127.0.0.1 signé par elle, et un certificat auto-signé hors CA."""
    def run(*a):
        subprocess.run(a, check=True, capture_output=True, cwd=work)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
        "-subj", "/CN=CA de test", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=127.0.0.1")
    open(os.path.join(work, "ext.cnf"), "w").write(
        "subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
    run("openssl", "x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "srv.pem", "-days", "2", "-extfile", "ext.cnf")
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "auto.key", "-out", "auto.pem",
        "-days", "2", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1")


def demarrer(port, cert, key, src):
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_vigie.py"), str(port), cert, key, src],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            mode(port, "normal")
            return p
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("faux Vigie muet")


def mode(port, m, version=None):
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(f"https://127.0.0.1:{port}/test/mode", data=json.dumps({"mode": m, "version": version}).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)).open(req, timeout=5).read()


def lancer(racine: str, params: dict, env_extra=None) -> dict:
    """Joue le programme comme File editor : paramètres en 600 dans .hab_prive, programme à la racine."""
    os.makedirs(os.path.join(racine, ".hab_prive"), mode=0o700, exist_ok=True)
    fp = os.path.join(racine, ".hab_prive", "params.json")
    with open(fp, "w") as f:
        json.dump(params, f)
    os.chmod(fp, 0o600)
    prog = os.path.join(racine, ".hab_helper.py")
    open(prog, "w").write(hb.VIGIE_PROGRAMME.replace("/homeassistant", racine))
    env = dict(os.environ, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    env.pop("HTTPS_PROXY", None)
    env.pop("https_proxy", None)
    env.update(env_extra or {})
    r = subprocess.run([sys.executable, "-I", prog], capture_output=True, text=True, timeout=120, env=env)
    os.remove(prog)
    lignes = [x for x in r.stdout.splitlines() if x.startswith("{")]
    out = json.loads(lignes[-1]) if lignes else {"_brut": r.stdout + r.stderr}
    out["_params_effaces"] = not os.path.exists(fp)
    out["_sortie"] = r.stdout + r.stderr
    return out


def main():
    src = sys.argv[1]
    work = tempfile.mkdtemp(prefix="hab_vigie_")
    procs = []
    try:
        # ── copie de installer.py ──
        t("copie de installer.py : empreinte figée", hashlib.sha256(hb.VIGIE_INSTALLER.encode()).hexdigest()
          == hb.VIGIE_INSTALLER_SHA256)
        ref = os.environ.get("HAB_VIGIE_INSTALLER")
        if ref:
            t("copie de installer.py identique à celle du dépôt Vigie", open(ref).read() == hb.VIGIE_INSTALLER)
        t("programme = installer.py + _hab_vigie()", hb.VIGIE_PROGRAMME.startswith(hb.VIGIE_INSTALLER)
          and "_hab_vigie()" in hb.VIGIE_PROGRAMME)
        compile(hb.VIGIE_PROGRAMME, "programme", "exec")
        t("programme compilable", True)

        # ── profils, étapes, validations ──
        t("profil « Logement loué » : étape vigie cochée par défaut", "vigie" in hb.PROFILES["location"]["steps"])
        t("profil « Client » : étape vigie cochée par défaut (1.7.0)", "vigie" in hb.PROFILES["client"]["steps"])
        t("autres profils : vigie non cochée (sauf réponse vigie_url)", all(
            "vigie" not in p["steps"] for k, p in hb.PROFILES.items() if k not in ("location", "client")))
        t("vigie dans la liste des étapes", "vigie" in hb.STEP_ORDER and "vigie" in hb.STEP_LABELS)
        t("reprise : « --vigie » = étape vigie seule", hb.PARTIAL_MODES["vigie"] == ("vigie",))
        ok_urls = ["https://vigie.exemple.fr", "https://vigie.exemple.fr:8443", "https://10.10.20.24", "https://v"]
        ko_urls = ["http://vigie.exemple.fr", "https://vigie.exemple.fr/chemin", "https://vigie.exemple.fr?x=1",
                   "https://user@vigie.exemple.fr", "https://", "vigie.exemple.fr", "https://vigie .fr"]
        t("adresses https sans chemin acceptées", all(hb.VIGIE_URL_RE.match(u) for u in ok_urls))
        t("http, chemin, paramètres, identifiant refusés", not any(hb.VIGIE_URL_RE.match(u) for u in ko_urls),
          [u for u in ko_urls if hb.VIGIE_URL_RE.match(u)])

        b = hb.Bootstrap.__new__(hb.Bootstrap)
        b.vigie = {"url": "https://vigie.exemple.fr:8443", "host": "vigie.exemple.fr", "token": "vgha_SECRET_123456"}
        msg = b.vigie_propre("échec vgha_SECRET_123456 vers https://vigie.exemple.fr:8443/api et vigie.exemple.fr, "
                             "10.10.20.24:443\nfin")
        t("message d'échec sans jeton ni adresse", "SECRET" not in msg and "vigie.exemple" not in msg and "10.10" not in msg
          and "\n" not in msg, msg)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hb.Bootstrap.vigie_ligne(ok=True, version="1.7.0", deja=False)
        t("ligne JSON fermée de réussite", json.loads(buf.getvalue()) == {"etape": "vigie", "ok": True, "version": "1.7.0",
                                                                         "deja": False}, buf.getvalue())

        # ── programme joué pour de vrai contre un faux Vigie ──
        certs(work)
        P1, P2 = 18443, 18444
        procs.append(demarrer(P1, os.path.join(work, "srv.pem"), os.path.join(work, "srv.key"), src))
        procs.append(demarrer(P2, os.path.join(work, "auto.pem"), os.path.join(work, "auto.key"), src))
        ca = {"SSL_CERT_FILE": os.path.join(work, "ca.pem")}
        version = json.load(open(os.path.join(src, "manifest.json")))["version"]
        racine = os.path.join(work, "ha")
        os.makedirs(racine)
        dest = os.path.join(racine, "custom_components", "vigie")
        bon = {"url": f"https://127.0.0.1:{P1}", "token": TOKEN, "verify": True}

        out = lancer(racine, dict(bon), ca)
        t("première pose, certificat vérifié", out.get("ok") is True and out.get("deja") is False
          and out.get("version") == version and out.get("avant") is None, out)
        t("paramètres effacés dès la lecture", out["_params_effaces"])
        t("intégration posée (manifest, __init__.py)", os.path.exists(os.path.join(dest, "manifest.json"))
          and os.path.exists(os.path.join(dest, "__init__.py")))
        t("jeton et adresse jamais dans la sortie", TOKEN not in out["_sortie"] and "127.0.0.1" not in out["_sortie"])
        t("rien en dehors de custom_components/vigie", sorted(os.listdir(racine)) == [".hab_prive", "custom_components"]
          and os.listdir(os.path.join(racine, "custom_components")) == ["vigie"], os.listdir(racine))

        out = lancer(racine, dict(bon), ca)
        t("même version déjà posée : rien fait (deja)", out.get("ok") is True and out.get("deja") is True, out)

        mode(P1, "normal", "1.7.99")
        out = lancer(racine, dict(bon), ca)
        t("nouvelle version : posée, ancienne gardée en .vigie-precedent", out.get("ok") is True and out.get("deja") is False
          and out.get("version") == "1.7.99" and out.get("avant") == version
          and json.load(open(os.path.join(racine, "custom_components", ".vigie-precedent", "manifest.json")))["version"]
          == version, out)

        def refus(nom, m, attendu, params=None, env=None, port=P1):
            mode(port, m, "1.8.0")
            avant = open(os.path.join(dest, "manifest.json")).read()
            o = lancer(racine, dict(params or bon), ca if env is None else env)
            t(nom, o.get("ok") is False and attendu in str(o.get("erreur")) and avant == open(os.path.join(dest, "manifest.json")).read()
              and TOKEN not in o["_sortie"] and "127.0.0.1" not in o["_sortie"], o)

        refus("empreinte différente : refusée, rien changé", "sha_faux", "Empreinte")
        refus("taille différente de l'annoncée : refusée", "taille_fausse", "taille")
        refus("chemin « .. » : refusé", "chemin", "Fichier inattendu")
        refus("extension hors liste : refusée", "extension", "Fichier inattendu")
        refus("lien symbolique : refusé", "lien", "non ordinaire")
        refus("archive de plus de 2 Mio : refusée", "gros", "trop grosse")
        refus("manifest d'un autre domaine : refusé", "manifest_autre", "manifest.json")
        refus("redirection : refusée (jeton jamais envoyé ailleurs)", "redirection", "redirection refusée")
        refus("erreur de Vigie : dite", "http500", "HTTP 500")
        refus("jeton refusé", "normal", "jeton refusé", params=dict(bon, token="vgha_mauvais"))
        refus("certificat hors CA avec vérification : refusé", "normal", "certificat", params=dict(bon, url=f"https://127.0.0.1:{P2}"),
              port=P2)
        refus("Vigie injoignable", "normal", "injoignable", params=dict(bon, url="https://127.0.0.1:18449"))
        mode(P2, "normal", "1.8.0")
        out = lancer(racine, dict(bon, url=f"https://127.0.0.1:{P2}", verify=False), ca)
        t("certificat auto-signé sans vérification : posé", out.get("ok") is True and out.get("version") == "1.8.0", out)
        out = lancer(racine, {"url": "http://127.0.0.1:1", "token": TOKEN})
        t("adresse non https refusée par le programme lui-même", out.get("ok") is False, out)
        mode(P1, "normal", "1.8.0")
        out = lancer(racine, dict(bon), ca)
        log = json.loads(urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                     urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
                         .open(f"https://127.0.0.1:{P1}/test/log", timeout=5).read())
        t("même version : seule la version est demandée, jamais l'archive", out.get("deja") is True
          and [x["path"] for x in log] == ["/api/ha/v1/integration"] and all(x["auth"] for x in log), (out, log))
    finally:
        for p in procs:
            p.terminate()
        shutil.rmtree(work, ignore_errors=True)
    print(f"{sum(RES)}/{len(RES)}")
    sys.exit(0 if all(RES) else 1)


if __name__ == "__main__":
    main()
