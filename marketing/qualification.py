"""Barème de qualification par opportunité. Chaque facteur garde sa preuve."""

from datetime import date

from .source_catalogue import SIGNALS


FIT = {"unknown": "À vérifier", "partial": "Correspondance partielle", "confirmed": "Correspondance confirmée"}
FIT_POINTS = {"unknown": 0, "partial": 20, "confirmed": 40}
SIGNAL_POINTS = {"attribution": 35, "soumission": 30, "organisation": 25, "inscription": 10}
CONFIDENCE_CAP = {"faible": 10, "moyenne": 25, "forte": 35}


def score_factors(record, today: date):
    fit = 0
    fit_rule = "L’adéquation peut être notée après sélection d’une preuve d’organisation et justification."
    if record["fit_id"] and record["fit_reason"]:
        fit = FIT_POINTS[record["fit_level"]]
        fit_rule = FIT[record["fit_level"]]

    signal = 0
    signal_rule = "Aucun signal retenu pour ce profil."
    if record["signal_id"] and record["signal_reason"]:
        kind = record["signal_kind"]
        base = SIGNAL_POINTS[kind]
        confidence = record["signal_confidence"]
        maximum = CONFIDENCE_CAP[confidence]
        signal_rule = f"{SIGNALS[kind]} · barème {base} · confiance {confidence}, plafond {maximum}."
        age_cap = 35
        if kind in {"attribution", "soumission"}:
            year = record["signal_year"]
            if not year:
                age_cap = 15
                signal_rule += " Année de la publication inconnue, plafond 15."
            elif today.year - int(year) >= 3:
                age_cap = 10
                signal_rule += f" Publication de {year}, plafond 10 pour les signaux de trois années civiles ou plus."
        elif (today - date.fromisoformat(record["signal_seen"])).days > 365:
            age_cap = 10
            signal_rule += " Dernière observation depuis plus d’un an, plafond 10."
        signal = min(base, maximum, age_cap)

    capability = 0
    capability_rule = "Sélectionnez une capacité approuvée pour ce produit et expliquez son lien avec le besoin."
    if record["capability_id"]:
        if record["capability_active"] and record["capability_reason"]:
            capability = 25
            capability_rule = "Capacité approuvée dans l’analyse active du produit."
        else:
            capability_rule = "La capacité a changé ou sa preuve a été archivée. Sélectionnez de nouveau une capacité approuvée."

    return {
        "total": fit + signal + capability,
        "fit": {"points": fit, "max": 40, "rule": fit_rule},
        "signal": {"points": signal, "max": 35, "rule": signal_rule},
        "capability": {"points": capability, "max": 25, "rule": capability_rule},
    }
