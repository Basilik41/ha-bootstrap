"""Banc de bout en bout de l'étape « vigie » : vrai Home Assistant Core, Supervisor et File editor simulés (ceux du banc
principal), faux Vigie HTTPS (tests/fake_vigie.py) qui sert la VRAIE intégration Vigie, ajoutée ensuite par son vrai flux
de configuration.

Usage : python3 tests/run_e2e_vigie.py <hass> <dossier custom_components/vigie du dépôt Vigie>
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_e2e as e2e  # noqa: E402
from fake_vigie import TOKEN  # noqa: E402
from test_vigie import certs, mode  # noqa: E402

hb = e2e.hb
check = e2e.check
CFG, WORK, PWD, CONF = e2e.CFG, e2e.WORK, e2e.PWD, e2e.CONF
PORT = 18445
URL = f"https://127.0.0.1:{PORT}"
LIGNE = '{"etape":"vigie"'


def lignes(out: str) -> list[dict]:
    return [json.loads(x) for x in out.splitlines() if x.startswith(LIGNE)]


def entrees(ha) -> list[dict]:
    return ha.entries("vigie")


def base_answers(**kw):
    a = {"target": "105", "snapshot_before": False, "login_username": "richard", "login_password": PWD,
         "vigie_url": URL, "vigie_token": TOKEN, "vigie_verify_ssl": False, "summary": "ok", "snapshot_after": False}
    a.update(kw)
    return a


def sans_fuite(nom: str, out: str):
    leaks = []
    for d in ("logs", "rapports"):
        p = os.path.join(CONF, d)
        for f in os.listdir(p) if os.path.isdir(p) else []:
            txt = open(os.path.join(p, f)).read()
            if TOKEN in txt or "127.0.0.1:18445" in txt:
                leaks.append(f"{d}/{f}")
    for root, _, files in os.walk(CONF):
        for f in files:
            if TOKEN in open(os.path.join(root, f), errors="replace").read():
                leaks.append(os.path.join(root, f))
    check(f"[{nom}] jeton jamais dans la sortie, les journaux ni la configuration du script", TOKEN not in out and not leaks, str(leaks))
    check(f"[{nom}] ligne JSON sans jeton ni adresse", all(TOKEN not in json.dumps(x) and "127.0.0.1" not in json.dumps(x)
                                                         for x in lignes(out)))
    check(f"[{nom}] aucun fichier de travail laissé dans Home Assistant (.hab_prive, .hab_helper.py)",
          not [d for d in os.listdir(CFG) if d.startswith(".hab_")], str(os.listdir(CFG)))


def scenario_creation():
    """Instance neuve, profil « Logement loué » réduit à l'étape vigie (création)."""
    answers = {"target": "105", "snapshot_before": False,
               "owner_intro": "ok", "owner_name": "Richard", "owner_username": "richard",
               "owner_password": PWD, "owner_password2": PWD,
               "profile": "location", "instance_name": "Logement test", "steps": ["vigie"],
               "vigie_url": URL + "/", "vigie_token": TOKEN, "vigie_verify_ssl": False,
               "backup_job": False, "summary": "ok", "snapshot_after": False}
    out = e2e.run_script("vigie_creation", answers)
    ls = lignes(out)
    version = json.load(open(os.path.join(SRC, "manifest.json")))["version"]
    check("[création] une ligne JSON de réussite, deja faux", ls == [{"etape": "vigie", "ok": True, "version": version,
                                                                      "deja": False}], str(ls))
    mf = os.path.join(CFG, "custom_components", "vigie", "manifest.json")
    check("[création] intégration posée", os.path.exists(mf) and json.load(open(mf))["version"] == version)
    check("[création] Home Assistant redémarré pour la charger", "Redémarrage de Home Assistant (intégration Vigie)" in out)
    ha = e2e.ha_session()
    ents = entrees(ha)
    check("[création] intégration Vigie ajoutée par son flux (une entrée)", len(ents) == 1 and ents[0]["source"] == "user",
          json.dumps(ents)[:300])
    data = []
    for _ in range(30):      # Home Assistant écrit .storage avec un délai
        stored = json.load(open(os.path.join(CFG, ".storage", "core.config_entries")))
        data = [e["data"] for e in stored["data"]["entries"] if e["domain"] == "vigie"]
        if data:
            break
        time.sleep(1)
    check("[création] entrée : adresse sans « / » final, jeton, vérification du certificat non",
          data == [{"url": URL, "token": TOKEN, "verify_ssl": False}], str(data)[:200])
    flows = [f for f in ha.call("config_entries/flow/progress") if f.get("handler") == "vigie"]
    check("[création] aucun flux laissé ouvert", not flows)
    ha.ws_close()
    sans_fuite("création", out)


