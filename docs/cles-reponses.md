# ha-bootstrap 1.8.0 — clés de réponse (lancement sans saisie)

Vigie lance `ha_bootstrap.py` avec `HAB_ANSWERS` = chemin d'un **tube** (ex. `/dev/fd/3` hérité, ou un FIFO) qui
contient **un objet JSON** `{clé: réponse}`. Le script le lit une seule fois au démarrage ; rien n'est écrit sur
disque. Dès que `HAB_ANSWERS` est présent, le script est en **mode réponses** : aucune fenêtre, aucune lecture du
clavier.

## Règles générales

- **Types** : `ask` → chaîne ; `yesno` → `true`/`false` (ou "oui"/"non") ; `menu` → une des valeurs listées ;
  `checklist` → liste de valeurs ; `info` → ignorée (`"ok"`).
- **Plusieurs passages** sur la même question (ex. `people.add`) : une **liste**, consommée dans l'ordre.
  Une liste vide est une réponse manquante. Exception : `checklist` reçoit une liste de valeurs (plusieurs passages :
  liste de listes).
- **Clé absente** : la valeur par défaut indiquée ci-dessous est prise. S'il n'y en a pas (« obligatoire »), le script
  **s'arrête** (code 2) en nommant la clé ; le récapitulatif JSON est quand même écrit (`"termine": false`).
- **Valeur refusée** (format, identifiant interdit…) : la valeur suivante de la liste est essayée ; trois refus →
  arrêt.
- **Mots de passe** : jamais affichés en mode réponses, jamais dans le journal ni le récapitulatif. 12 caractères
  au moins.
- **Journal** (`~/.config/ha-bootstrap/logs/`) : chaque clé lue y est notée `[clé <nom>]` (ou `(par défaut)`), jamais sa
  valeur.
- **Clés stables** : une nouvelle question = une nouvelle clé, ajoutée à ce document dans la même version
  (vérifié par `tests/run_profils.py`).

## Clés communes à tous les profils

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `target` | menu | VM dont le nom contient « haos »/« home », sinon `url` | VM Proxmox (vmid), `new` (création interactive : à éviter), `url`. Inutile si `HAB_URL` est donnée. |
| `url` | ask | obligatoire si `target` = `url` | Adresse locale, ex. `http://10.10.20.30:8123`. |
| `start_vm` | yesno | `true` | Démarrer la VM si elle est arrêtée. |
| `vm_ip` | menu | 1re adresse | VM à plusieurs adresses IPv4. |
| `new_vm` | info | — | Création de VM (interactif seulement). |
| `snapshot_before` | yesno | `true` | Instantané Proxmox avant. |
| `snapshot_after` | yesno | `true` | Instantané Proxmox à la fin. |
| `snapshot_before.fallback`, `snapshot_after.fallback` | menu | `backup` (avant) / `continue` (après) | Stockage sans instantané : `backup`, `continue`, `stop`. |
| `snapshot_before.storage`, `snapshot_after.storage` | menu | stockage retenu ou le 1er | Stockage de la sauvegarde complète. |
| `snapshot_before.nobackup`, `snapshot_after.nobackup` | yesno | `false` | Continuer sans aucun stockage de sauvegarde. |
| `snapshot_before.continue`, `snapshot_after.continue` | yesno | `false` | Continuer si la sauvegarde complète échoue. |
| `backup_job` | yesno | `true` | Programmer la sauvegarde Proxmox si rien ne couvre la VM. |
| `backup_job.target` | menu | 1re tâche existante | Ajouter la VM à une tâche (`backup-…`) ou `new`. |
| `backup_job.storage` | menu | stockage retenu ou le 1er | Stockage de la nouvelle tâche. |
| `backup_job.when` | menu | `03:00` | `03:00`, `sun 03:00`, `mon..fri 03:00`. |
| `backup_job.keep` | menu | `keep-daily=7,keep-weekly=4,keep-monthly=3` | Ou `keep-last=3`, `keep-daily=14,keep-weekly=8,keep-monthly=12`. |
| `owner_intro` | info | — | Instance neuve. |
| `owner_name` | ask | obligatoire (instance neuve) | Nom affiché du propriétaire. |
| `owner_username` | ask | identifiant retenu sur ce serveur | Identifiant du propriétaire. |
| `owner_password` | ask (secret) | obligatoire (instance neuve) | Mot de passe du propriétaire. |
| `owner_password2` | ask (secret) | = `owner_password` | Confirmation (facultative en mode réponses). |
| `login_username` | ask | identifiant retenu | Instance déjà accueillie : administrateur qui se connecte. |
| `login_password` | ask (secret) | obligatoire (instance existante) | Son mot de passe (liste pour plusieurs essais). |
| `login_mfa` | ask | obligatoire si double authentification | Code à 6 chiffres. |
| `mode` | menu | `all` | `all`, `liaisons` (= `--liaisons`), `vigie` (= `--vigie`). |
| `profile` | menu | dernier profil, sinon `principal` | `principal`, `secondaire`, `location`, `client`, `centrale`, `perso`. |
| `instance_name` | ask | nom actuel, sinon celui du profil | Nom de l'instance. |
| `steps` | checklist | étapes du profil (voir plus bas) | Étapes à jouer : `general`, `updates`, `users`, `liaison_central`, `hacs`, `ha_mcp`, `acces_distant`, `remote_ha`, `liaisons`, `vigie`, `cloudflare`. En mode réponses, les choix retenus à l'écran sur ce serveur sont ignorés : sans cette clé, ce sont toujours les étapes du profil. |
| `coords` | ask | coordonnées retenues ; vide = inchangé | `47.6012, 1.3335`. |
| `error.<sid>` | menu | `skip` pour `hacs` et `downloads` (boutique facultative) ; **obligatoire** sinon | Étape en échec : `retry` (3 au plus), `skip`, `stop`. `<sid>` : `general`, `updates`, `users`, `liaison_central`, `hacs`, `downloads`, `restart`, `ha_mcp`, `acces_distant`, `liaisons`, `vigie`, `cloudflare`. |
| `summary` | info | — | Bilan. |
| `secrets` | info | — | Rappel des mots de passe (interactif seulement). |
| `secret.noted` | yesno | — | « C'est noté » (interactif seulement : en mode réponses, rien n'est affiché ni attendu). |
| `_stop` | yesno | — | Annulation d'une fenêtre (interactif seulement). |

