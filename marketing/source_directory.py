"""Reconcile the supplied organisation directories before saving references."""

import csv
import io
import re
from urllib.parse import urlsplit

from .prospect_import import ImportProblem, clean, normalize, web_url
from .source_catalogue import COUNTRIES


FIELDS = ("Pays", "Secteur", "Organisation", "Sigle", "URL", "Statut")
REGIONAL = "Organisations régionales (UEMOA / Afrique)"
DIRECTORY_LIMIT = 256 * 1024


def url_key(value):
    url = urlsplit(value)
    return ((url.hostname or "").removeprefix("www."), url.path.rstrip("/"), url.query, url.fragment)


def read_directory(csv_file, markdown_file):
    def read(file):
        content = file.read(DIRECTORY_LIMIT + 1)
        if len(content) > DIRECTORY_LIMIT:
            raise ImportProblem("Taille maximale par fichier dépassée (256 Kio).")
        return content.decode("utf-8-sig")

    try:
        csv_rows = csv.reader(io.StringIO(read(csv_file)), delimiter=";", strict=True)
        if tuple(next(csv_rows, ())) != FIELDS:
            raise ImportProblem("Colonnes CSV attendues : " + ", ".join(FIELDS) + ".")
        csv_records = [tuple(value.strip() for value in row) for row in csv_rows if row]
        markdown_records = []
        heading = ""
        for line in read(markdown_file).splitlines():
            section = re.fullmatch(r"## (.+) \(\d+\)\s*", line)
            if section:
                heading = section[1]
            elif line.startswith("| "):
                fields = [field.strip() for field in line.strip("|").split("|")]
                if fields == ["Secteur", "Organisation", "Sigle", "Site web", "Statut"]:
                    continue
                if len(fields) != 5 or not heading:
                    raise ImportProblem("Ligne illisible dans le tableau Markdown.")
                link = re.fullmatch(r"\[[^\]]+\]\((https?://[^)]+)\)", fields[3])
                if not link:
                    raise ImportProblem("Lien HTTP(S) manquant dans le tableau Markdown.")
                markdown_records.append((heading, *fields[:3], link[1], fields[4]))
    except (UnicodeDecodeError, csv.Error) as error:
        raise ImportProblem("Les deux fichiers doivent être lisibles en UTF-8.") from error

    if not csv_records or sorted(csv_records) != sorted(markdown_records):
        raise ImportProblem("Les deux versions de l’annuaire doivent contenir les mêmes entrées.")
    countries = {normalize(label): code for code, label in COUNTRIES.items()}
    countries[normalize(REGIONAL)] = ""
    keyed = {}
    for row in csv_records:
        if len(row) != len(FIELDS):
            raise ImportProblem("Une ligne de l’annuaire comporte un nombre incorrect de colonnes.")
        country, sector, name, acronym, url, status = row
        if normalize(country) not in countries or status not in {"vérifié", "non vérifié"}:
            raise ImportProblem("Pays ou statut inconnu dans l’annuaire.")
        url, _ = web_url(url, "Site de l’organisation")
        entry = (countries[normalize(country)], clean(sector, 100, "Secteur", True),
                 clean(name, 240, "Organisation", True), clean(acronym, 80, "Sigle"), url, status)
        key = url_key(url)
        if key in keyed and keyed[key] != entry:
            raise ImportProblem("Une même URL identifie plusieurs entrées de l’annuaire.")
        keyed[key] = entry
    return list(keyed.values())
