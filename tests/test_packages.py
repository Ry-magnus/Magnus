import pytest

from sample_tracker import create_app, tracking
from sample_tracker.db import get_db


class FakeProvider:
    name = "fake"
    live = True

    def __init__(self):
        self.result = tracking.TrackResult(status="pending")
        self.calls = 0
        self.error = None

    def track(self, pkg):
        self.calls += 1
        if self.error:
            raise tracking.TrackingError(self.error)
        return self.result


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def app(tmp_path, provider):
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "test.db"), "SECRET_KEY": "test",
                       "TRACKING_PROVIDER_OBJ": provider})


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/operator", data={"name": "Tester"})
    return c


def one(app, sql, *params):
    with app.app_context():
        return get_db().execute(sql, params).fetchone()


def add_package(client, **overrides):
    data = {"direction": "inbound", "tracking_number": "1Z 999 AA1 01 2345 6784", "carrier": "auto",
            "counterparty": "Acme", "contents": "3x fabric swatches", **overrides}
    return client.post("/packages/new", data=data, follow_redirects=True)


IN_TRANSIT = tracking.TrackResult(
    status="in_transit",
    carrier="ups",
    eta="2026-12-05 00:00",
    events=[
        {"occurred_at": "2026-12-02 08:00", "status": "in_transit", "description": "Departed facility",
         "location": "Louisville, US"},
        {"occurred_at": "2026-12-01 17:00", "status": "info_received", "description": "Label created",
         "location": None},
    ],
)


@pytest.mark.parametrize("tn,carrier", [
    ("1Z999AA10123456784", "ups"),
    ("9400 1000 0000 0000 0000 00", "usps"),
    ("EC123456789US", "usps"),
    ("123456789012", "fedex"),
    ("1234567890", "dhl"),
    ("TBA123456789012", "amazon"),
    ("RR123456789CN", "postal"),
    ("ABC", None),
])
def test_detect_carrier(tn, carrier):
    assert tracking.detect_carrier(tn) == carrier


def test_add_package_tracks_immediately(client, app, provider):
    provider.result = IN_TRANSIT
    resp = add_package(client)
    assert b"Package added" in resp.data and b"Departed facility" in resp.data
    pkg = one(app, "SELECT * FROM packages")
    assert pkg["tracking_number"] == "1Z999AA10123456784" and pkg["carrier"] == "ups"
    assert pkg["status"] == "in_transit" and pkg["last_location"] == "Louisville, US"
    assert pkg["contents"] == "3x fabric swatches" and pkg["counterparty"] == "Acme"
    assert one(app, "SELECT COUNT(*) AS n FROM package_events")["n"] == 2
    assert one(app, "SELECT COUNT(*) AS n FROM audit_log WHERE entity = 'package'")["n"] == 1


def test_contents_and_origin_required(client, app):
    resp = add_package(client, contents="")
    assert b"Describe what is in the package" in resp.data
    resp = add_package(client, counterparty="")
    assert b"coming from" in resp.data
    resp = add_package(client, direction="outbound", counterparty="")
    assert b"going to" in resp.data
    assert one(app, "SELECT COUNT(*) AS n FROM packages")["n"] == 0


def test_duplicate_active_tracking_number_rejected(client, app):
    add_package(client)
    resp = add_package(client, tracking_number="1z999aa10123456784")
    assert b"already being tracked" in resp.data
    # Same number in the other direction is fine (e.g. a return label).
    add_package(client, direction="outbound", counterparty="Globex")
    assert one(app, "SELECT COUNT(*) AS n FROM packages")["n"] == 2


def test_counterparty_links_to_known_party(client, app):
    client.post("/parties/new", data={"name": "Acme Textiles", "party_type": "vendor"})
    add_package(client, counterparty="acme textiles")
    pkg = one(app, "SELECT * FROM packages")
    assert pkg["party_id"] == 1 and pkg["counterparty"] == "Acme Textiles"


def test_refresh_updates_status_and_dedupes_events(client, app, provider):
    add_package(client)
    version_before = client.get("/packages/status.json").json["version"]
    provider.result = IN_TRANSIT
    client.post("/packages/1/refresh")
    assert one(app, "SELECT status FROM packages")["status"] == "in_transit"
    assert client.get("/packages/status.json").json["version"] != version_before

    provider.result = tracking.TrackResult(
        status="delivered", delivered_at="2026-12-03 10:15",
        events=[{"occurred_at": "2026-12-03 10:15", "status": "delivered", "description": "Delivered",
                 "location": "Front desk"}] + IN_TRANSIT.events,
    )
    resp = client.post("/packages/1/refresh", follow_redirects=True)
    assert b"Tracking updated" in resp.data
    pkg = one(app, "SELECT * FROM packages")
    assert pkg["status"] == "delivered" and pkg["delivered_at"] == "2026-12-03 10:15" and pkg["eta"] is None
    assert one(app, "SELECT COUNT(*) AS n FROM package_events")["n"] == 3

    resp = client.post("/packages/1/refresh", follow_redirects=True)
    assert b"No new tracking updates" in resp.data


