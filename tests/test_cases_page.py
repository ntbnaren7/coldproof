"""The "Real cases" page: sourced content only, visible to every role."""

from app.web import cases
from evidence_kit import as_user
from test_finalise import client, fake  # noqa: F401 (fixtures)


def test_every_case_is_sourced_and_labelled():
    assert len(cases.CASES) >= 5
    for c in cases.CASES:
        assert c["sources"] and all(u.startswith("https://") for _, u in c["sources"]), c["id"]
        assert c["source_kind"] in ("judgment", "law firm", "trade press"), c["id"]
        assert c["outcome_kind"] in ("carrier liable", "capped", "split", "unresolved"), c["id"]
        assert c["what_happened"] and c["lesson"] and c["coldproof"], c["id"]
    assert [c["year"] for c in cases.CASES] == sorted((c["year"] for c in cases.CASES),
                                                      reverse=True)   # newest first


def test_page_renders_for_every_role(client, conn):
    for who in ("usr_exporter", "usr_importer", "usr_forwarder", "usr_admin"):
        as_user(client, who)
        r = client.get("/cases")
        assert r.status_code == 200, who
        assert "Real cases" in r.text and 'href="/cases"' in r.text
        for c in cases.CASES:
            assert f'id="{c["id"]}"' in r.text
            for _, url in c["sources"]:
                assert url.replace("&", "&amp;") in r.text or url in r.text
        assert 'rel="noopener noreferrer"' in r.text


def test_fraud_cases_and_tradelens_are_sourced_and_shown(client, conn):
    for f in cases.FRAUD:
        assert f["status"] in ("Convicted", "Charged, not proven"), f["id"]
        assert f["sources"] and all(u.startswith("https://") for _, u in f["sources"]), f["id"]
        assert f["source_kind"] in ("government", "news", "trade press"), f["id"]
    assert all(u.startswith("https://") for _, u in cases.TRADELENS["sources"])
    as_user(client, "usr_importer")
    html = client.get("/cases").text
    for f in cases.FRAUD:
        assert f'id="{f["id"]}"' in html and f["status"] in html
    assert 'id="tradelens"' in html and "full global industry collaboration" in html
    assert html.count("Charged, not proven") == sum(f["status"] != "Convicted" for f in cases.FRAUD)