### Comptes des personnes (`users`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `people.reuse` | yesno | `true` | Reprendre les personnes de la famille déjà créées depuis ce serveur (profils `principal`, `secondaire`, `centrale`, `perso` seulement ; **jamais** `location` ni `client`). |
| `people.renew` | yesno | `false` | Renouveler le mot de passe d'un compte existant. |
| `people.renew.who` | menu | obligatoire si `people.renew` | Identifiant du compte. |
| `people.add` | yesno (liste) | `true` au 1er passage si personne d'autre que le propriétaire (toujours pour `location`) | Ajouter une personne ; ex. `[true, false]` pour une seule. |
| `people.name` | ask (liste) | obligatoire par personne ajoutée | Nom affiché. |
| `people.username` | ask (liste) | `<nom>` (`<nom>-<instance>` pour `location`) | Identifiant. Refusés pour tous : identifiants pris, `ha-mcp`, `liaison-central`, `vigie`, l'identifiant claude. |
| `people.admin` | yesno (liste) | `false` | Administrateur (jamais pour `location`). |
| `people.remote` | yesno (liste) | `true` | Connexion depuis l'extérieur. |
| `people.password` | ask (secret, liste) | facultatif | Mot de passe de chaque personne ajoutée. Absent : généré, **non transmis**, signalé « à faire » (à renouveler). |

### Compte `liaison-central` (`liaison_central`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `liaison_central_password` | ask (secret) | **obligatoire** en mode réponses (à l'écran : généré et affiché) | Mot de passe du compte `liaison-central` : non administrateur, réseau local seulement, sans personne. Compte déjà présent : droits remis ainsi et mot de passe remis à cette valeur (le compte qui lance doit être le propriétaire). |

