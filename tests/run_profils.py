#!/usr/bin/env python3
"""Banc des profils (1.7.0) : chaque profil joué SANS SAISIE, comme le fait Vigie.

ha_bootstrap.py est lancé avec HAB_ANSWERS pointant vers un TUBE (/dev/fd/N, jamais un fichier), contre :
  - un faux Home Assistant OS 2026.11 (tests/fake_ha_server.py, relancé neuf pour chaque instance) ;
  - le faux Cloudflare (tests/fake_cloud.py, zone à 4 règles, limite réglable) ;
  - un faux Vigie HTTPS (tests/fake_vigie.py, certificat signé par une CA de test) ;
  - les faux `qm`, `pvesh`, `pvesm` de tests/bin.
Vérifie aussi que chaque question posée a une clé documentée dans docs/cles-reponses.md.

Usage : python3 tests/run_profils.py            (aucun prérequis : Python 3.9+ et openssl)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(1, ROOT)
from fake_vigie import TOKEN as VIGIE_TOKEN  # noqa: E402

WORK = tempfile.mkdtemp(prefix="hab_profils_")
os.environ["HAB_CONF_DIR"] = os.path.join(WORK, "conf_banc")  # journal du module importé par le banc, à part
CONF = os.path.join(WORK, "conf")
HA_PORT, CLOUD_PORT, VIGIE_PORT = 8123, 18081, 18443
CLOUD = f"http://127.0.0.1:{CLOUD_PORT}"
IP = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()[0]
HA = f"http://{IP}:{HA_PORT}"
VIGIE_URL = f"https://127.0.0.1:{VIGIE_PORT}"
DOC = os.path.join(ROOT, "docs", "cles-reponses.md")

PWD_OWNER = "Proprio-Banc-2026-xyz"
PWD = {"claude": "Claude-Banc-2026-abcdef", "ha_mcp": "HaMcp-Banc-2026-ghijkl",
       "liaison": "Liaison-Banc-2026-mnopqr", "julie": "Julie-Banc-2026-stuvwx", "dupont": "Dupont-Banc-2026-yz0123"}
CF_TOKEN = "cf-good-token"
SECRETS = [PWD_OWNER, VIGIE_TOKEN, CF_TOKEN, *PWD.values()]

RES: list[tuple[str, bool, str]] = []
ASKED: set[str] = set()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ENV = dict(os.environ, NO_PROXY=f"127.0.0.1,localhost,{IP}", no_proxy=f"127.0.0.1,localhost,{IP}")
for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
    ENV.pop(k, None)


def check(name, cond, detail=""):
    RES.append((name, bool(cond), str(detail)))
    print(("  ✔ " if cond else "  ✖ ") + name + (f" — {str(detail)[:700]}" if detail and not cond else ""), flush=True)


def j(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET", headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=20) as r:
        return json.loads(r.read() or b"{}")


def wait_http(url, tries=100, ctx=None):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)) \
        if ctx else OPENER
    for _ in range(tries):
        try:
            op.open(url, timeout=2)
            return
        except urllib.error.HTTPError:
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise RuntimeError(f"{url} muet")


# ───────────────────────── serveurs ─────────────────────────

class Bench:
    def __init__(self):
        self.ha = None
        self.cfg = None
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{WORK}/ca.key",
                        "-out", f"{WORK}/ca.pem", "-days", "2", "-subj", "/CN=CA banc",
                        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign"],
                       check=True, capture_output=True)
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{WORK}/v.key", "-out",
                        f"{WORK}/v.csr", "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)
        open(f"{WORK}/ext.cnf", "w").write("subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n"
                                           "extendedKeyUsage=serverAuth\n")
        subprocess.run(["openssl", "x509", "-req", "-in", f"{WORK}/v.csr", "-CA", f"{WORK}/ca.pem", "-CAkey",
                        f"{WORK}/ca.key", "-CAcreateserial", "-out", f"{WORK}/v.pem", "-days", "2", "-extfile",
                        f"{WORK}/ext.cnf"], check=True, capture_output=True)
        self.cloud = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_cloud.py"), str(CLOUD_PORT),
                                       os.path.join(HERE, "fake_ha", "payload")], env=ENV,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.vigie = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_vigie.py"), str(VIGIE_PORT),
                                       f"{WORK}/v.pem", f"{WORK}/v.key",
                                       os.path.join(HERE, "fake_ha", "payload", "vigie")], env=ENV,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_http(CLOUD + "/test/state")
        wait_http(VIGIE_URL + "/api/ha/v1/integration", ctx=ssl._create_unverified_context())

    def new_ha(self, name, rate_limit=False):
        """Home Assistant neuf (nouvelle VM) : accueil à faire, Marketplace présente."""
        self.stop_ha()
        self.cfg = os.path.join(WORK, f"ha_{name}")
        os.makedirs(self.cfg)
        env = dict(ENV, HAB_FAKE_CA=f"{WORK}/ca.pem", HAB_FAKE_VIGIE_TOKEN=VIGIE_TOKEN)
        if rate_limit:
            env["HAB_FAKE_RATE_LIMIT"] = "1"
        self.ha = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_ha_server.py"), str(HA_PORT), self.cfg,
                                    CLOUD], env=env, stdout=open(os.path.join(WORK, f"ha_{name}.out"), "w"),
                                   stderr=subprocess.STDOUT)
        wait_http(HA + "/api/onboarding")

    def stop_ha(self):
        if self.ha and self.ha.poll() is None:
            self.ha.send_signal(signal.SIGTERM)
            self.ha.wait(10)

    def close(self):
        self.stop_ha()
        for p in (self.cloud, self.vigie):
            p.terminate()


def run(name, answers, expect_rc=0, args=()):
    """Lance ha-bootstrap comme Vigie : réponses dans un tube hérité (HAB_ANSWERS=/dev/fd/N), aucune entrée."""
    r_fd, w_fd = os.pipe()
    data = json.dumps(answers).encode()

    def feed():
        with os.fdopen(w_fd, "wb") as w:
            w.write(data)
    env = dict(ENV, HAB_ANSWERS=f"/dev/fd/{r_fd}", HAB_CONF_DIR=CONF, HAB_CF_API=CLOUD + "/client/v4",
               HAB_GITHUB_API=CLOUD + "/github", HAB_PUBLIC_CHECK_URL=CLOUD + "/public/{host}/manifest.json",
               HAB_TEST_VM_IP=IP, HAB_TEST_QM_LOG=os.path.join(WORK, "qm.log"),
               HAB_TEST_PVESH=os.path.join(WORK, "pvesh.json"), PATH=os.path.join(HERE, "bin") + ":" + ENV["PATH"])
    t = threading.Thread(target=feed)
    t.start()
    t0 = time.time()
    p = subprocess.run([os.environ.get("HAB_PY", sys.executable), "-I", os.path.join(ROOT, "ha_bootstrap.py"), *args], env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900, pass_fds=(r_fd,))
    os.close(r_fd)
    t.join()
    out = p.stdout + p.stderr
    open(os.path.join(WORK, f"out_{name}.txt"), "w").write(out)
    print(f"\n── {name} : code {p.returncode} en {int(time.time() - t0)} s", flush=True)
    check(f"[{name}] code de sortie {expect_rc}", p.returncode == expect_rc, out[-3000:])
    check(f"[{name}] réponses lues dans un tube, aucun fichier de réponses", "Errno" not in out[:400])
    # questions posées : relevées dans le journal (« [menu clé] », « [info clé] », « [refus clé] ») et la sortie
    for m in re.finditer(r"\[(?:clé|menu|info|refus) ([^\]\s]+)\]", journal_last()):
        ASKED.add(m.group(1))
    leaks = [s[:8] for s in SECRETS if s in out]
    check(f"[{name}] aucun secret sur la sortie (mots de passe, jeton Vigie, jeton Cloudflare)", not leaks, leaks)
    return out


def journal_last():
    d = os.path.join(CONF, "logs")
    files = sorted(os.listdir(d)) if os.path.isdir(d) else []
    return open(os.path.join(d, files[-1])).read() if files else ""


def recap(out):
    lines = [json.loads(x) for x in out.splitlines() if x.startswith('{"type":')]
    return [x for x in lines if x["type"] == "recap"], [x for x in lines if x["type"] == "fin"]


def check_recap(name, out, profil, terminated=True):
    items, fin = recap(out)
    import ha_bootstrap as hb
    ok_schema = all(set(i) == {"type", "statut", "etape", "detail"} and i["statut"] in hb.RECAP_STATUTS
                    and i["etape"] in hb.RECAP_ETAPES and isinstance(i["detail"], str) and 0 < len(i["detail"]) <= 300
                    for i in items)
    check(f"[{name}] récapitulatif : lignes JSON au schéma fermé", items and ok_schema,
          [i for i in items if set(i) != {"type", "statut", "etape", "detail"}][:2] or items[:2])
    check(f"[{name}] récapitulatif : une ligne de fin cohérente", len(fin) == 1 and set(fin[0]) == {
        "type", "version", "profil", "termine", "fait", "echoue", "a_faire"} and fin[0]["version"] == hb.VERSION
          and fin[0]["profil"] == profil and fin[0]["termine"] is terminated
          and fin[0]["fait"] + fin[0]["echoue"] + fin[0]["a_faire"] == len(items), fin)
    blob = json.dumps(items)
    check(f"[{name}] récapitulatif sans secret ni adresse de Vigie",
          not any(s in blob for s in SECRETS) and "127.0.0.1:18443" not in blob)
    return items


def users():
    st = j(HA + "/test/state")
    return {u["username"]: u for u in st["users"].values() if u.get("username")}, st


def pw_ok(user, pwd):
    return j(HA + "/test/password", {"username": user, "password": pwd})["ok"]


def base_answers(**kw):
    a = {"target": "105", "snapshot_before": True, "snapshot_after": True,
         "owner_name": "Richard", "owner_username": "richard", "owner_password": PWD_OWNER,
         "coords": "47.6012, 1.3335",
         "vigie_url": VIGIE_URL, "vigie_token": VIGIE_TOKEN, "vigie_verify_ssl": True,
         "liaison_central_password": PWD["liaison"], "cf_token": CF_TOKEN}
    a.update(kw)
    return a


# ───────────────────────── scénarios ─────────────────────────

def principal(b: Bench):
    """Maison principale, instance neuve ; GitHub non validé (Marketplace limitée) ; zone Cloudflare pleine (5/5)."""
    b.new_ha("principal", rate_limit=True)
    j(CLOUD + "/test/reset", {"rule_limit": 4})  # offre gratuite déjà pleine : aucune règle de plus acceptée
    out = run("principal", base_answers(
        profile="principal", instance_name="Maison",
        **{"people.add": [True, False], "people.name": "Julie", "people.username": "julie",
           "people.admin": False, "people.remote": True, "people.password": PWD["julie"]},
        claude_password=PWD["claude"], ha_mcp_password=PWD["ha_mcp"]))
    us, st = users()
    check("[principal] comptes richard, julie, liaison-central, claude, ha-mcp",
          set(us) == {"richard", "julie", "liaison-central", "claude", "ha-mcp"}, list(us))
    lc = us.get("liaison-central", {})
    check("[principal] liaison-central : non admin, réseau local seulement, sans personne",
          lc.get("group_ids") == ["system-users"] and lc.get("local_only") is True
          and lc.get("id") not in {p["user_id"] for p in st["persons"]}, lc)
    check("[principal] mots de passe lus dans les réponses (liaison-central, claude, ha-mcp, julie)",
          pw_ok("liaison-central", PWD["liaison"]) and pw_ok("claude", PWD["claude"])
          and pw_ok("ha-mcp", PWD["ha_mcp"]) and pw_ok("julie", PWD["julie"]))
    check("[principal] claude admin, accès distant permis ; ha-mcp admin, local seulement",
          us["claude"]["group_ids"] == ["system-admin"] and not us["claude"]["local_only"]
          and us["ha-mcp"]["group_ids"] == ["system-admin"] and us["ha-mcp"]["local_only"])
    check("[principal] personnes Richard et Julie seulement", sorted(p["name"] for p in st["persons"]) == ["Julie", "Richard"])
    check("[principal] GitHub non validé : aucun code attendu, l'installation continue",
          "Code GitHub" not in out and "▶ Cloudflare" in out and "▶ Vigie" in out)
    items = check_recap("principal", out, "principal")
    check("[principal] récapitulatif : HA-MCP en « à faire » (Marketplace à relier à GitHub)",
          any(i["statut"] == "a_faire" and i["etape"] == "ha_mcp" and "GitHub" in i["detail"] for i in items), items)
    check("[principal] récapitulatif : comptes et liaison-central « fait »",
          any(i["statut"] == "fait" and i["etape"] == "users" for i in items)
          and any(i["statut"] == "fait" and i["etape"] == "liaison_central" for i in items))
    check("[principal] étape vigie jouée (pré-cochée car vigie_url donnée), intégration ajoutée",
          '{"etape":"vigie","ok":true,"version":"1.7.0","deja":false}' in out
          and any(e["domain"] == "vigie" for e in st["entries"]), out[-1500:])
    c = j(CLOUD + "/test/state")
    rules = c["ruleset"]["rules"]
    r1 = next(r for r in rules if r["id"] == "r1")
    check("[principal] WAF zone pleine : hôte ajouté aux règles existantes (merge), aucune règle de plus",
          len(rules) == 4 and '"ha-maison.degest.test"' in r1["expression"], [r["description"] for r in rules])
    conf = json.load(open(os.path.join(CONF, "config.json")))
    check("[principal] choix « merge » retenu pour la zone", conf.get("waf_merge.zone0123456789abcdef") is True)
    import ha_bootstrap as hb
    r2 = next(r for r in rules if r["id"] == "r2")
    check("[principal] règle Claude limitée aux chemins de HA-MCP, hôte ajouté (1.8.0)",
          hb.CLAUDE_CHEMINS in r2["expression"] and '"ha-maison.degest.test"' in r2["expression"], r2["expression"])
    check("[principal] tunnel ouvert et protégé", "refusé sans certificat" in out)
    check("[principal] aucun certificat d'appareil créé sans réponse (cert.add non posé par défaut)",
          not os.path.isdir(os.path.join(CONF, "certificats")))
    check("[principal] famille retenue pour les autres instances (julie), sans mot de passe dans la config",
          [p["username"] for p in conf.get("people", [])] == ["julie"] and PWD["julie"] not in json.dumps(conf))


def secondaire(b: Bench):
    """Résidence secondaire neuve, GitHub inutile (catalogue) : HA-MCP posé avec le mot de passe donné ; relance."""
    b.new_ha("secondaire")
    j(CLOUD + "/test/reset", {})
    ans = base_answers(profile="secondaire", instance_name="Grange", claude_password=PWD["claude"],
                       ha_mcp_password=PWD["ha_mcp"], **{"people.add": False})
    out = run("secondaire", ans)
    us, st = users()
    check("[secondaire] famille reprise (julie) + liaison-central + claude + ha-mcp",
          set(us) == {"richard", "julie", "liaison-central", "claude", "ha-mcp"}, list(us))
    check("[secondaire] julie reprise : mot de passe inconnu de Vigie → « à faire » sans valeur",
          any(i["etape"] == "users" and i["statut"] == "a_faire" and "julie" in i["detail"]
              for i in recap(out)[0]), recap(out)[0])
    check("[secondaire] HA-MCP serveur créé avec le compte ha-mcp et le mot de passe donné",
          any(e["title"] == "HA-MCP Server" for e in st["entries"])
          and any(e["title"] == "HA-MCP File & YAML Tools" for e in st["entries"]))
    check_recap("secondaire", out, "secondaire")
    c = j(CLOUD + "/test/state")
    r1 = next(r for r in c["ruleset"]["rules"] if r["id"] == "r1")
    check("[secondaire] zone déjà passée en « merge » : hôte ajouté directement aux règles existantes",
          len(c["ruleset"]["rules"]) == 4 and '"ha-grange.degest.test"' in r1["expression"]
          and "Règles WAF" not in out.split("▶ Cloudflare")[1].split("▶ Bilan")[0].replace("Règles WAF (", ""),
          [r["description"] for r in c["ruleset"]["rules"]])
    # relance : liaison-central abîmé (admin, accès Internet) et mot de passe changé → remis en ordre
    lc = us["liaison-central"]
    tamper(lc["id"])
    ans2 = dict(base_answers(profile="secondaire", instance_name="Grange", claude_password=PWD["claude"],
                             ha_mcp_password=PWD["ha_mcp"], **{"people.add": False}), login_password=PWD_OWNER,
                snapshot_before=False, snapshot_after=False)
    out = run("secondaire-relance", ans2)
    us2, st2 = users()
    lc2 = us2["liaison-central"]
    check("[relance] liaison-central remis non admin, réseau local seulement",
          lc2["group_ids"] == ["system-users"] and lc2["local_only"] is True, lc2)
    check("[relance] mot de passe de liaison-central remis à la valeur donnée", pw_ok("liaison-central", PWD["liaison"]))
    check("[relance] aucun compte en double", len(us2) == len(us))
    check("[relance] vigie déjà là, rien changé", '"deja":true' in out)
    check_recap("relance", out, "secondaire")


def tamper(uid):
    """Simule une modification à la main : liaison-central admin, accès Internet, autre mot de passe."""
    # par l'API, comme un administrateur le ferait
    import ha_bootstrap as hb
    ui = hb.UI.__new__(hb.UI)
    ui.scripted, ui.answers, ui.asked = True, {}, []
    h = hb.HA(HA, ui)
    assert h.login("richard", PWD_OWNER) is None
    h.call("config/auth/update", user_id=uid, group_ids=["system-admin"], local_only=False)
    h.call("config/auth_provider/homeassistant/admin_change_password", user_id=uid, password="Autre-mot-de-passe-123")
    h.ws_close()


def client(b: Bench, mcp: bool):
    name = "client-mcp" if mcp else "client"
    b.new_ha(name)
    j(CLOUD + "/test/reset", {})
    extra = {"client_ha_mcp": True, "claude_password": PWD["claude"], "ha_mcp_password": PWD["ha_mcp"]} if mcp else {}
    out = run(name, base_answers(profile="client", instance_name="Boulangerie Martin" if mcp else "Garage Petit",
                                 **{"people.add": [True, False], "people.name": "Martin",
                                    "people.username": "martin", "people.admin": True, "people.remote": True,
                                    "people.password": PWD["dupont"], "people.reuse": True}, **extra))
    us, st = users()
    want = {"richard", "martin", "liaison-central"} | ({"claude", "ha-mcp"} if mcp else set())
    check(f"[{name}] comptes : {sorted(want)}", set(us) == want, list(us))
    check(f"[{name}] famille jamais reprise chez un client (pas de julie)", "julie" not in us)
    check(f"[{name}] HA-MCP {'posé' if mcp else 'absent'}",
          any(e["domain"] == "ha_mcp_tools" for e in st["entries"]) == mcp)
    check(f"[{name}] vigie jouée", '"etape":"vigie","ok":true' in out)
    conf = json.load(open(os.path.join(CONF, "config.json")))
    check(f"[{name}] les comptes du client ne rejoignent pas la famille", "martin" not in json.dumps(conf.get("people")))
    check_recap(name, out, "client")


def location(b: Bench):
    b.new_ha("location")
    j(CLOUD + "/test/reset", {})
    out = run("location", base_answers(
        profile="location", instance_name="Bien 1",
        steps=["general", "users", "liaison_central", "hacs", "ha_mcp", "vigie", "cloudflare"],
        claude_password=PWD["claude"], ha_mcp_password=PWD["ha_mcp"],
        **{"people.add": [True, False], "people.name": "Dupont",
           "people.username": ["locataire", "vigie-bien1", "dupont-bien1"],
           "people.remote": True, "people.password": PWD["dupont"]}))
    us, st = users()
    check("[location] identifiants génériques refusés (locataire, vigie-bien1), dupont-bien1 accepté",
          set(us) == {"richard", "dupont-bien1", "liaison-central"}
          and out.count("est interdit") == 2, list(us))
    check("[location] jamais de compte claude ni ha-mcp, même si HA-MCP est coché", "claude" not in us
          and "ha-mcp" not in us and "HA-MCP retiré" in out)
    check("[location] locataire non admin, mot de passe donné", us["dupont-bien1"]["group_ids"] == ["system-users"]
          and pw_ok("dupont-bien1", PWD["dupont"]))
    check("[location] vigie et liaison-central", '"etape":"vigie","ok":true' in out
          and us["liaison-central"]["local_only"] is True)
    check_recap("location", out, "location")


def arret(b: Bench):
    """Réponse obligatoire absente (jeton Vigie) : arrêt propre, récapitulatif quand même, termine=false."""
    b.new_ha("arret")
    j(CLOUD + "/test/reset", {})
    a = base_answers(profile="client", instance_name="Sans jeton", **{"people.add": False})
    del a["vigie_token"]
    out = run("arret", a, expect_rc=2)
    items = check_recap("arret", out, "client", terminated=False)
    check("[arrêt] la réponse manquante est nommée (vigie_token), étape vigie en échec",
          any(i["statut"] == "echoue" and "vigie_token" in i["detail"] for i in items), items)


def illisible():
    """Tube qui ne contient pas un objet JSON : arrêt immédiat, récapitulatif minimal au même schéma."""
    for name, raw in (("illisible", b"{pas du json"), ("liste", b"[1, 2]")):
        r_fd, w_fd = os.pipe()
        os.write(w_fd, raw)
        os.close(w_fd)
        env = dict(ENV, HAB_ANSWERS=f"/dev/fd/{r_fd}", HAB_CONF_DIR=CONF, PATH=os.path.join(HERE, "bin") + ":" + ENV["PATH"])
        p = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "ha_bootstrap.py")], env=env, capture_output=True,
                           text=True, timeout=60, pass_fds=(r_fd,), stdin=subprocess.DEVNULL)
        os.close(r_fd)
        items, fin = recap(p.stdout)
        check(f"[{name}] réponses illisibles : arrêt (code 2), récapitulatif minimal",
              p.returncode == 2 and len(items) == 1 and items[0]["statut"] == "echoue" and len(fin) == 1
              and fin[0]["termine"] is False and "HAB_ANSWERS" in items[0]["detail"], p.stdout[-800:] + p.stderr[-800:])


def doc_keys():
    """Toutes les clés présentes dans le code (statiquement) et posées pendant le banc sont documentées."""
    doc = open(DOC).read()
    documented = set(re.findall(r"`([a-z_][a-z0-9_.<>]*)`", doc))
    src = open(os.path.join(ROOT, "ha_bootstrap.py")).read()
    static = set(re.findall(r'ui\.(?:ask|menu|yesno|checklist|info)\(\s*"([^"]+)"', src))
    static |= set(re.findall(r'account_password\("([^"]+)"', src))

    def doc_has(k):
        if k in documented:
            return True
        return any(re.fullmatch(d.replace(".", r"\.").replace("<sid>", "[a-z_]+").replace("<key>", "[a-z_.]+"), k)
                   for d in documented if "<" in d)
    miss_static = sorted(k for k in static if not doc_has(k))
    check("[doc] chaque clé du code est dans docs/cles-reponses.md", not miss_static, miss_static)
    miss = sorted(k for k in ASKED if not doc_has(k))
    check("[doc] chaque question posée pendant le banc est documentée", not miss, miss)


def main():
    b = Bench()
    try:
        principal(b)
        secondaire(b)
        client(b, mcp=False)
        client(b, mcp=True)
        location(b)
        arret(b)
        illisible()
        doc_keys()
    finally:
        b.close()
    bad = [r for r in RES if not r[1]]
    print(f"\n════ {len(RES) - len(bad)}/{len(RES)} vérifications OK ════  (traces : {WORK})")
    for n, _, d in bad:
        print(f"  ✖ {n}\n     {d[:800]}")
    if not bad:
        shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
