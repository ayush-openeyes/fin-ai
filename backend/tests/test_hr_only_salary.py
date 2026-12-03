"""HR-only offer salaries (FIELD_OWNER_KEYS): only people whose Keycloak token carries the
EXISTING realm role hr or superadmin can read them. Not the app, not its workers, not
anyone holding its OpenBao credentials. Nobody is assigned a role by hand.

PolicyKMS stands in for OpenBao: the app may wrap with the reader key but never unwrap
it; the HR token (what jwt role finai-hr issues) unwraps it.
"""
import fnmatch
import json
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

pytest.importorskip("oe_crypto")

from oe_crypto import AccessDeniedError, LocalKMS, access  # noqa: E402

from app import field_crypto, models  # noqa: E402
from app.field_crypto import HR_COMP, enc  # noqa: E402

READER_KEK = "finai-hrcomp-r-readers"


class PolicyKMS:
    def __init__(self):
        self.inner = LocalKMS(os.urandom(32))
        self.policies = {"tok-hr": ["finai-hrcomp-r-*"]}

    def generate_data_key(self, kek):
        return self.inner.generate_data_key(kek)

    def decrypt_data_key(self, kek, wrapped):
        if kek.startswith("finai-hrcomp-r-"):
            raise AssertionError("the app's own credentials must never unwrap the HR-only key")
        return self.inner.decrypt_data_key(kek, wrapped)

    def rewrap(self, kek, wrapped):
        return self.inner.rewrap(kek, wrapped)

    def wrap_data_key(self, kek, dek):
        return self.inner.wrap_data_key(kek, dek)

    def decrypt_data_key_as(self, token, kek, wrapped):
        if not any(fnmatch.fnmatchcase(kek, p) for p in self.policies.get(token, [])):
            raise AccessDeniedError("denied")
        return self.inner.decrypt_data_key(kek, wrapped)

    # The "jwt" is a stand-in name: kc-hr carries hr/superadmin, anything else does not.
    def login_jwt(self, role, jwt, mount="jwt"):
        if role != "finai-hr" or jwt != "kc-hr":
            raise AccessDeniedError("not hr")
        return {"token": "tok-hr", "ttl": 3600, "policies": [role]}

    def revoke_token(self, token):
        pass


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FIELD_ENCRYPTION_MODE", "encrypted")
    monkeypatch.setenv("FIELD_OWNER_KEYS", "true")
    monkeypatch.setenv("OE_KMS_JWT_ROLE_HR", "finai-hr")
    engine = create_engine(f"sqlite:///{tmp_path / 'data.db'}")
    models.Base.metadata.create_all(engine)
    key_engine = create_engine(f"sqlite:///{tmp_path / 'keys.db'}")
    models.crypto_keys.metadata.create_all(key_engine, tables=[models.crypto_keys])
    kms = PolicyKMS()
    enc.init(key_engine, models.crypto_keys, kms=kms, extra_domains=(HR_COMP,))
    yield engine, sessionmaker(bind=engine), kms
    monkeypatch.setenv("FIELD_OWNER_KEYS", "false")
    monkeypatch.setenv("FIELD_ENCRYPTION_MODE", "off")


def _offer(Session, salary=2400000.0):
    with Session() as s, access.as_system():
        s.add(models.Offer(id="o1", application_id="a1", candidate_id="c1", job_id="j1", salary=salary, currency="INR"))
        s.commit()


def test_salary_lands_on_the_hr_only_key_and_the_app_cannot_read_it(db):
    engine, Session, _ = db
    _offer(Session)
    with engine.connect() as c:
        plain, blob = c.execute(text("SELECT salary, salary_enc FROM offers")).one()
    assert plain is None and b"2400000" not in bytes(blob)
    assert enc.field_crypto.key_version_of(bytes(blob))[0] == "finai.hrcomp.r.readers"
    with Session() as s, access.as_system():
        o = s.get(models.Offer, "o1")
        assert o.salary is None and field_crypto.is_locked(o, "salary_secure")