### Comptes `claude` et `ha-mcp` (étape `ha_mcp`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `client_ha_mcp` | yesno | `false` | Profil `client` seulement : `true` = comptes claude et ha-mcp + HA-MCP. |
| `claude_username` | ask | `claude` (ou l'identifiant retenu) | Identifiant du compte claude.ai. |
| `claude_password` | ask (secret) | **obligatoire** en mode réponses quand l'étape `ha_mcp` est jouée | Compte claude : administrateur, accès extérieur permis. |
| `ha_mcp_password` | ask (secret) | **obligatoire** en mode réponses quand l'étape `ha_mcp` est jouée | Compte de service ha-mcp : administrateur, réseau local seulement. Sert aussi au serveur HA-MCP. |

Comptes déjà présents : droits remis comme ci-dessus, mot de passe remis à la valeur donnée (propriétaire requis).

### Boutique (`hacs`) — facultative

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `store_warning` | yesno | `true` | Accepter l'avertissement de la Marketplace. |
| `github_attendre` | yesno | `false` | Si GitHub doit être relié (code à saisir sur github.com) : `false` = ne pas attendre ; l'installation **continue**, HA-MCP / Remote HA non posés, noté « à faire » dans le récapitulatif. `true` = afficher le code et attendre 15 min au plus. |
| `github_code` | info | — | Code GitHub affiché (seulement si `github_attendre`). |

Un échec de la boutique (catalogue non chargé, Marketplace désactivée…) ne stoppe rien en mode réponses :
`error.hacs` et `error.downloads` valent `skip` par défaut.

### Accès distant (`acces_distant`, privé)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `github_token` | ask (secret) | obligatoire si aucun jeton gardé | Jeton GitHub lecture seule sur `Basilik41/hass-acces-distant`. |
| `remember.github_token` | yesno | `true` | Garder ce jeton sur le serveur (`secrets.json`, 600). |

### Vigie (`vigie`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `vigie_url` | ask | obligatoire | `https://hôte[:port]`, sans chemin. Sa présence pré-coche l'étape `vigie` dans **tous** les profils. |
| `vigie_token` | ask (secret) | obligatoire | Jeton `vgha_…` de ce Home Assistant. Jamais en argument, ni au journal, ni gardé. |
| `vigie_verify_ssl` | yesno | `true` | Vérifier le certificat de Vigie. |

### Liaisons (`liaisons`, profil `centrale`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `liaison.known` | checklist | instances non encore reliées | Adresses trouvées à relier (`+` = en ajouter). |
| `liaison.add` | yesno (liste) | `true` au 1er passage | Ajouter une adresse. |
| `liaison.url` | ask (liste) | obligatoire par ajout | Adresse locale de l'instance. |
| `liaison.local_only` | yesno | `true` | Comptes de liaison réseau local seulement. |
| `liaison.username` | ask | identifiant retenu | Administrateur de l'instance lue. |
| `liaison.password` | ask (secret, liste) | obligatoire | Son mot de passe. |
| `liaison.mfa` | ask | obligatoire si double authentification | Code. |
| `liaison.replace` | yesno | `false` | Refaire une liaison existante. |
| `liaison.install_remote` | yesno | `true` | Installer Remote HA sur l'instance lue. |

### Cloudflare (`cloudflare`)

| Clé | Type | Défaut | Rôle |
|---|---|---|---|
| `cf_token` | ask (secret) | obligatoire si aucun jeton gardé | Jeton API Cloudflare. |
| `remember.cloudflare_token` | yesno | `true` | Garder le jeton sur le serveur. |
| `zone` | menu | zone retenue, sinon la 1re | Domaine (si le jeton en voit plusieurs). |
| `host_label` | ask | `ha-<instance>` ou l'hôte retenu | Début de l'adresse publique. |
| `cf_mode` | menu | `mtls` (ou le choix retenu) | `mtls` (certificat obligatoire) ou `login`. |
| `dns_replace` | yesno | `false` | Remplacer un enregistrement DNS existant. |
| `waf_confirm` | yesno | `true` | Appliquer les règles WAF. |
| `waf_limit` | menu | **`merge`** | Offre pleine (5 règles sur 5 en gratuit) : `merge` = ajouter l'hôte aux règles existantes (retenu ensuite pour la zone), `stop` = ne rien faire. |
| `waf_merge_confirm` | yesno | `true` | Appliquer l'ajout dans les règles existantes. |
| `cert.add` | yesno (liste) | `false` en mode réponses | Créer un certificat d'appareil `.p12` (son mot de passe n'est pas transmis : à éviter en mode réponses). |
| `cert.name` | ask (liste) | obligatoire par certificat | Nom de l'appareil. |

## Par profil

