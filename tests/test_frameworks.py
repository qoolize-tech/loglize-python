"""Real frameworks through their own test clients. Each test needs its library; missing ones are skipped."""

from __future__ import annotations

import pytest

import loglize
from conftest import flushed


def test_flask(sdk, ingest) -> None:
    flask = pytest.importorskip("flask")
    from loglize.integrations.flask import FlaskIntegration

    sdk(integrations=[FlaskIntegration()], traces_sample_rate=1.0)
    app = flask.Flask("shop")

    @app.route("/orders/<int:oid>")
    def order(oid):
        if oid == 0:
            raise RuntimeError("order zero")
        return {"id": oid}

    client = app.test_client()
    for path, code in (("/orders/5", 200), ("/orders/0", 500)):
        r = client.get(path)
        assert r.status_code == code
        r.close()  # what a WSGI server does after sending the body
    txs = flushed(ingest, "transaction")
    assert [t["transaction"] for t in txs] == ["GET /orders/<int:oid>"] * 2
    assert sorted(t["contexts"]["trace"]["status"] for t in txs) == ["internal_error", "ok"]
    assert txs[0]["contexts"]["trace"]["data"]["http.route"] == "/orders/<int:oid>"
    ev = ingest.items("event")[0]
    assert ev["exception"]["values"][-1]["value"] == "order zero"
    assert ev["exception"]["values"][-1]["mechanism"]["type"] == "flask"
    assert ev["transaction"] == "GET /orders/<int:oid>"


def test_fastapi(sdk, ingest) -> None:
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from loglize.integrations.starlette import StarletteIntegration

    sdk(integrations=[StarletteIntegration()], traces_sample_rate=1.0)
    app = fastapi.FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: int):
        if item_id == 0:
            raise ValueError("no item zero")
        return {"id": item_id}

    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/items/3").status_code == 200
    assert client.get("/items/0").status_code == 500
    txs = [t["transaction"] for t in flushed(ingest, "transaction")]
    assert txs.count("GET /items/{item_id}") == 2
    ev = ingest.items("event")[0]
    assert ev["exception"]["values"][-1]["value"] == "no item zero" and ev["transaction"] == "GET /items/{item_id}"


def test_django(sdk, ingest) -> None:
    django = pytest.importorskip("django")
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEBUG=False, SECRET_KEY="t", ROOT_URLCONF=__name__, ALLOWED_HOSTS=["*"],
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
            INSTALLED_APPS=[], MIDDLEWARE=[],
        )
        django.setup()
    from loglize.integrations.django import DjangoIntegration

    sdk(integrations=[DjangoIntegration()], traces_sample_rate=1.0)
    from django.core.wsgi import get_wsgi_application

    app = get_wsgi_application()  # the real WSGI handler, as gunicorn or uwsgi would call it
    for path, code in (("/users/7/", "200"), ("/fail/", "500")):
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "SERVER_NAME": "t", "SERVER_PORT": "80",
               "wsgi.url_scheme": "http", "wsgi.input": __import__("io").BytesIO(), "wsgi.errors": __import__("sys").stderr}
        status = {}
        body = app(env, lambda s, h, *a: status.setdefault("s", s))
        b"".join(body)
        body.close()
        assert status["s"].startswith(code)
    txs = {t["transaction"]: t for t in flushed(ingest, "transaction")}
    assert "GET /users/<int:uid>/" in txs
    sql = [s for s in txs["GET /users/<int:uid>/"]["spans"] if s["op"] == "db.sql.query"]
    assert sql and "SELECT" in sql[0]["description"]
    ev = ingest.items("event")[0]
    assert ev["exception"]["values"][-1]["value"] == "django view failed"
    assert ev["exception"]["values"][-1]["mechanism"]["type"] == "django"


def test_httpx(sdk, ingest) -> None:
    httpx = pytest.importorskip("httpx")
    from loglize.integrations.httpx import HttpxIntegration

    seen = {}

    def handler(request):
        seen["traceparent"] = request.headers.get("traceparent")
        return httpx.Response(204)

    sdk(integrations=[HttpxIntegration()], traces_sample_rate=1.0)
    with loglize.start_span("job"):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            client.get("https://api.example/v1/stock")
    tx = flushed(ingest, "transaction")[0]
    span = [s for s in tx["spans"] if s["op"] == "http.client"][0]
    assert span["description"] == "GET https://api.example/v1/stock"
    assert seen["traceparent"] == "00-%s-%s-01" % (span["trace_id"], span["span_id"])


# Django URLconf for test_django
def _views():
    try:
        from django.db import connection
        from django.http import JsonResponse
        from django.urls import path
    except ImportError:
        return []

    def user(request, uid):
        with connection.cursor() as cur:
            cur.execute("SELECT %s", [uid])
        return JsonResponse({"id": uid})

    def fail(request):
        raise RuntimeError("django view failed")

    return [path("users/<int:uid>/", user), path("fail/", fail)]


urlpatterns = _views()


def test_celery(sdk, ingest) -> None:
    celery = pytest.importorskip("celery")
    from loglize.integrations.celery import CeleryIntegration

    sdk(integrations=[CeleryIntegration()], traces_sample_rate=1.0)
    app = celery.Celery("jobs", broker="memory://", backend="cache+memory://")
    app.conf.task_always_eager = True

    @app.task(name="billing.charge")
    def charge(x):
        if x == 0:
            raise ValueError("cannot charge zero")
        return x

    assert charge.apply(args=(5,)).get() == 5
    charge.apply(args=(0,))
    txs = flushed(ingest, "transaction")
    assert [t["transaction"] for t in txs] == ["billing.charge", "billing.charge"]
    assert sorted(t["contexts"]["trace"]["status"] for t in txs) == ["internal_error", "ok"]
    assert txs[0]["contexts"]["trace"]["op"] == "queue.task.celery"
    ev = ingest.items("event")[0]
    assert ev["exception"]["values"][-1]["mechanism"]["type"] == "celery"
