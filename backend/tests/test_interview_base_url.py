"""Candidate interview links can live on an HTTPS host (camera, microphone and
screen sharing need it) while HR keeps FRONTEND_BASE_URL."""
from app.config import settings
from app.services.interview_scheduling import interview_link


def test_candidate_links_fall_back_to_the_frontend_url(monkeypatch):
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://200.141.8.130/finai/")
    monkeypatch.setattr(settings, "INTERVIEW_BASE_URL", "")
    assert settings.candidate_base_url == "http://200.141.8.130/finai"
    assert interview_link(settings.candidate_base_url, "abc") == "http://200.141.8.130/finai/screening-agent/session/abc"


def test_candidate_links_use_the_https_host_when_set(monkeypatch):
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://200.141.8.130/finai")
    monkeypatch.setattr(settings, "INTERVIEW_BASE_URL", "https://secure.example/finai/")
    assert interview_link(settings.candidate_base_url, "abc") == "https://secure.example/finai/screening-agent/session/abc"
    # HR links (e.g. "Open in Fin AI" sent to Ingenium) stay on FRONTEND_BASE_URL.
    assert settings.FRONTEND_BASE_URL == "http://200.141.8.130/finai"
