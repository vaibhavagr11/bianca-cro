"""The brief's source footer names the inboxes n8n ingests (BRIEF_CONNECTED_MAILBOXES)."""

from app import brief_api
from app.config import Settings

BEFORE = ("Sources: pipeline Sheet, Ramiro's and Nico's Gmail and Calendar, meeting notes. Not connected: "
          "WhatsApp, so missing activity is not proof nothing happened.")
RAMIRO_ONLY = ("Sources: pipeline Sheet, Ramiro's Gmail and Calendar, meeting notes. Not connected: Nico's inbox "
               "and calendar, WhatsApp, so missing activity is not proof nothing happened.")


def test_default_footer_is_unchanged_from_the_two_fixed_inboxes():
    settings = Settings(database_url="postgresql://unused.invalid/db", ingest_token="t")
    assert settings.brief_connected_mailboxes == ["RG", "NC"]
    assert brief_api.source_coverage(settings.brief_connected_mailboxes) == (BEFORE, False)
    assert brief_api.source_coverage(["RG"]) == (RAMIRO_ONLY, True)


def test_a_third_inbox_is_named_in_section_order_whatever_the_setting_order_or_case():
    line, nico_gap = brief_api.source_coverage([" mg ", "NC", "RG"])
    assert line.startswith("Sources: pipeline Sheet, Ramiro's, Nico's and Matias's Gmail and Calendar, meeting notes.")
    assert "Not connected: WhatsApp," in line and nico_gap is False


def test_unknown_codes_and_an_empty_list_never_break_the_footer():
    assert brief_api.source_coverage([]) == (RAMIRO_ONLY, True)
    assert brief_api.source_coverage(["NDL", "GA", "ZZ", "NC"])[0].startswith("Sources: pipeline Sheet, Nico's Gmail")
