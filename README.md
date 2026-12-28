# Direction commerciale IA

Poste de travail commercial de Mamadou pour son portefeuille de logiciels. Le pilote Appeldoffres au Sénégal couvre le catalogue vérifiable, les profils clients, les sources de prospection et l’import d’organisations avec provenance.

## Démarrage sous Windows

Prérequis : Python 3.12.

~~~powershell
cd C:\gravity\marketing
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn marketing.app:app --host 127.0.0.1 --port 8765
~~~

Ouvrez [le portefeuille local](http://127.0.0.1:8765). La base SQLite est créée au premier démarrage dans le dossier data, ignoré par Git. Cette version est destinée à une session personnelle sur la machine locale. L'hébergement public et les comptes utilisateurs sont hors de ce lot.

## Vérifier une capacité

1. Ouvrez la fiche Appeldoffres ou ajoutez un produit.
2. Saisissez le dossier local explicitement choisi et les fichiers relatifs autorisés. Commencez par README.md et ajoutez au besoin un fichier dans docs/, un manifeste racine ou un fichier de déclaration de routes pris en charge.
3. Lancez l'analyse. Pour chaque extrait pertinent, formulez la capacité qu'il confirme et validez-la. La fiche, les preuves, leur date et le journal des décisions restent dans la base locale.
4. Réanalysez les fichiers après une mise à jour. Les anciennes preuves et validations restent consultables dans l'historique. Seules les validations de l'analyse active sont comptées sur le tableau de bord.

Le scanner effectue une lecture statique, limite la sélection à 20 fichiers de 128 Kio chacun et exclut les chemins sensibles, les liens, les jonctions et les fichiers où il détecte un signal de secret. La détection est heuristique. Sélectionnez des documents dont les extraits peuvent être conservés localement. Une route déclarée indique une présence dans le code et requiert une vérification fonctionnelle avant toute promesse commerciale.

## Profils, sources et prospects

- **Profils clients** propose six segments pour Appeldoffres au Sénégal, avec rôles, signaux et questions à vérifier en entretien.
- **Sources** regroupe les ordres, chambres et annuaires sénégalais, les publications de marchés au Sénégal et dans la région et les références LinkedIn et Facebook. Consultez le mode et les conditions de chaque source. Les annuaires et réseaux en mode consultation sont exclus de l’import. Les publications de marchés doivent nommer l’organisation et indiquer le rôle que vous saisissez.
- **Prospects → Importer un fichier** permet de télécharger le modèle CSV, choisir la source, examiner la prévisualisation et confirmer les lignes valides. L’import attend une ligne par fait avec le nom d’organisation, le code pays, l’URL exacte, la date d’observation, un signal et le fait constaté. La confiance, le secteur, le site web, l’identifiant légal, la référence, l’année de publication et l’éditeur original sont facultatifs. Le format CSV est UTF-8, séparé par des points-virgules ou des virgules, jusqu’à 500 lignes par import.
- **Marché Public · Appeldoffres** accepte les fichiers JSON publics d’attributions du projet voisin. Par exemple, choisissez C:\gravity\marchepublic\src\data\attributions-arcop.json pour les audits sénégalais ou un fichier attributions.json dans src/data/pays/CI pour la Côte d’Ivoire. Vérifiez le pays et le nombre de publications dans l’aperçu. Une ligne sans attributaire nommé ou sans URL d’origine est écartée. Le JSON produit des signaux d’attribution publiée. Le CSV accepte aussi une soumission nominative lorsqu’elle est documentée.

Le rapprochement s’effectue dans le même pays, par identifiant légal ou par nom normalisé. Le domaine sert à détecter les cas à revoir. Les identités incompatibles sont signalées sans fusion. Les preuves différentes restent liées à la même organisation et la réimportation d’une preuve identique ne la duplique pas. Une attribution historique ne justifie à elle seule ni un besoin actuel ni une autorisation de contact.

## Vérification

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

## Suite du pilote

1. Qualification explicable et CRM avec prochaines actions.
2. Brouillons ancrés dans les preuves, préférences de contact et validation avant usage.
3. Démonstrations isolées et temporaires, activation et mesure de la conversion.
