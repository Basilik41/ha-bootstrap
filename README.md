# ha-bootstrap

Met en place **le socle d'une instance Home Assistant OS en une fois**, depuis le shell Proxmox.
Il pose des questions simples à l'écran, s'occupe du reste, et te guide pour les rares gestes manuels.
Rien n'est propre à une maison : noms, comptes, domaine et options se choisissent à l'écran. Tu peux donc le donner à quelqu'un d'autre.

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/Basilik41/ha-bootstrap/main/install.sh)"
```

À lancer en root dans le shell Proxmox.

Il ne faut rien installer : le script utilise uniquement Python 3.9 ou plus récent (présent sur Proxmox 7, 8 et 9), `whiptail` et `openssl`.
On peut le **relancer autant de fois qu'on veut** : chaque étape vérifie d'abord l'état réel, et ne refait que ce qui manque.
Les choix (étapes cochées, personnes créées, domaine) sont retenus **sur ce serveur Proxmox seulement**, dans `~/.config/ha-bootstrap/`. Ils sont reproposés à la prochaine instance.

## Les profils

| Profil | Pour |
|---|---|
| Maison principale | La famille et les appareils de la maison. |
| Autre bâtiment | Une résidence secondaire, un atelier… |
| Logement loué | Le compte du locataire, avec un identifiant propre au logement (ex. `dupont-bien1`). Les comptes de la famille ne sont pas repris. Jamais de compte claude ni ha-mcp. |
| Client | Un particulier ou une TPE : seulement les comptes du client. Comptes claude et ha-mcp seulement si on le demande. |
| Centrale | Une instance qui regarde plusieurs autres instances (Remote Home Assistant). |
| Personnalisé | Tu coches toi-même. |

Le profil ne fait que pré-cocher des étapes. Tout reste modifiable dans la liste, sauf deux règles fixes :
HA-MCP (comptes claude et ha-mcp) n'est jamais posé dans un logement loué, et chez un client seulement sur demande.
Maison principale et Autre bâtiment ont HA-MCP coché par défaut. Les quatre profils de site (principal, secondaire,
client, location) créent le compte `liaison-central`.

### Lancement sans saisie (Vigie)

Avec `HAB_ANSWERS` (chemin d'un tube qui contient un objet JSON `{clé: réponse}`), le script ne pose aucune question à
l'écran. Toutes les clés, par profil, sont dans [docs/cles-reponses.md](docs/cles-reponses.md). Dans ce mode :

- aucun mot de passe n'est affiché ; ceux des comptes `liaison-central`, `claude` et `ha-mcp` sont lus dans les
  réponses ;
- la boutique est facultative : sans validation GitHub, l'installation continue et le note « à faire » ;
- la fin de la sortie est un récapitulatif en lignes JSON au schéma fermé (`fait` / `echoue` / `a_faire`), sans
  secret, écrit aussi après un arrêt.

## Ce qu'il fait

| Étape | Détail |
|---|---|
| Choix de la VM | Il liste les VM Proxmox et lit l'adresse IP par l'agent QEMU. Il peut aussi créer une VM HAOS avec le script community-scripts. |
| Instantanés | Un instantané Proxmox est pris **avant** et **après** (sur proposition). Si le stockage n'en fait pas, le script propose une sauvegarde complète à la place et explique comment activer les instantanés. |
| Sauvegarde programmée | Si aucune sauvegarde Proxmox ne couvre la VM, le script propose d'en programmer une (chaque nuit à 3 h, 7 jours + 4 semaines + 3 mois). Il peut aussi ajouter la VM à une sauvegarde programmée existante. |
| Compte et écran d'accueil | Il crée le compte du propriétaire sur une instance neuve, ou se connecte (double authentification gérée). Il termine aussi l'écran d'accueil. |
| Réglages généraux | Nom, France, euro, Europe/Paris, unités métriques, coordonnées GPS, adresse interne. |
| Mises à jour | Supervisor, puis Core, puis OS. Le script attend chaque redémarrage et vérifie la version. |
| Comptes | Saisis à l'écran : nom, identifiant, administrateur ou non, accès depuis l'extérieur ou non. Il propose de reprendre les personnes de la famille créées pour une instance précédente (jamais chez un locataire ou un client), et crée aussi les personnes. |
| Compte liaison-central | Compte `liaison-central`, non administrateur, réseau local seulement, sans personne : la centrale s'en sert pour lire l'instance. S'il existe déjà, ses droits sont remis ainsi. |
| Boutique *(facultative)* | Marketplace intégrée (HA 2026.11 et plus) : il accepte l'avertissement avec ton accord et relie GitHub seulement si nécessaire. Sur un HA plus ancien : HACS avec l'app Get HACS, et le code GitHub est guidé. Si GitHub n'est pas validé, le reste de l'installation continue. |
| HA-MCP *(option)* | Laisse Claude (claude.ai) lire et régler l'instance : compte claude.ai (identifiant au choix), compte de service `ha-mcp` (administrateur, accès local seulement), serveur en « connexion Home Assistant », outils fichiers et YAML. L'URL du connecteur est affichée. |
| Remote Home Assistant *(option)* | Installé pour qu'une instance voie les entités d'autres instances. |
| Liaisons *(option)* | Relie l'instance à tes autres instances. Voir plus bas. |
| Accès distant *(option)* | Intégration privée `Basilik41/hass-acces-distant`, uniquement pour qui a un jeton d'accès. Il la pose par le File editor, en mode « réglages ». |
| Proxy inverse | Autorise `172.30.33.0/24` par l'API de HA 2026.11 (pas de YAML), puis confirme le réglage. |
| Cloudflare *(option)* | Choix de la protection, puis, dans cet ordre : certificat client demandé, règles WAF, tunnel, DNS, app Cloudflared et adresse externe. Il finit par un contrôle depuis l'extérieur. |

### Liaisons entre instances

Pour chaque instance à lire, le script :

- se connecte une seule fois avec un administrateur de l'autre instance ;
- y crée un **compte dédié** `liaison-<cette instance>` : non administrateur, réseau local seulement par défaut, avec un mot de passe que personne n'a besoin de connaître ;
- fabrique avec ce compte un jeton longue durée ;
- crée la liaison ici, **avec un filtre restrictif posé avant la première connexion** : rien n'est importé tant que la liste blanche n'est pas choisie (Remote Home-Assistant → Configurer), ce qui évite l'import total et ses milliers de doublons. Il passe pour cela par un import YAML ponctuel, retiré aussitôt avec le jeton ;
- prépare l'autre instance si elle n'a pas encore Remote Home Assistant (avec ton accord, car elle redémarre une fois).

Chaque liaison a son compte : pour en couper une, on supprime ce compte sur l'instance lue, sans toucher aux autres.

On peut relancer **seulement cette partie** : choisis « Seulement la relier à mes autres instances » au démarrage, ou ajoute `--liaisons` à la commande :

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/Basilik41/ha-bootstrap/main/install.sh)" _ --liaisons
```