def test_tracking_error_is_shown_and_cleared(client, app, provider):
    provider.error = "Tracking service rate limit reached; will retry later."
    resp = add_package(client)
    assert b"rate limit" in resp.data  # package still saved
    assert one(app, "SELECT tracking_error FROM packages")["tracking_error"]
    provider.error = None
    provider.result = IN_TRANSIT
    client.post("/packages/1/refresh")
    assert one(app, "SELECT tracking_error FROM packages")["tracking_error"] is None


def test_refresh_due_skips_recent_delivered_and_archived(client, app, provider):
    add_package(client, tracking_number="1Z999AA10000000001")
    add_package(client, tracking_number="1Z999AA10000000002")
    add_package(client, tracking_number="1Z999AA10000000003")
    client.post("/packages/3/archive")
    with app.app_context():
        db = get_db()
        db.execute("UPDATE packages SET status = 'delivered' WHERE id = 2")
        db.commit()
        calls = provider.calls
        assert tracking.refresh_due(interval_minutes=30) == 0  # all were just checked on creation
        db.execute("UPDATE packages SET last_checked_at = '2000-01-01 00:00:00'")
        db.commit()
        assert tracking.refresh_due(interval_minutes=30) == 1
        assert provider.calls == calls + 1


def test_edit_new_tracking_number_resets_history(client, app, provider):
    provider.result = IN_TRANSIT
    add_package(client)
    provider.result = tracking.TrackResult(status="pending")
    client.post("/packages/1/edit", data={"direction": "inbound", "tracking_number": "123456789012",
                                          "carrier": "auto", "counterparty": "Acme", "contents": "swatches"})
    pkg = one(app, "SELECT * FROM packages")
    assert pkg["tracking_number"] == "123456789012" and pkg["carrier"] == "fedex" and pkg["status"] == "pending"
    assert one(app, "SELECT COUNT(*) AS n FROM package_events")["n"] == 0


def test_log_delivered_package_as_receipt(client, app):
    add_package(client)
    detail = client.get("/packages/1").data
    assert b"Log contents as received samples" in detail
    client.post("/parties/new", data={"name": "Acme", "party_type": "vendor"})
    resp = client.get("/receive?package_id=1&tracking_number=1Z999AA10123456784&party_id=1")
    assert b'name="package_id" value="1"' in resp.data and b'value="1Z999AA10123456784"' in resp.data
    client.post("/receive", data={"sample_id": "new", "new_name": "Swatch", "quantity": 3, "party_id": 1,
                                  "movement_date": "2026-12-02", "package_id": 1})
    assert one(app, "SELECT movement_id FROM packages")["movement_id"] == 1
    assert b"Logged as a receipt" in client.get("/packages/1").data


def test_package_pages_render(client):
    add_package(client)
    add_package(client, direction="outbound", tracking_number="1234567890", counterparty="Globex")
    for url in ["/packages/", "/packages/?direction=inbound", "/packages/?view=all", "/packages/?view=problems",
                "/packages/?view=delivered", "/packages/?view=archived&q=acme", "/packages/new",
                "/packages/new?direction=outbound", "/packages/1", "/packages/2", "/packages/1/edit", "/"]:
        assert client.get(url).status_code == 200, url


def test_ship24_parse():
    payload = {"data": {"trackings": [{
        "tracker": {"trackerId": "abc", "trackingNumber": "1Z999AA10123456784", "courierCode": ["us-ups"]},
        "shipment": {"statusMilestone": "out_for_delivery",
                     "delivery": {"estimatedDeliveryDate": "2026-12-03T00:00:00.000Z"}},
        "events": [
            {"occurrenceDatetime": "2026-12-01T10:00:00", "status": "Picked up", "location": "Shenzhen",
             "statusMilestone": "in_transit", "courierCode": "us-ups"},
            {"occurrenceDatetime": "2026-12-03T07:30:00", "status": "Out for delivery", "location": "Chicago",
             "statusMilestone": "out_for_delivery", "courierCode": "us-ups"},
        ],
        "statistics": {"timestamps": {"deliveredDatetime": None}},
    }]}}
    r = tracking.Ship24Provider.parse(payload)
    assert r.status == "out_for_delivery" and r.carrier == "ups" and r.eta == "2026-12-03 00:00"
    assert r.events[0]["description"] == "Out for delivery" and r.events[0]["occurred_at"] == "2026-12-03 07:30"
    assert tracking.Ship24Provider.parse({"data": {"trackings": []}}).status == "pending"


def test_demo_provider_progresses():
    p = tracking.DemoProvider(step_minutes=1)
    r = p.track({"tracking_number": "1Z999AA10123456784", "carrier": "ups", "created_at": "2000-01-01 00:00:00"})
    assert r.status == "delivered" and len(r.events) == 6
    r = p.track({"tracking_number": "EXC1234567", "carrier": None, "created_at": "2000-01-01 00:00:00"})
    assert r.status == "exception"