def test_hr_reads_it_and_a_non_hr_person_does_not(db):
    _, Session, kms = db
    _offer(Session)
    hr = field_crypto.kms_sign_in("kc-hr", None)
    assert hr and hr["token"] == "tok-hr"
    assert field_crypto.kms_sign_in("kc-manager", None) is None  # no hr/superadmin: no token at all
    with Session() as s, access.acting_as(hr["token"], subject="u-hr"):
        o = s.get(models.Offer, "o1")
        assert o.salary == 2400000.0 and not field_crypto.is_locked(o, "salary_secure")


def test_a_locked_none_written_back_does_not_erase_the_salary(db):
    _, Session, _ = db
    _offer(Session)
    with Session() as s, access.as_system():
        o = s.get(models.Offer, "o1")
        o.salary = o.salary  # None: the caller could not read it
        o.status = "sent"
        s.commit()
    with Session() as s, access.acting_as("tok-hr", subject="u-hr"):
        assert s.get(models.Offer, "o1").salary == 2400000.0


def test_move_seals_salaries_written_before_the_switch(db, monkeypatch):
    engine, Session, _ = db
    monkeypatch.setenv("FIELD_OWNER_KEYS", "false")
    _offer(Session)  # on the app's hr-comp key, as every salary was before
    with engine.connect() as c:
        assert enc.field_crypto.key_version_of(bytes(c.execute(text("SELECT salary_enc FROM offers")).scalar()))[0] == "fin-ai.hr-comp"
    monkeypatch.setenv("FIELD_OWNER_KEYS", "true")
    from oe_crypto.sqlalchemy_ext import reencrypt

    with access.as_system():
        stats = reencrypt(Session, models.Offer, ["salary"], log=lambda m: None)
    assert stats["reencrypted"] == 1
    with engine.connect() as c:
        assert enc.field_crypto.key_version_of(bytes(c.execute(text("SELECT salary_enc FROM offers")).scalar()))[0] == "finai.hrcomp.r.readers"
    with Session() as s, access.acting_as("tok-hr", subject="u-hr"):
        assert s.get(models.Offer, "o1").salary == 2400000.0


def test_kms_cookie_round_trip_and_tamper(db):
    sealed = field_crypto.seal_kms_cookie("tok-hr", "u-hr", 60)
    assert field_crypto.open_kms_cookie(sealed) == ("tok-hr", "u-hr")
    assert "tok-hr" not in sealed
    assert field_crypto.open_kms_cookie(sealed[:-4] + "AAAA") is None
    assert field_crypto.open_kms_cookie(field_crypto.seal_kms_cookie("tok-hr", "u-hr", -1)) is None


def test_create_offer_keeps_the_amount_out_of_the_feed_and_flags_it_locked(db, monkeypatch):
    """create_offer through the real handler: the activity row has no amount, the creator
    sees what they typed, and a later list by someone who is not HR shows it as locked."""
    from app.api import hiring_ownership, recruitment
    from tests.test_recruitment import make_app, make_user

    monkeypatch.setattr(hiring_ownership, "HIRING_EDITS_IN_FINAI", True)
    _, Session, _ = db
    with Session() as s, access.as_system():
        hr = make_user(s, models.HR_ADMIN)
        application = make_app(s, stage="SELECTED")
        made = recruitment.create_offer(application.id, recruitment.OfferIn(salary=1800000.0, currency="INR"), db=s, user=hr)
        assert made["salary"] == 1800000.0 and made["salary_locked"] is False
        acts = s.query(models.CandidateActivity).filter_by(event_type="candidate.offer_created").all()
        assert acts and all("1800000" not in (a.summary or "") and "1,800,000" not in (a.summary or "") for a in acts)
        assert all("salary" not in json.dumps(a.payload or {}) for a in acts)
        listed = recruitment.list_offers(application.id, db=s, user=hr)["items"][0]
        assert listed["salary"] is None and listed["salary_locked"] is True  # no HR token bound
    with Session() as s, access.acting_as("tok-hr", subject="u-hr"):
        hr_again = s.query(models.User).filter_by(role=models.HR_ADMIN).first()
        listed = recruitment.list_offers(application.id, db=s, user=hr_again)["items"][0]
        assert listed["salary"] == 1800000.0 and listed["salary_locked"] is False