def scenario_reprise_deja():
    out = e2e.run_script("vigie_deja", base_answers(), args=("--vigie",))
    ls = lignes(out)
    check("[reprise] même version : deja vrai, rien posé", len(ls) == 1 and ls[0]["ok"] is True and ls[0]["deja"] is True, str(ls))
    check("[reprise] aucun redémarrage", "Redémarrage de Home Assistant" not in out)
    check("[reprise] aucune question hors de l'étape vigie (profil, étapes, sauvegarde)",
          "Type d'instance" not in out and "Ce qui sera fait" not in out and "Sauvegarde automatique" not in out)
    ha = e2e.ha_session()
    check("[reprise] entrée existante : rien changé (une seule)", len(entrees(ha)) == 1)
    ha.ws_close()
    sans_fuite("reprise", out)


def scenario_maj():
    mode(PORT, "normal", "1.7.42")
    out = e2e.run_script("vigie_maj", base_answers(), args=("--vigie",))
    ls = lignes(out)
    check("[mise à jour] nouvelle version posée", ls == [{"etape": "vigie", "ok": True, "version": "1.7.42", "deja": False}], str(ls))
    prev = os.path.join(CFG, "custom_components", ".vigie-precedent", "manifest.json")
    check("[mise à jour] ancienne gardée en .vigie-precedent", os.path.exists(prev))
    check("[mise à jour] redémarrage, entrée gardée", "Redémarrage de Home Assistant (intégration Vigie)" in out
          and "déjà ajoutée" in out)
    ha = e2e.ha_session()
    ents = entrees(ha)
    check("[mise à jour] intégration rechargée (entrée chargée)", len(ents) == 1, json.dumps(ents)[:300])
    ha.ws_close()


def scenario_echecs():
    # archive falsifiée : refusée, rien changé, ligne d'échec, arrêt (réponse « stop » comme Vigie)
    mode(PORT, "sha_faux", "1.7.50")
    out = e2e.run_script("vigie_sha", base_answers(**{"error.vigie": "stop"}), args=("--vigie",), expect_rc=2)
    ls = lignes(out)
    check("[échec] archive falsifiée : ligne d'échec", len(ls) == 1 and ls[0]["ok"] is False and "Empreinte" in ls[0]["erreur"]
          and set(ls[0]) == {"etape", "ok", "erreur"}, str(ls))
    mf = os.path.join(CFG, "custom_components", "vigie", "manifest.json")
    check("[échec] intégration en place inchangée", json.load(open(mf))["version"] == "1.7.42")
    sans_fuite("échec archive", out)
    # mauvais jeton
    mode(PORT, "normal", "1.7.42")
    out = e2e.run_script("vigie_jeton", base_answers(**{"vigie_token": "vgha_faux", "error.vigie": "stop"}), args=("--vigie",),
                         expect_rc=2)
    ls = lignes(out)
    check("[échec] jeton refusé par Vigie", len(ls) == 1 and ls[0]["ok"] is False and "jeton refusé" in ls[0]["erreur"], str(ls))
    # certificat auto-signé avec vérification demandée
    out = e2e.run_script("vigie_cert", base_answers(**{"vigie_verify_ssl": True, "error.vigie": "stop"}), args=("--vigie",),
                         expect_rc=2)
    ls = lignes(out)
    check("[échec] certificat refusé (vérification demandée)", len(ls) == 1 and "certificat" in ls[0].get("erreur", ""), str(ls))
    # adresse avec un chemin : refusée à la saisie (trois fois), rien n'est tenté
    out = e2e.run_script("vigie_url", base_answers(**{"vigie_url": URL + "/api", "error.vigie": "stop"}), args=("--vigie",),
                         expect_rc=2)
    ls = lignes(out)
    check("[échec] adresse avec un chemin refusée à la saisie", len(ls) == 1 and ls[0]["ok"] is False
          and "https, sans chemin" in out, str(ls))
    sans_fuite("échecs", out)
    # entrée absente et jeton refusé par Vigie au moment de l'ajout : flux refusé, aucune entrée, aucun flux ouvert
    ha = e2e.ha_session()
    for e in entrees(ha):
        hb.http("DELETE", f"{e2e.HA_URL}/api/config/config_entries/entry/{e['entry_id']}",
                headers={"Authorization": f"Bearer {ha.token()}"}, local=True)
    ha.ws_close()
    mode(PORT, "etat_401", "1.7.42")
    out = e2e.run_script("vigie_ajout_refuse", base_answers(**{"error.vigie": "stop"}), args=("--vigie",), expect_rc=2)
    ls = lignes(out)
    check("[échec] ajout refusé par le flux (jeton refusé) : dit", len(ls) == 1 and ls[0]["ok"] is False
          and "ajout refusé : jeton refusé par Vigie" == ls[0]["erreur"], str(ls))
    ha = e2e.ha_session()
    check("[échec] aucune entrée, aucun flux ouvert", not entrees(ha)
          and not [f for f in ha.call("config_entries/flow/progress") if f.get("handler") == "vigie"])
    ha.ws_close()
    # relance : ajoutée, intégration déjà posée
    mode(PORT, "normal", "1.7.42")
    out = e2e.run_script("vigie_ajout", base_answers(), args=("--vigie",))
    ls = lignes(out)
    ha = e2e.ha_session()
    check("[relance] ajoutée cette fois, intégration déjà posée", ls == [{"etape": "vigie", "ok": True, "version": "1.7.42",
                                                                         "deja": True}] and len(entrees(ha)) == 1, str(ls))
    ha.ws_close()


