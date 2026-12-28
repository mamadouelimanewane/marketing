# Direction commerciale IA

Poste de travail commercial de Mamadou pour son portefeuille de logiciels. Le pilote est Appeldoffres au Sénégal. Ce dépôt contient le premier lot, consacré au portefeuille et à la vérification des capacités produit.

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

## Vérification

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

## Suite du pilote

1. Profils clients Sénégal, registre des sources et import d'organisations dédoublonné avec provenance.
2. Qualification explicable et CRM avec prochaines actions.
3. Brouillons ancrés dans les preuves, préférences de contact et validation avant usage.
4. Démonstrations isolées et temporaires, activation et mesure de la conversion.