Étapes pré-cochées (clé `steps` absente) et clés à fournir.

| | `principal` | `secondaire` | `client` | `location` |
|---|---|---|---|---|
| Étapes | general, updates, users, liaison_central, hacs, ha_mcp, cloudflare (+ vigie si `vigie_url`) | idem `principal` | general, updates, users, liaison_central, hacs, vigie, cloudflare | general, updates, users, liaison_central, hacs, vigie, cloudflare |
| Famille reprise (`people.reuse`) | oui | oui | **jamais** | **jamais** |
| Comptes claude / ha-mcp | **oui** (`ha_mcp` cochée) | **oui** | seulement si `client_ha_mcp` = `true` | **jamais** (`ha_mcp` retirée même si cochée) |
| `liaison-central` | oui | oui | oui | oui |
| Identifiant de personne | libre | libre | libre | propre au logement (ci-dessous) |

### Clés à fournir pour un lancement complet sans saisie

- **Tous** : `target` (ou `HAB_URL`), `profile`, `instance_name`, puis
  - instance neuve : `owner_name`, `owner_username`, `owner_password` ;
  - instance existante : `login_username`, `login_password` ;
  - `liaison_central_password` ;
  - `vigie_url`, `vigie_token`, `vigie_verify_ssl` (étape vigie) ;
  - `cf_token` (si aucun jeton gardé sur le serveur), `host_label` conseillé ;
  - `people.add` (`false` pour aucune personne ; sinon liste) et, par personne, `people.name`, `people.username`,
    `people.password` (+ `people.admin`, `people.remote`).
- **principal, secondaire** : en plus `claude_password`, `ha_mcp_password`.
- **client** : `client_ha_mcp` (`false` par défaut) ; si `true`, `claude_password`, `ha_mcp_password`.
- **location** : `people.add` = `[true, false]`, `people.name`, `people.username` propre au logement,
  `people.password`.

### Identifiant du locataire (`location`)

Forme **nom puis logement**, ex. `dupont-bien1` : au moins deux parties séparées par `-`, `.` ou `_`. Refusé si une
partie (chiffres retirés au début ou à la fin) vaut `locataire`, `invite`, `guest`, `user`, `tenant` ou `vigie`
(ex. `locataire`, `guest2-bien1`, `vigie-bien1`), ou s'il n'y a qu'une partie.

## Récapitulatif final (sortie standard)

Après le bilan — ou à l'arrêt — une ligne JSON par élément, puis une ligne de fin. Schéma **fermé** (aucune autre
clé, aucune autre valeur) :

```json
{"type":"recap","statut":"fait","etape":"users","detail":"Comptes : créés : julie ; déjà là : aucun"}
{"type":"recap","statut":"a_faire","etape":"ha_mcp","detail":"homeassistant-ai/ha-mcp non installé : Relier la Marketplace à GitHub : …"}
{"type":"fin","version":"1.8.0","profil":"principal","termine":true,"fait":9,"echoue":0,"a_faire":4}
```

- `statut` : `fait`, `echoue`, `a_faire`.
- `etape` : une des étapes (`general`, `updates`, `users`, `liaison_central`, `hacs`, `ha_mcp`, `acces_distant`,
  `remote_ha`, `liaisons`, `vigie`, `cloudflare`) ou `cible`, `connexion`, `instantane`, `sauvegarde`,
  `sauvegarde_programmee`, `downloads`, `restart`, `bilan`.
- `detail` : 300 caractères au plus, sans aucun secret (mots de passe, jetons, adresse de Vigie masqués `•••`).
- Ligne de fin : `type`, `version`, `profil` (`principal`, `secondaire`, `location`, `client`, `centrale`, `perso`,
  ou `reprise` pour `--vigie` / `--liaisons`), `termine` (`false` après un arrêt), et le nombre de lignes par statut.
- Réponses illisibles (le tube ne contient pas un objet JSON) : arrêt immédiat, une ligne `echoue` (`etape` = `cible`)
  et la ligne de fin.
- `target` = `new` (création de VM) est refusé en mode réponses : donner le vmid ou `HAB_URL`.

L'étape vigie écrit en plus sa propre ligne, inchangée depuis 1.6.0 :
`{"etape":"vigie","ok":true,"version":"1.8.0","deja":false}`.