def scenario_file_editor_classique():
    """Non-régression : le passage des paramètres d'avant (Accès distant, liaisons) marche toujours."""
    ha = e2e.ha_session()
    b = hb.Bootstrap.__new__(hb.Bootstrap)
    b.ui, b.ha = ha.ui, ha
    conf = os.path.join(CFG, "configuration.yaml")
    avant = open(conf).read()
    out = b.file_editor_python(hb.LIAISON_YAML, {"action": "add", "yaml": "- host: exemple\n"})
    check("[non-régression] programme et paramètres classiques : résultat lu", out == {"ok": True}, str(out))
    check("[non-régression] import posé", "hab_liaisons.yaml" in open(conf).read()
          and os.path.exists(os.path.join(CFG, "hab_liaisons.yaml")))
    out = b.file_editor_python(hb.LIAISON_YAML, {"action": "remove"})
    check("[non-régression] import retiré, configuration.yaml comme avant", out == {"ok": True} and open(conf).read() == avant
          and not os.path.exists(os.path.join(CFG, "hab_liaisons.yaml")))
    check("[non-régression] aucun fichier de travail laissé", not [d for d in os.listdir(CFG) if d.startswith(".hab_")],
          str(os.listdir(CFG)))
    ha.ws_close()


def main():
    global SRC
    hass_bin, SRC = sys.argv[1], sys.argv[2]
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(os.path.join(CFG, "custom_components"))
    os.makedirs(os.path.join(WORK, "addon_tmp"))
    os.makedirs(os.path.join(WORK, "certs"))
    shutil.copytree(os.path.join(HERE, "fake_ha", "custom_components", "hab_fake_supervisor"),
                    os.path.join(CFG, "custom_components", "hab_fake_supervisor"))
    open(os.path.join(CFG, "configuration.yaml"), "w").write(
        "api:\nconfig:\nonboarding:\nperson:\nwebhook:\nwebsocket_api:\nhab_fake_supervisor:\nlogger:\n  default: warning\n")
    certs(os.path.join(WORK, "certs"))
    vig = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_vigie.py"), str(PORT),
                            os.path.join(WORK, "certs", "auto.pem"), os.path.join(WORK, "certs", "auto.key"), SRC],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    runner = e2e.HARunner(hass_bin)
    runner.start()
    try:
        for _ in range(50):
            try:
                mode(PORT, "normal")
                break
            except OSError:
                time.sleep(0.2)
        for _ in range(240):
            try:
                urllib.request.build_opener(urllib.request.ProxyHandler({})).open(e2e.HA_URL + "/api/onboarding", timeout=3)
                break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        scenario_creation()
        scenario_reprise_deja()
        scenario_maj()
        scenario_echecs()
        scenario_file_editor_classique()
    finally:
        runner.shutdown()
        vig.terminate()
    bad = [r for r in e2e.RESULTS if not r[1]]
    print(f"\n════ {len(e2e.RESULTS) - len(bad)}/{len(e2e.RESULTS)} vérifications OK ════")
    for n, _, d in bad:
        print(f"  ✖ {n}\n     {d[:600]}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
