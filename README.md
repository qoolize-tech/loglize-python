# Loglize SDK for Python

Errors, tracing, structured logs, metrics and cron monitors for Python apps, sent to
[Loglize](https://loglize.qonnecthub.com).

```bash
pip install loglize
```

```python
import loglize

loglize.init(
    dsn="https://<key>@<ingest-host>/<project-id>",  # or the LOGLIZE_DSN environment variable
    release="shop-api@1.4.2",                        # or LOGLIZE_RELEASE
    environment="production",                        # or LOGLIZE_ENVIRONMENT
    traces_sample_rate=0.2,                          # 20% of requests traced; omit to turn tracing off
    enable_logs=True,                                # send logging records to Loglize Logs
)
```

Python 3.10 or newer. No dependencies.

## Errors

Unhandled exceptions (main thread and other threads) are reported automatically. Report handled ones yourself:

```python
try:
    charge(order)
except PaymentError as e:
    loglize.capture_exception(e)

loglize.capture_message("Stock sync skipped", level="warning")
```

Add context that travels with every event:

```python
loglize.set_user({"id": user.id})
loglize.set_tag("tenant", "acme")
loglize.add_breadcrumb(category="cart", message="Coupon applied")

with loglize.new_scope() as scope:   # only for this block
    scope.set_tag("job", "import")
    loglize.capture_message("Import finished")
```

`logging.error(...)` and `logging.exception(...)` become events; `INFO` and above become breadcrumbs.

## Frameworks

Django, Flask, FastAPI / Starlette, Celery and httpx are picked up when installed; nothing to add.
Each request becomes a transaction named by its route, unhandled view errors are reported, and the trace continues
across services through the W3C `traceparent` header. Other WSGI / ASGI apps:

```python
from loglize.integrations.wsgi import LoglizeWsgiMiddleware
from loglize.integrations.asgi import LoglizeAsgiMiddleware

app = LoglizeWsgiMiddleware(app)   # or LoglizeAsgiMiddleware(app)
```

## Tracing

```python
with loglize.start_span("import orders", op="task"):
    with loglize.start_span("SELECT orders", op="db.query"):
        ...

@loglize.trace(op="function")
def build_invoice(order): ...
```

Outgoing HTTP calls (urllib, requests, httpx) get a span and the `traceparent` header.

## Logs and metrics

```python
loglize.logger.info("Order %s paid", order.id, attributes={"plan": "team"})
loglize.metrics.count("checkout.completed")
loglize.metrics.distribution("checkout.duration", 182, unit="millisecond")
```

## Cron monitors

```python
@loglize.monitor("nightly-billing", schedule="0 3 * * *")
def bill(): ...
```

Loglize alerts when a run fails, runs too long, or does not start on time.

## Options

| Option | Default | |
|---|---|---|
| `sample_rate` | `1.0` | Share of errors sent |
| `traces_sample_rate` / `traces_sampler` | off | Share of traces sent, or a function deciding per trace |
| `before_send(event, hint)` | — | Change an event, or return `None` to drop it |
| `before_send_transaction`, `before_breadcrumb`, `before_send_log` | — | The same for traces, breadcrumbs and logs |
| `send_default_pii` | `False` | Send IP addresses, cookies and the logged-in user |
| `include_local_variables` | `True` | Local variables on stack frames |
| `ignore_errors` | `[]` | Exception classes or names never reported |
| `in_app_include` / `in_app_exclude` | — | Module prefixes that are (not) your code |
| `max_breadcrumbs` | `100` | |
| `debug` | `False` | The SDK's own log lines on stderr |

`loglize.flush(timeout)` waits for queued data; the SDK flushes on exit by itself.

## License

MIT
