def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json == {"ok": True, "last_email_poll": None, "commit": None}
