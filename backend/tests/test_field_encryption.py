"""Field-level encryption (app/field_crypto.py). Skipped without the oe_crypto package."""
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

pytest.importorskip("oe_crypto")

from oe_crypto import LocalKMS  # noqa: E402

from app import models  # noqa: E402
from app.field_crypto import HR_COMP, enc, lookup_key  # noqa: E402


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'enc.db'}")
    models.Base.metadata.create_all(engine)
    monkeypatch.setenv("FIELD_ENCRYPTION_MODE", "encrypted")
    enc.init(engine, models.crypto_keys, kms=LocalKMS(os.urandom(32)), extra_domains=(HR_COMP,))
    yield engine, sessionmaker(bind=engine)
    monkeypatch.setenv("FIELD_ENCRYPTION_MODE", "off")


def test_candidate_identity_offer_and_fraud_values_are_ciphertext(db):
    engine, Session = db
    with Session() as s:
        s.add(models.Candidate(id="c1", name="Asha", phone="+91 98765 43210", resume_text="10 years at Acme, PAN ABCDE1234F",
                               phone_key=lookup_key("phone", "9876543210")))
        s.add(models.Offer(id="o1", application_id="a1", candidate_id="c1", job_id="j1", salary=2400000.0))
        s.add(models.FraudScan(id="f1", result={"aadhaar": "234567890123", "verdict": "clean"}))
        s.commit()
    with engine.connect() as c:
        cand = c.execute(text("SELECT phone, resume_text, phone_key, phone_enc, resume_text_enc FROM candidates")).one()
        offer = c.execute(text("SELECT salary, salary_enc FROM offers")).one()
        scan = c.execute(text("SELECT result, result_enc FROM fraud_scans")).one()
    assert cand.phone is None and cand.resume_text is None
    assert b"98765" not in bytes(cand.phone_enc) and b"ABCDE1234F" not in bytes(cand.resume_text_enc)
    assert "9876543210" not in cand.phone_key and len(cand.phone_key) == 32  # blind index, not the digits
    assert offer.salary is None and enc.field_crypto.key_version_of(bytes(offer.salary_enc))[0] == "fin-ai.hr-comp"
    assert scan.result in (None, "{}") and b"234567890123" not in bytes(scan.result_enc)  # {} is the column default
    with Session() as s:
        assert s.get(models.Candidate, "c1").resume_text.endswith("ABCDE1234F")
        assert s.get(models.Offer, "o1").salary == 2400000.0
        assert s.get(models.FraudScan, "f1").result["verdict"] == "clean"
        # Exact phone matching still works through the blind index.
        hit = s.query(models.Candidate).filter(models.Candidate.phone_key == lookup_key("phone", "9876543210")).one()
        assert hit.id == "c1"


def test_lookup_key_is_plain_digits_when_off(monkeypatch):
    monkeypatch.setenv("FIELD_ENCRYPTION_MODE", "off")
    assert lookup_key("phone", "9876543210") == "9876543210"
    assert lookup_key("phone", None) is None
