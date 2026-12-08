"""Tests unitaires : clonage des règles WAF, validations, détection des modèles."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("HAB_CONF_DIR", "/tmp/hab_units")
import ha_bootstrap as hb  # noqa: E402

SKI = "9D9721B71DD6781A5DBBF7421E38392D9FB9402F"
OAUTH = ('starts_with(http.request.uri.path, "/.well-known/")'
         ' or starts_with(http.request.uri.path, "/api/ha_mcp_tools/oauth/")')


def ad_expr(host, webhook=None, token=True, claude=True):
    """Copie de manager.waf_expression() d'Accès distant 1.7."""
    e = (f'(http.host eq "{host}")\nand not (cf.tls_client_auth.cert_verified\n'
         "         and not cf.tls_client_auth.cert_revoked\n"
         f'         and cf.tls_client_auth.cert_issuer_ski eq "{SKI}")')
    if token:
        e += '\nand not (http.request.uri.path eq "/auth/token")'
    if claude:
        w = f'http.request.uri.path eq "{webhook}"' if webhook else 'starts_with(http.request.uri.path, "/api/webhook/")'
        o = OAUTH if token else 'http.request.uri.path eq "/auth/token" or ' + OAUTH
        e += f"\nand not (ip.src in {{160.79.104.0/21}}\n         and ({w}\n              or {o}))"
    return e


