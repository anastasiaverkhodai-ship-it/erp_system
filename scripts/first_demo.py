"""Open only a preinstalled, isolated training cluster. Never create an office here."""
from scripts.first_db import LocalDB, _require


class DemoDB(LocalDB):
    database = "erp_training"

    def prepare(self):
        _require(self._load() == "ready")
        super().prepare()

    def _install(self):
        raise RuntimeError("Training data must be installed separately")

    def url(self, owner=False):
        _require(not owner)
        return super().url()

    def configured(self):
        _require(super().configured())
        _require(self._sql("""
            SELECT count(*) = 1 AND bool_and(email = 'demo@example.com') FROM public.users
        """, self.database) == "t")
        return True