### Vigie (logements loués)

Étape disponible dans tous les profils, cochée par défaut pour « Logement loué » et « Client », et dans tous les
profils quand les réponses de Vigie contiennent `vigie_url`. Elle pose l'intégration **Vigie** et la relie à Vigie, avec trois
réponses données par Vigie : son adresse (`https://…`, sans chemin), le jeton de ce Home Assistant (jamais gardé sur le
serveur, jamais en argument ni au journal) et « vérifier le certificat » (oui / non).

1. Le File editor télécharge l'intégration **depuis Vigie** (`/api/ha/v1/integration`, puis l'archive), la vérifie et la pose
   avec les règles de `installer.py` de l'intégration, copié tel quel : empreinte SHA-256 annoncée par Vigie, seulement des
   fichiers ordinaires sous `custom_components/vigie/` (`.py`, `.json`, `.yaml`), 2 Mio et 100 fichiers au plus,
   `manifest.json` du domaine `vigie` à la version annoncée. L'ancien dossier est gardé en `.vigie-precedent`. Même
   version déjà posée : rien n'est téléchargé. Une redirection n'est jamais suivie (le jeton ne part jamais ailleurs).
   Les paramètres passent par un fichier 600 dans un dossier 700, effacé dès la lecture.
2. Home Assistant redémarre s'il le faut.
3. L'intégration est ajoutée par son flux de configuration. Une entrée Vigie déjà présente n'est pas touchée.

Une ligne JSON fermée termine l'étape, sans jeton ni adresse : `{"etape":"vigie","ok":true,"version":"1.8.0","deja":false}`,
ou `{"etape":"vigie","ok":false,"erreur":"…"}`.

Seulement cette partie, sur une instance existante : « Seulement poser et relier l'intégration Vigie » au démarrage, ou
`--vigie` à la commande.

### Protection de l'accès extérieur

- **Certificat obligatoire (recommandé)** : seuls les appareils munis d'un certificat passent.
  - Les certificats sont créés par le script : un fichier `.p12` par appareil, avec un mot de passe affiché une seule fois. Ils sont signés par l'autorité de certificats gérée par Cloudflare, et les fichiers sont rangés dans `~/.config/ha-bootstrap/certificats/<hôte>/`.
  - Exceptions : `/auth/token`, dont l'app Android a besoin pour renouveler sa session, et, si HA-MCP est coché, la plage d'adresses d'Anthropic, limitée au webhook et à OAuth.
- **Mot de passe Home Assistant seulement** : plus simple, moins sûr. Aucune règle de certificat.

### Règles WAF

Le script **ne modifie jamais les règles existantes**. Les règles qu'il ajoute se terminent par `— ha-bootstrap`.

