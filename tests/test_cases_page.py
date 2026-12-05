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
