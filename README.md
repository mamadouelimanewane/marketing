# Direction commerciale IA

Poste de travail commercial de Mamadou pour son portefeuille de logiciels. Le pilote couvre le catalogue vérifiable, les plans marketing, les prospects, le CRM, les brouillons de courriel et les démonstrations guidées.

## Démarrage sous Windows

Prérequis : Python 3.12.

~~~powershell
cd C:\gravity\marketing
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn marketing.app:app --host 127.0.0.1 --port 8765
~~~

Ouvrez [le portefeuille local](http://127.0.0.1:8765). La base SQLite est créée au premier démarrage dans le dossier data, ignoré par Git. Gardez le serveur administrateur sur l’interface locale.

Pour les invitations de démo, lancez le service invité dans un deuxième terminal, depuis le même dossier.

~~~powershell
.\.venv\Scripts\python.exe -m uvicorn marketing.demo_guest:app --host 127.0.0.1 --port 8766
~~~

Les deux processus utilisent la même base locale. Pour des invitations distantes, publiez uniquement le service invité derrière un domaine HTTPS et donnez aux deux processus la même origine dans la variable MARKETING_GUEST_BASE_URL. Ils doivent continuer à partager la même base. Les invitations par défaut restent locales.

## Supervision et HTTPS

Le superviseur peut lancer et relancer le CRM, le serveur invité et les agents. Les services locaux écoutent sur des ports de boucle locale. Les journaux sont dans le dossier data, ignoré par Git.

~~~powershell
.\.venv\Scripts\python.exe scripts\run_services.py --quick-tunnel --restart
~~~

Le mode temporaire utilise le binaire Cloudflare officiel dans data/bin/cloudflared.exe et publie seulement le port invité. Si le nom du tunnel ne répond pas, le service invité essaie le mode HTTPS local, avec data/tls/guest.crt et data/tls/guest.key. Le certificat local est autosigné. La tâche Windows GravityMarketing relance le superviseur à l’ouverture de session. Pour conserver une adresse publique et fonctionner lorsque le PC est éteint, installez les services sur un hôte permanent avec un domaine HTTPS stable. [Configuration d’un tunnel Cloudflare stable](https://developers.cloudflare.com/tunnel/get-started/)

Les agents locaux recensent les actions dues et les démos proches de l’expiration. Ils préparent les brouillons de relance liés aux tâches dues et aux premiers contacts autorisés. Les brouillons restent dans la file de validation. La page Connexions affiche l’heure du dernier passage.

## Retrouver une fonction ou un dossier

La recherche générale ouvre les fonctions, produits, entreprises, opportunités, actions et dossiers du cycle client. Filtrez les résultats par catégorie et produit. La recherche accepte les mots-clés avec ou sans accents. Les simulations financières restent accessibles depuis leur espace. Le tableau de bord présente les mises en service et échéances d’abonnement à suivre.

## Agents commerciaux

Ouvrez **Agents** dans Torodo et choisissez un produit et un marché. Les profils clients, les sources recommandées, les capacités approuvées et les priorités du CRM suivent cette sélection. Un nouveau produit du portefeuille apparaît automatiquement dans les deux agents. Une mission peut utiliser un profil enregistré ou une cible propre à la recherche.

La prospection peut filtrer la base d’entreprises par pays et secteur. Pour le Sénégal, les attributions publiques d’Appeldoffres constituent une autre source, disponible sans clé d’IA et utilisable pour tout produit pertinent. Torodo parcourt au plus six pages du référentiel. Chaque résultat doit nommer une entreprise et fournir un lien vers la publication d’origine. La mission distingue la preuve et la correspondance avec la cible.

Relisez chaque source et sélectionnez jusqu’à cinq entreprises pour préparer leurs brouillons. La mission garde les liens vers les brouillons et permet de réexaminer les résultats écartés. Les messages reprennent le profil et les preuves du produit choisi. Les destinataires et leurs autorisations restent à renseigner dans le circuit de validation.

Pour activer la recherche web sur Vercel, renseignez la variable de production sensible `TORODO_OPENAI_API_KEY` pour le CRM et le service planifié qui partage sa base Turso. Pour Windows, fournissez-la au processus Torodo et au superviseur si la recherche doit tourner en arrière-plan. La variable facultative `TORODO_AI_MODEL` permet de choisir un modèle qui prend en charge la recherche web et les réponses structurées. La mission peut être lancée depuis sa fiche ou traitée par le service planifié. Seuls le nom du produit et les critères de recherche saisis sont transmis au service web. [Recherche web dans l’API OpenAI](https://developers.openai.com/api/docs/guides/tools-web-search)

## Vérifier une capacité

1. Ouvrez la fiche Appeldoffres ou ajoutez un produit.
2. Saisissez le dossier local explicitement choisi et les fichiers relatifs autorisés. Commencez par README.md et ajoutez au besoin un fichier dans docs/, un manifeste racine ou un fichier de déclaration de routes pris en charge.
3. Lancez l'analyse. Pour chaque extrait pertinent, formulez la capacité qu'il confirme et validez-la. La fiche, les preuves, leur date et le journal des décisions restent dans la base locale.
4. Réanalysez les fichiers après une mise à jour. Les anciennes preuves et validations restent consultables dans l'historique. Seules les validations de l'analyse active sont comptées sur le tableau de bord.

Le scanner effectue une lecture statique, limite la sélection à 20 fichiers de 128 Kio chacun et exclut les chemins sensibles, les liens, les jonctions et les fichiers où il détecte un signal de secret. La détection est heuristique. Sélectionnez des documents dont les extraits peuvent être conservés localement. Une route déclarée indique une présence dans le code et requiert une vérification fonctionnelle avant toute promesse commerciale.

## Déploiement privé sur Vercel

L’entrée FastAPI est `app.py`. Activez Vercel Authentication sur **All Deployments** avant d’utiliser une base contenant des données réelles. Le CRM utilise `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` et `MARKETING_CSRF_SECRET` depuis les variables de production. La base doit être initialisée avant le déploiement.

Pour une base Turso vide, le script `python -m scripts.migrate_turso data/marketing.db` copie et contrôle un instantané SQLite avec les variables Turso fournies par l’environnement. La copie refuse une destination déjà initialisée. Les autorisations Gmail et les demandes OAuth en cours sont propres à chaque environnement. Le jeton Gmail Windows est protégé par DPAPI.

L’envoi par Gmail sur Vercel nécessite un client OAuth Web avec le retour HTTPS de l’URL de production. Fournissez son JSON dans `MARKETING_GOOGLE_CLIENT_JSON` et une clé Fernet dans `MARKETING_GMAIL_KEY`. Connectez ensuite Gmail depuis **Connexions des canaux**. L’approbation du brouillon exact et la confirmation avant chaque envoi s’appliquent dans les deux environnements.

Les analyses de dépôts du PC s’exécutent sous Windows. Le projet Vercel invité utilise `vercel.guest.json`, la même base Turso et `MARKETING_VERCEL_ROLE=guest`. Il n’a besoin ni du secret des formulaires administratifs ni des identifiants Gmail. Configurez son origine HTTPS dans `MARKETING_GUEST_BASE_URL` sur le projet privé pour générer les liens. Pour un lien créé sur l’ancien service, utilisez **Renouveler le lien** dans la fiche de démo après vérification des sessions existantes.

La tâche privée Vercel **preparer-relances** parcourt la base Turso toutes les quinze minutes. Elle traite les échéances et prépare des brouillons dans la file de validation. Consultez l’historique de la tâche dans **Observability → Schedules** et l’heure du dernier passage dans **Connexions des canaux**.

## Profils, sources et prospects

- **Profils clients** propose six segments pour Appeldoffres au Sénégal, avec rôles, signaux et questions à vérifier en entretien.
- **Sources** regroupe les ordres, chambres et annuaires sénégalais, les publications de marchés au Sénégal et dans la région et les références LinkedIn et Facebook. Consultez le mode et les conditions de chaque source. Les annuaires et réseaux en mode consultation sont exclus de l’import. Les publications de marchés doivent nommer l’organisation et indiquer le rôle que vous saisissez.
- **Prospects → Importer un fichier** permet de télécharger le modèle CSV, choisir la source, examiner la prévisualisation et confirmer les lignes valides. L’import attend une ligne par fait avec le nom d’organisation, le code pays, l’URL exacte, la date d’observation, un signal et le fait constaté. La confiance, le secteur, le site web, l’identifiant légal, la référence, l’année de publication et l’éditeur original sont facultatifs. Le format CSV est UTF-8, séparé par des points-virgules ou des virgules, jusqu’à 500 lignes par import.
- **Marché Public · Appeldoffres** accepte les fichiers JSON publics d’attributions du projet voisin. Par exemple, choisissez C:\gravity\marchepublic\src\data\attributions-arcop.json pour les audits sénégalais ou un fichier attributions.json dans src/data/pays/CI pour la Côte d’Ivoire. Vérifiez le pays et le nombre de publications dans l’aperçu. Une ligne sans attributaire nommé ou sans URL d’origine est écartée. Le JSON produit des signaux d’attribution publiée. Le CSV accepte aussi une soumission nominative lorsqu’elle est documentée.

Le rapprochement s’effectue dans le même pays, par identifiant légal ou par nom normalisé. Le domaine sert à détecter les cas à revoir. Les identités incompatibles sont signalées sans fusion. Les preuves différentes restent liées à la même organisation et la réimportation d’une preuve identique ne la duplique pas. Une attribution historique ne justifie à elle seule ni un besoin actuel ni une autorisation de contact.

## Lancer et suivre un produit

1. **Lancements** présente l’inventaire de C:\gravity, les segments et canaux proposés, ainsi que les adaptations produit à vérifier. Préparer un lancement crée une fiche À vérifier et un premier profil. Les copies, archives et projets sur mesure ne sont pas ajoutés automatiquement au portefeuille. La boutique de robes attend l’identification de son dépôt et la confirmation de son modèle de vente.
2. **Profils clients** permet de définir, par produit et par pays, la cible, les rôles, les signaux et les sources. Les mêmes organisations peuvent avoir des opportunités pour plusieurs produits. Facebook est une piste de repérage manuel d’entreprises, notamment pour la mode et le commerce. Les faits importés doivent provenir d'une publication dont l’usage est permis.
3. **Prospects** permet d’ouvrir une opportunité, choisir le produit et le profil compatibles avec le pays et définir la première action. Qualifiez l’opportunité à partir des observations de l’organisation et des capacités approuvées du produit.
4. **Pipeline** regroupe les étapes, les actions dues, les relances, les notes et les changements d’état. Une relance peut être replanifiée ou marquée effectuée. Le tableau filtre par produit et par étape. Une opportunité clôturée conserve son historique et ses actions en attente sont suspendues.

### Barème de qualification

| Facteur | Points | Justification |
| --- | --- | --- |
| Adéquation au profil | 40 | Une correspondance partielle vaut 20 et une correspondance confirmée vaut 40. Il faut une observation de l’organisation et l’explication de son lien avec la cible. |
| Signal observé | 35 | Attribution 35, soumission 30, activité 25, inscription 10. Les plafonds de confiance et d’ancienneté s’affichent sur la fiche. Une attribution ou soumission publiée au moins trois années civiles auparavant est plafonnée à 10. |
| Capacité vérifiée | 25 | Une capacité de l’analyse active, approuvée et reliée au besoin. Réévaluez ce facteur si la preuve ou le libellé approuvé change. |

Les hypothèses d’entretien sont conservées hors du score. Les relances sont des tâches locales que Mamadou peut traiter et consigner. Les envois et notifications externes ne sont pas automatisés dans ce lot.

## Préparer une offre chiffrée

Depuis une opportunité, ouvrez **Préparer l’offre**. Saisissez les lignes de service ou d’abonnement, la validité et les conditions. Torodo calcule les montants HT en F CFA par périodicité et consigne l’enregistrement dans l’historique de l’opportunité. **Offres** liste les brouillons et les filtre par produit. Le formulaire prépare un document interne.

## Du devis au suivi de l’abonnement

Dans **Versions du devis**, figez le brouillon de l’offre à relire. Chaque version conserve ses lignes, conditions et montants HT. Une version permet de préparer un contrat. Renseignez ses clauses et dates, puis consignez une signature déjà obtenue avec la référence de la preuve et la clé du propriétaire.

Le contrat signé ouvre un suivi d’abonnement par périodicité récurrente. Le suivi propose la mise en service, la suspension, la reprise, le renouvellement et la résiliation, avec historique. Les échéances mensuelles et annuelles gardent le jour anniversaire dans la limite des jours du mois. La page **Abonnements** permet de filtrer par produit et état. Les opérations de ce parcours sont internes.

## Suivre la mise en service et garder les justificatifs

Depuis un abonnement, **Mise en service** ouvre une checklist avec référent, date cible et suivi des blocages. Le contrat et l’abonnement donnent accès aux pièces du dossier. Les pièces du contrat sont consultables depuis ses abonnements. Un dépôt propre à un abonnement reste visible dans cet abonnement et son contrat parent. Le coffre prend en charge PDF, PNG et JPEG dans la limite de 1 Mio.

Configurez `MARKETING_VAULT_KEY` avec une valeur aléatoire de 32 octets encodée en 64 chiffres hexadécimaux. En production, utilisez une variable secrète du projet d’administration et conservez une sauvegarde protégée de la clé. Les sauvegardes de la base et la clé doivent pouvoir être restaurées ensemble. Les fichiers sont chiffrés avant stockage et téléchargés via le CRM privé.

## Préparer une facture et tester les règlements

Un contrat signé permet de préparer les lignes ponctuelles. Une période d’abonnement ouvre son propre brouillon, à partir de la prise d’effet ou d’un renouvellement consigné. Les montants reprennent le devis figé et la taxe reste à documenter dans le brouillon.

Dans **Facturation → Simulations**, le scénario fictif Cabinet 360 permet de figer une échéance, consigner des règlements partiels, tester un solde et corriger une saisie. Les règlements du scénario appartiennent uniquement à l’espace de simulation. Le suivi est interne.

## Programmer les brouillons récurrents et tester Wave

Dans **Périodes de facturation → Facturation récurrente**, activez la préparation pour un abonnement actif et indiquez le délai de règlement. Le traitement planifié reprend les dates du contrat et conserve un brouillon par période. La suspension interrompt la préparation pendant la période suspendue, et la reprise utilise le prochain anniversaire prévu.

Le **Simulateur Wave** de l’espace Facturation reproduit hors ligne des notifications Checkout signées. Il rapproche les montants fictifs selon la référence, la devise et l’identité de transaction et garde l’historique des rejets et répétitions. Aucun portefeuille ou identifiant marchand n’est requis. [Notifications Wave Checkout](https://docs.wave.com/webhook)

## Préparer les reçus et relances d’impayés

Dans un brouillon récurrent, vérifiez les montants puis consignez le numéro et la date d’une facture déjà émise. Chaque règlement constaté est associé à la facture, avec sa référence et son justificatif. Le reçu concerne un règlement individuel. Une correction conserve la trace de la saisie et retire le reçu correspondant.

Dans **Facturation**, choisissez **Impayés échus** pour ouvrir une relance. Le brouillon reprend l’échéance, les règlements constatés et le reste dû. Il disparaît dès que le solde est nul. Les aperçus sont internes. Le téléchargement du texte d’un document réel exige le visa personnel pour la version affichée. Cette fonction consigne des paiements déjà reçus et ne possède aucun canal d’envoi.

L’onglet **Reçus et impayés** du simulateur Wave utilise une facture mensuelle fictive déjà échue. Son dossier permet de vérifier l’évolution de la relance après des règlements partiels et de consulter les reçus fictifs.

## Contrôler les encaissements et exporter le relevé comptable

Dans **Facturation → Encaissements et export**, choisissez le produit et les dates. Le total facturé suit la date d’émission. Le total encaissé suit la date de chaque mouvement et déduit les corrections à leur date. Les soldes et impayés sont calculés à la date de fin, y compris pour les factures émises avant le début du filtre. La vue réelle reprend les factures d’abonnement déjà émises et consignées. L’onglet **Simulation Wave** reprend uniquement les dossiers Wave fictifs.

Le téléchargement d’un ZIP demande un nouveau visa personnel pour la sélection affichée. Il contient trois CSV UTF-8 séparés par des points-virgules, avec des montants entiers en F CFA. `factures.csv` reprend les factures émises pendant la période et leur solde à la clôture. `reglements.csv` contient les mouvements de la période, dont les corrections sous forme de montants négatifs. `impayes.csv` contient les factures échues avec leur reste dû à la clôture. Chaque ligne identifie l’environnement réel ou fictif.

## Journal comptable et rapprochement bancaire

Le **Journal comptable** présente les écritures équilibrées des factures émises, des règlements consignés et de leurs corrections. Filtrez par produit et dates dans le journal réel ou un espace fictif. Le CSV utilise les comptes libellés de Torodo et chaque ligne renvoie à sa facture. Le téléchargement demande un visa personnel lié à la sélection et à son contenu.

Dans **Facturation → Rapprochement bancaire**, importez un CSV UTF‑8 en XOF et utilisez le même libellé pour un même compte. Colonnes du modèle intégré : `identifiant;date;libelle;montant;devise;reference`. Les dates acceptées sont AAAA-MM-JJ et JJ/MM/AAAA. Le montant signé peut être remplacé par les colonnes `debit` et `credit`. Gardez un identifiant de mouvement stable entre les relevés. Un réimport identique ne crée aucun mouvement, et un identifiant dont les données diffèrent bloque le lot.

Le rapprochement lie un crédit du relevé à un virement déjà consigné, de même montant et à trois jours près. La référence commune signale une proposition forte. Les écarts, débits et crédits non identifiés restent disponibles pour examen. La confirmation ou le retrait d’un lien requiert un visa personnel et reste dans l’historique. Un import ou un rapprochement ne crée aucun règlement et ne modifie aucun solde. Le scénario **Simulation bancaire** inclut un relevé fictif Cabinet 360.

## Grand livre, balance et clôture mensuelle

Le **Grand livre** détaille les écritures par compte avec le solde après chaque ligne. La **Balance comptable** reprend les soldes d’ouverture, les mouvements et les soldes de fin au débit et au crédit. Les deux vues reprennent le journal et se filtrent par produit, dates et espace. Leur CSV demande le visa personnel.

La **Clôture mensuelle** couvre tous les produits de l’espace, car les relevés peuvent être partagés. Renseignez les soldes d’ouverture et de fin du relevé de chaque compte. La clôture vérifie leur concordance avec les mouvements importés et, si le mois précédent est clôturé, la continuité du solde d’ouverture. Les écarts entre le journal et les relevés restent détaillés et demandent une justification avant le visa. La clôture est disponible après la fin du mois.

Le visa fige un dossier ZIP avec le journal, le grand livre, la balance et les contrôles bancaires. Tant qu’une clôture est active, les écritures et rapprochements datés jusqu’à la fin du mois sont protégés. La réouverture, dans l’ordre du mois le plus récent, est motivée et visée. Le téléchargement du dossier clôturé demande son propre visa.

## Bilan, compte de résultat et tableau de trésorerie

Dans **Facturation → États financiers**, choisissez un mois visé dans l’espace réel ou fictif. Les trois états de gestion reprennent la balance archivée du mois. Le bilan distingue les créances, les dettes fournisseurs et les soldes de trésorerie. Le compte de résultat déduit les charges comptabilisées des produits d’abonnement HT. Le tableau de trésorerie reprend les soldes et mouvements de la banque, des comptes mobiles et de la caisse. L’écart avec les relevés apparaît séparément.

Le ZIP regroupe les trois CSV et la référence de leur clôture. Chaque téléchargement demande le visa lié à la version active. La réouverture du mois retire cette version de la consultation et de l’export. Le référentiel des états statutaires dans l’espace OHADA est documenté dans l’AUDCIF et le SYSCOHADA révisé. [Documentation officielle de l’OHADA](https://www.ohada.org/acte-uniforme-relatif-au-droit-comptable-et-a-linformation-financiere-audcif/)

## Dépenses et factures fournisseurs

Dans **Facturation → Dépenses et fournisseurs**, préparez une facture reçue ou une dépense avec sa référence de justificatif, son produit et sa catégorie. La référence est unique par fournisseur et par espace. Renseignez le montant en XOF et le traitement de la taxe confirmé. Le visa de la pièce comptabilise la charge et la dette. Les brouillons ne figurent pas dans les états.

Consignez chaque règlement déjà effectué, même partiel, avec son canal et sa preuve. Le visa du règlement réduit le reste dû et comptabilise la sortie. Pour un virement, un débit du relevé peut être rapproché de l’écriture fournisseur correspondante. Les corrections conservent l’écriture d’origine et demandent un visa personnel. Les états affichent la dépense et la dette après la clôture visée du mois concerné. Le module ne transmet ni paiement ni message.

## Préparer et valider un courriel

1. Dans une opportunité, ouvrez **Brouillons et destinataires**. Le modèle de rédaction local combine le produit, la question du profil client, un fait sourcé concernant l’organisation et, si elle est sélectionnée, une capacité approuvée du produit. Sans capacité sélectionnée, le message propose un échange exploratoire.
2. Documentez une demande du prospect ou son consentement préalable pour l’adresse et le produit concernés. Un brouillon peut être préparé sans adresse, puis complété lorsque le destinataire est autorisé. Une opposition bloque cette adresse pour tous les produits, même si elle a été consignée avant toute autorisation.
3. Relisez le texte, les preuves et le destinataire dans la version enregistrée. Confirmez la validation et téléchargez le message exact. Toute modification du texte, du destinataire ou des preuves exige une nouvelle validation. Le téléchargement est aussi bloqué par une autorisation expirée ou modifiée, une opposition, une capacité retirée ou une opportunité clôturée.
4. Envoyez le message depuis votre messagerie, puis confirmez l’envoi manuel dans l’application. Le premier contact consigné permet de préparer une relance à la même adresse. Chaque relance a sa propre validation. Les révisions, validations, exports et envois déclarés restent traçables.

Le registre de contact documente la permission. Il ne déduit aucun consentement à partir d’une adresse publique ou d’une observation de marché. [Loi sénégalaise n° 2008-12, art. 47](https://www.wipo.int/wipolex/fr/legislation/details/6229) · [Loi n° 2008-08, art. 16](https://www.vie-publique.sn/documents/8429/loi-n-2008-08-du-25-janvier-2008-sur-les-transactions-electroniques-au-senegal)

## Générer un plan pour un produit ou un nouveau marché

Créez une fiche produit, choisissez explicitement les fichiers du dépôt à examiner, puis validez ce que les preuves établissent. Le menu **Plan marketing** accepte également un contexte de départ saisi à la main. Il propose un secteur à corriger, un segment, des sources, une approche territoriale et des textes par canal. Par exemple, une application agricole à Thiès utilise des pistes de terrain différentes d’un lancement à Abidjan ou d’un plan régional.

L’âge et le budget sont des hypothèses agrégées. Le pays, la ville ou le quartier servent à concevoir le pilote. Les plans B2B peuvent créer un profil client réutilisable dans le CRM. Les plans grand public restent des campagnes à relire, avec un parcours entrant à organiser. Seules les capacités déjà approuvées sont reprises comme capacités vérifiées.

## Préparer une démo et mesurer l’activation

Depuis une opportunité, créez une démonstration guidée avec un scénario, un texte public et trois actions. Chaque espace conserve son propre jeu fictif et sa progression. Le titre, l’objectif et les actions peuvent être personnalisés sans utiliser d’informations internes ou de données réelles.

Copiez l’invitation à sa création. Le serveur invité valide sa date d’expiration et son état à chaque action. Révoquer ou renouveler le lien ferme aussi les sessions existantes. Une ouverture est comptée après accès avec une invitation valide. L’activation correspond à la première étape terminée et apparaît dans le pipeline et l’historique CRM. Une démo est une simulation guidée et ne lance pas le dépôt du produit.

## Carnet d’adresses et canaux

Le carnet regroupe les courriels, numéros et contacts WhatsApp par organisation, avec leur provenance. Enregistrer une coordonnée ne crée aucune permission. Le statut de chaque adresse et les produits autorisés s’affichent avec les préférences gérées depuis les brouillons. Les identités expéditrices sont configurables sans stocker de mot de passe ou de jeton fournisseur.

### Gmail

- Activez Gmail API dans un projet Google Cloud. Placez le client OAuth téléchargé dans data/google-client.json. Le mode Web requiert l’URI de retour http://127.0.0.1:8765/integrations/gmail/callback. Le chemin peut être configuré avec MARKETING_GOOGLE_CLIENT_FILE. [Authentification Gmail](https://developers.google.com/workspace/gmail/api/auth/web-server)
- Dans Connexions des canaux, autorisez l’adresse expéditrice déjà déclarée. Le CRM sécurise le jeton de renouvellement via DPAPI, associée à l’utilisateur Windows. [OAuth Google pour applications installées](https://developers.google.com/identity/protocols/oauth2/native-app)
- Une fois connecté, le brouillon approuvé permet de confirmer explicitement l’envoi Gmail à l’adresse affichée. Le CRM recontrôle la version, l’autorisation et l’opposition juste avant l’appel. Une réponse ambiguë bloque la répétition automatique et renvoie vers la vérification dans la messagerie. [API d’envoi Gmail](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/send)

### WhatsApp Business

Déclarez votre numéro professionnel dans **Connexions → WhatsApp Business**. Pour démarrer avec Appeldoffres au Sénégal, ouvrez une opportunité de ce produit auprès d’un prospect sénégalais, puis sélectionnez **WhatsApp Business**. Ajoutez au carnet un numéro fourni par le prospect et consignez son accord pour ce produit. Le premier message et les relances utilisent un fait sourcé sur le prospect et, si elle est sélectionnée, une capacité approuvée du produit. Une opposition bloque le numéro pour tous les produits sur ce canal.

Validez la version exacte, puis confirmez la préparation de l’envoi. Ouvrez la conversation depuis l’écran de confirmation, vérifiez le compte expéditeur dans WhatsApp Business et envoyez le texte vous-même. Revenez dans Torodo pour consigner le premier contact ou la relance. Une modification du brouillon ou de l’accord exige une nouvelle validation. [Aide WhatsApp sur les liens de conversation](https://faq.whatsapp.com/5913398998672934) · [Politique de messagerie WhatsApp Business](https://www.whatsapp.com/legal/business-policy/)

Pour vérifier le rattachement du numéro à la Cloud API, renseignez l’identifiant du compte WhatsApp Business, celui du numéro et le jeton Meta dans `MARKETING_WHATSAPP_TOKEN`. Le parcours manuel fonctionne avec votre session WhatsApp Business. [WhatsApp Business Platform](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview/)

## Vérification

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

## Pilotage commercial

**Pilotage** ouvre une vue quotidienne des opportunités prioritaires, des actions dues, des brouillons à valider et des démos accessibles. Les résultats cumulés se comparent par produit, profil client, pays, source de la preuve ou canal du premier courriel consigné.

Dans l’historique d’une opportunité, cochez **Le prospect a répondu** en consignant la réponse. Chaque indicateur compte une opportunité une seule fois, même après plusieurs réponses ou démos. Les gains et pertes sont les clôtures enregistrées dans le pipeline. Les motifs des dernières pertes permettent de revenir directement à chaque fiche.