- **Zone qui a déjà une règle « certificat obligatoire »**, par exemple créée par Accès distant : il la recopie pour le nouvel hôte, ainsi que la règle Claude. Seuls l'hôte et le chemin du webhook changent. Les copies sont placées juste après la règle d'origine.
- **Règle Claude (1.8.0)** : elle ne laisse passer la plage d'Anthropic que sur les chemins de HA-MCP (webhook, découverte et jeton OAuth, `/auth/token`), jamais sur tout l'hôte. Une règle Claude d'origine qui ouvrait tout l'hôte est recopiée sous cette forme limitée (l'originale ne change pas).
- **Zone sans règle** : il crée la règle complète (certificat vérifié et non révoqué) en tête de liste.
- **Offre sans Super Bot Fight Mode** : la règle Claude saute seulement les règles personnalisées.

Une sauvegarde complète des règles est écrite avant toute modification dans `~/.config/ha-bootstrap/backups/`.
Si l'offre Cloudflare refuse une règle de plus (5 règles personnalisées en offre gratuite), le script propose
d'**ajouter le nouvel hôte dans les règles existantes** (`http.host in {…}`), sans règle de plus, et retire
ce qu'il aurait ajouté en trop. Il s'en souvient ensuite pour cette zone. Dans ce cas, une règle Claude existante qui ouvrait
tout l'hôte est limitée aux chemins de HA-MCP pour tous ses hôtes (montré avant d'appliquer). S'il ne peut pas protéger l'hôte, il **n'ouvre pas le tunnel**.
Le tunnel n'est jamais ouvert avant que la protection soit en place.

## Ce qui reste manuel (guidé à l'écran)

1. **Jeton Cloudflare**, une seule fois par serveur. Cloudflare → Mon profil → Jetons API → jeton personnalisé « ha-bootstrap », avec :
   - Compte · Cloudflare Tunnel · Modifier
   - Zone · Zone · Lire
   - Zone · DNS · Modifier
   - Zone · SSL et certificats · Modifier
   - Zone · WAF de zone · Modifier

   Ressources : ton compte et ta zone.
2. **Code GitHub** (rare) : seulement si GitHub limite les téléchargements anonymes de la Marketplace.
3. À la fin :
   - noter les mots de passe provisoires (comptes, certificats) : ils ne sont affichés qu'une fois ;
   - copier chaque `.p12` sur son appareil ;
   - si HA-MCP est coché, ajouter le connecteur dans claude.ai (l'URL exacte est affichée) ;
   - activer la double authentification.

Les jetons peuvent être gardés dans `~/.config/ha-bootstrap/secrets.json`, lisible par root seulement, si tu le choisis.
Le journal et les rapports ne contiennent aucun secret : ils sont masqués.

## En cas de problème

- Chaque étape en échec propose **Réessayer / Passer / Arrêter**. Relancer le script reprend là où il s'était arrêté.
- Retour arrière complet : l'instantané Proxmox `hab_avant_…`.
- Règles WAF : sauvegarde JSON dans `~/.config/ha-bootstrap/backups/`. Les règles ajoutées se terminent par `— ha-bootstrap`.
- Journal détaillé : `~/.config/ha-bootstrap/logs/`.

## Tests

```bash
python3 tests/run_profils.py                      # chaque profil sans saisie (faux HA 2026.11, faux Cloudflare, faux Vigie)
python3 tests/test_units.py                       # clonage et génération des règles, validations
python3 tests/run_e2e.py <venv>/bin/hass <clone de hass-acces-distant>
python3 tests/test_vigie.py <clone de vigie>/vigie/ha_integration/vigie      # étape vigie, sans Home Assistant
python3 tests/run_e2e_vigie.py <venv>/bin/hass <clone de vigie>/vigie/ha_integration/vigie
```

`HAB_VIGIE_INSTALLER=<clone de vigie>/vigie/ha_integration/vigie/installer.py` fait aussi comparer la copie embarquée à
l'original, octet pour octet.

Le banc de bout en bout fait tourner un **vrai Home Assistant 2026.11** et la **vraie intégration Accès distant**. Le reste est simulé et fidèle aux API vérifiées dans leur code source :

- Supervisor, apps et ingress du File editor ;
- Marketplace ;
- HA-MCP ;
- Cloudflare (règles, certificats clients signés par une vraie autorité de test) ;
- GitHub et `qm`.

Scénarios couverts, sur Python 3.9 et 3.13 :

- instance neuve complète ;
- relance sans aucun changement ;
- mauvais mot de passe ;
- double authentification ;
- jeton Cloudflare sans permission ;
- sous-domaine déjà pris ;
- limite de règles atteinte ;
- zone sans aucune règle, avec certificats d'appareils ;
- accès par mot de passe seulement ;
- reprise des personnes d'une instance précédente ;
- liaison vers une 2ᵉ instance réelle (vraie Remote Home Assistant des deux côtés), puis relance sans doublon ;
- compte de locataire ;
- mises à jour Supervisor, Core et OS ;
- instantané impossible.
