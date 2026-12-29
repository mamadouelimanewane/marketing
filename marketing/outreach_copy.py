"""Rédaction locale avec contexte commercial et preuves explicites."""

from datetime import date
import re

from .source_catalogue import COMPANY_FILE_SOURCE


KINDS = {"intro": "Premier contact", "followup": "Relance"}
PERMISSION_TYPES = {"consent": "Consentement préalable", "request": "Échange demandé par le prospect"}


def single_line(value):
    return " ".join(value.split())


def compose_message(context, observation, capacity, kind, previous_sent_on=None):
    product = single_line(context["product_name"])
    prospect = single_line(context["prospect_name"])
    if kind == "followup":
        subject = f"Suite à notre message sur {product}"
        sent_date = date.fromisoformat(previous_sent_on).strftime("%d/%m/%Y")
        introduction = f"Je fais suite à mon courriel du {sent_date} concernant {product}."
    else:
        subject = f"{product} · échange avec {prospect}"
        introduction = f"Je suis Mamadou et je travaille sur {product}."

    if observation["source_slug"] == COMPANY_FILE_SOURCE:
        observed = single_line(observation["fact"])
    else:
        year = observation["publication_year"]
        lead = (f"Dans une publication de {year}, j’ai relevé le point suivant au sujet de votre organisation."
                if year else "La source ci-dessous mentionne le point suivant au sujet de votre organisation.")
        observed = f"{lead}\n{single_line(observation['fact'])}\nSource : {observation['url']}"
    paragraphs = ["Bonjour,", introduction, observed]
    if capacity:
        paragraphs.append("Une fonctionnalité que nous pourrions examiner ensemble : "
                          f"{single_line(capacity['claim']).rstrip('.')}.")
    paragraphs.extend([
        single_line(context["profile_question"]),
        "Seriez-vous disponible pour un échange de 15 minutes à ce sujet ?",
        "Si vous préférez ne pas recevoir d’autre message, vous pouvez me le signaler en réponse.",
        "Bien cordialement,\nMamadou",
    ])
    return subject[:160].rstrip(), "\n\n".join(paragraphs)


def normalize_email(value):
    email = value.strip()
    if len(email) > 254 or not email.isascii() or email.count("@") != 1:
        return None
    local, domain = email.rsplit("@", 1)
    if not re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_{}|~-]{1,64}", local):
        return None
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    if not re.fullmatch(r"(?:(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)\.)+[a-zA-Z]{2,63}", domain):
        return None
    return email.lower()