def run():
    b = hb.Bootstrap.__new__(hb.Bootstrap)
    ok = fail = 0

    def t(name, cond):
        nonlocal ok, fail
        print(("✔ " if cond else "✖ ") + name)
        ok, fail = ok + bool(cond), fail + (not cond)

    src = ad_expr("ha.exemple.fr", "/api/webhook/ANCIEN123456")
    b.webhook_path = "/api/webhook/NOUVEAU987654"
    out = b._clone_expr(src, "ha-centrale.exemple.fr")
    t("hôte remplacé", 'http.host eq "ha-centrale.exemple.fr"' in out and '"ha.exemple.fr"' not in out)
    t("webhook remplacé", '"/api/webhook/NOUVEAU987654"' in out and "ANCIEN" not in out)
    t("SKI, /auth/token et OAuth conservés", SKI in out and '"/auth/token"' in out and "/api/ha_mcp_tools/oauth/" in out)
    t("structure identique hors hôte/webhook",
      out.replace("ha-centrale.exemple.fr", "H").replace("NOUVEAU987654", "W") ==
      src.replace("ha.exemple.fr", "H").replace("ANCIEN123456", "W"))

    b.webhook_path = None
    out = b._clone_expr(src, "ha-x.exemple.fr")
    t("sans webhook connu → tous les webhooks (forme générique d'Accès distant)",
      'starts_with(http.request.uri.path, "/api/webhook/")' in out and "ANCIEN" not in out)

    src2 = '(http.host in {"ha.exemple.fr" "ha-maison.exemple.fr"} and ip.src in {160.79.104.0/21})'
    out = b._clone_expr(src2, "ha-c.exemple.fr")
    t("modèle « http.host in {...} » ramené à un seul hôte", out == '(http.host eq "ha-c.exemple.fr" and ip.src in {160.79.104.0/21})')
    t("hôte lu dans eq", b._host_of(src) == "ha.exemple.fr")
    t("hôte lu dans in", b._host_of(src2) == "ha.exemple.fr")

    src3 = ad_expr("ha.exemple.fr", None, token=False)
    out = b._clone_expr(src3, "ha-c.exemple.fr")
    t("variante sans exception /auth/token conservée telle quelle",
      'http.request.uri.path eq "/auth/token" or' in out and 'and not (http.request.uri.path eq "/auth/token")' not in out)

    b.webhook_path = "/api/webhook/NOUVEAU987654"
    m = b._merge_expr(src, "ha-c.exemple.fr")
    t("fusion : hôte ajouté à l'ensemble", 'http.host in {"ha.exemple.fr" "ha-c.exemple.fr"}' in m)
    t("fusion : webhook ajouté à côté de l'ancien",
      'http.request.uri.path in {"/api/webhook/ANCIEN123456" "/api/webhook/NOUVEAU987654"}' in m)
    t("fusion : /auth/token intact", 'and not (http.request.uri.path eq "/auth/token")' in m)
    t("fusion idempotente", b._merge_expr(m, "ha-c.exemple.fr") == m)
    m2 = b._merge_expr(m, "ha-d.exemple.fr")
    t("fusion d'un 3e hôte", 'http.host in {"ha.exemple.fr" "ha-c.exemple.fr" "ha-d.exemple.fr"}' in m2)

    t("identifiants valides", all(hb.Bootstrap.check_username(u) is None for u in ("richard", "julie", "dupont-bien1", "a.b_c")))
    t("identifiants refusés", all(hb.Bootstrap.check_username(u) for u in ("Richard", "a", "jean dupont", "-x", "é")))
    t("hôtes", all(hb.HOST_RE.match(h) for h in ("ha-centrale.degestmultiservices.cc", "a.b.fr"))
      and not any(hb.HOST_RE.match(h) for h in ("ha_centrale.fr", "https://x.fr", "x", "-a.fr")))
    t("slug", hb.slugify("Bien loué n°2 — Été") == "bien-loue-n-2-ete" and hb.slugify("!!!") == "ha")
    pw = [hb.gen_password() for _ in range(200)]
    t("mots de passe : 20 caractères, variés, sans ambiguïté",
      all(len(p) == 20 and not set(p) & set("0OolI1") for p in pw) and len(set(pw)) == 200)
    hb.LOG.hide("secret-tres-long")
    t("masquage des secrets", hb.LOG.clean("a secret-tres-long b") == "a ••• b")

    # 1.5.2 / 1.5.3 : HAOS 18 : 8123 renvoie vers le port 80 (307, même chemin) ; /auth/providers en 400 tant que
    # l'accueil n'est pas fini ; la sonde ne suit AUCUNE redirection (une lecture suivie passait, l'écriture recevait 307)
    import http.server
    import threading

    class _UI:
        scripted = True

        def warn(self, *_):
            pass
    pb = hb.Bootstrap.__new__(hb.Bootstrap)
    pb.ui = _UI()

    class Redir(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:%d%s" % (srv80.server_address[1], self.path))
            self.end_headers()

        def log_message(self, *_):
            pass

    class HA(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/onboarding":
                b = b'[{"step":"user","done":false}]'
                self.send_response(200)
            else:
                b = b'{"message":"Onboarding not finished"}'
                self.send_response(400)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *_):
            pass
    srv80 = http.server.HTTPServer(("127.0.0.1", 0), HA)
    srv8123 = http.server.HTTPServer(("127.0.0.1", 0), Redir)
    for sv in (srv80, srv8123):
        threading.Thread(target=sv.serve_forever, daemon=True).start()
    p80, p8123 = srv80.server_address[1], srv8123.server_address[1]
    t("sonde : redirection jamais suivie", hb.sonde(f"http://127.0.0.1:{p8123}/api/onboarding")[0] == 307)
    t("sonde : liste des étapes lue", hb.sonde(f"http://127.0.0.1:{p80}/api/onboarding")[0] == 200)
    reel = hb.sonde

    def sonde_ports(url, timeout=5):      # 8123 -> port du redirecteur, 80 -> port du vrai HA
        return reel(url.replace("10.0.0.5:8123", f"127.0.0.1:{p8123}").replace("10.0.0.5/", f"127.0.0.1:{p80}/"), timeout)
    hb.sonde = sonde_ports
    try:
        t("port 80 trouvé (8123 redirigé, accueil pas fini)", pb.probe_base("10.0.0.5") == "http://10.0.0.5")
        hb.sonde = lambda url, timeout=5: reel(url.replace("10.0.0.5:8123", f"127.0.0.1:{p80}"), timeout)
        t("8123 classique trouvé en premier", pb.probe_base("10.0.0.5") == "http://10.0.0.5:8123")
    finally:
        hb.sonde = reel
        srv80.shutdown()
        srv8123.shutdown()
    # ── 1.7.0 : identifiant du locataire, profils, récapitulatif ──
    chk = hb.Bootstrap.check_tenant_username
    refus = ["locataire", "invite", "guest", "user", "tenant", "vigie", "locataire2", "guest2-bien1", "bien1-guest",
             "vigie-bien1", "dupont-tenant", "user.bien1", "2invite-bien", "dupont", "bien1", "12-34"]
    t("identifiant locataire : génériques refusés", all(chk(v) for v in refus), )
    t("identifiant locataire : propres au logement acceptés",
      not any(chk(v) for v in ("dupont-bien1", "martin.appart2", "dupont_bien1", "durand-gite-3", "users-bien1")))
    P = hb.PROFILES
    t("profils principal/secondaire/client/location présents", {"principal", "secondaire", "client", "location"} <= set(P))
    t("liaison_central pré-coché dans principal, secondaire, client, location",
      all("liaison_central" in P[k]["steps"] for k in ("principal", "secondaire", "client", "location")))
    t("ha_mcp : principal et secondaire oui, location jamais, client sur réponse",
      P["principal"]["mcp"] == P["secondaire"]["mcp"] == "oui" and "ha_mcp" in P["principal"]["steps"]
      and P["location"]["mcp"] == "jamais" and "ha_mcp" not in P["location"]["steps"]
      and P["client"]["mcp"] == "reponse" and "ha_mcp" not in P["client"]["steps"])
    t("famille jamais reprise chez un locataire ou un client", not P["location"]["family"] and not P["client"]["family"])
    t("toutes les étapes des profils sont connues", all(s in hb.STEP_ORDER for p in P.values() for s in p["steps"]))
    r = hb.Bootstrap.__new__(hb.Bootstrap)
    r.report = [("users", "Comptes", "ok", "créés : julie"), ("hacs", "Boutique", "passé", "GitHub"),
                ("cloudflare", "Cloudflare", "erreur", "jeton refusé cf-SECRET-123456"), ("x", "?", "ok", "")]
    r.next_steps = [("ha_mcp", "Relier GitHub")]
    r.secrets_out = [("julie", "MotDePasse-Julie-123")]
    r.cur_step = "vigie"
    hb.LOG.hide("cf-SECRET-123456")
    items = r.recap_items(arret="réponse manquante : vigie_token MotDePasse-Julie-123")
    t("récapitulatif : statuts fait / a_faire / echoue", [i["statut"] for i in items]
      == ["fait", "a_faire", "echoue", "fait", "a_faire", "echoue"])
    t("récapitulatif : schéma fermé, étapes de la liste", all(set(i) == {"type", "statut", "etape", "detail"}
                                                              and i["etape"] in hb.RECAP_ETAPES for i in items))
    t("récapitulatif : étape inconnue → bilan", items[3]["etape"] == "bilan" and items[3]["detail"])
    t("récapitulatif : secrets masqués", "SECRET" not in str(items) and "MotDePasse" not in str(items))
    # 1.8.0 : exception « Claude » limitée aux chemins de HA-MCP
    large = '(http.host eq "ha.exemple.fr" and ip.src in {160.79.104.0/21})'
    lim = hb.claude_limitee(large)
    t("skip large limité aux chemins de HA-MCP", lim.startswith('(http.host eq "ha.exemple.fr" and ip.src in')
      and hb.CLAUDE_CHEMINS in lim and '"/.well-known/"' in lim and '"/auth/token"' in lim)
    t("skip large à plusieurs hôtes limité, hôtes gardés",
      '"a.x" "b.x"' in hb.claude_limitee('(http.host in {"a.x" "b.x"} and ip.src in {160.79.104.0/21})'))
    t("forme déjà limitée : inchangée", hb.claude_limitee(lim) == lim)
    t("forme inconnue : jamais devinée", hb.claude_limitee('(ip.src.country ne "FR")') == '(ip.src.country ne "FR")')
    b.webhook_path = None
    t("modèle large cloné puis limité", hb.claude_limitee(b._clone_expr(large, "ha-c.exemple.fr"))
      == f'(http.host eq "ha-c.exemple.fr" and ip.src in {{160.79.104.0/21}} and {hb.CLAUDE_CHEMINS})')
    print(f"\n{ok}/{ok + fail} OK")
    return fail == 0


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
