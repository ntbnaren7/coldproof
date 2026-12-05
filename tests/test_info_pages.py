"""Why a logger, Loggers in the cases, and Discount rules pages (after step 13)."""

import re

from app.rules import terms as T
from app.web import cases, compliance
from evidence_kit import as_user
from test_finalise import client, fake  # noqa: F401 (fixtures)


def test_every_rule_is_sourced_and_every_case_has_a_logger_entry():
    for r in compliance.RULES:
        assert r["says"] and r["logger"], r["id"]
        assert r["sources"] and all(u.startswith("https://") for _, u in r["sources"]), r["id"]
    assert set(compliance.LOGGER_IN_CASES) == {c["id"] for c in cases.CASES}
    assert all(v[0] in ("yes", "not stated") for v in compliance.LOGGER_IN_CASES.values())


def test_pages_render_for_every_role_with_sidebar_links(client, conn):
    for who in ("usr_exporter", "usr_importer", "usr_forwarder", "usr_admin"):
        as_user(client, who)
        for path in ("/loggers", "/loggers/cases", "/discount"):
            r = client.get(path)
            assert r.status_code == 200, (who, path)
            for link in ('href="/loggers"', 'href="/loggers/cases"', 'href="/discount"'):
                assert link in r.text, (who, path, link)


def test_logger_pages_show_the_sources_and_the_honest_counts(client, conn):
    as_user(client, "usr_importer")
    page = client.get("/loggers").text
    for r in compliance.RULES:
        assert f'id="{r["id"]}"' in page
        for _, url in r["sources"]:
            assert url in page
    assert "did not find a rule" in page
    present = sum(v[0] == "yes" for v in compliance.LOGGER_IN_CASES.values())
    page = client.get("/loggers/cases").text
    assert f"In {present} of the {len(cases.CASES)} court cases" in page
    assert page.count('class="chip">Not stated in source') == len(cases.CASES) - present


def test_discount_minutes_follow_the_engine_tiers(client, conn):
    body = T.worked_example()
    as_user(client, "usr_exporter")
    page = client.get("/discount").text
    tol = body["tolerance_s"] // 60
    for t in body["tiers"][1:]:
        dm = t["from_mdm"] // 1000
        for over in (1, 2, 3, 4):
            minutes = max(tol, -(-dm // over))
            assert f"{minutes} min" in page, (dm, over)
    assert re.search(r"discount\.js\?v=\d+", page) and 'id="calc"' in page
    assert "199.5 degree-minutes" in page and "USD 640" in page
