"""Private Vercel jobs for Torodo."""

import os

from vercel.schedules import schedule

from marketing.agents import run_next
from marketing.turso_storage import TursoStorage
from marketing.worker import tick


@schedule(name="preparer-relances", cron="*/15 * * * *", regions=["dub1"])
def prepare_followups():
    store = TursoStorage(os.environ["TURSO_DATABASE_URL"], os.environ["TURSO_AUTH_TOKEN"])
    tick(store)
    print("Torodo : préparation des relances terminée.")
    run_next(store)
