"""Live package tracking: carrier detection, tracking providers and the background refresher.

A *provider* turns a tracking number into a status and a list of carrier events.
Which provider is used is set by the TRACKING_PROVIDER setting:

- ``ship24``: real tracking through the Ship24 API (works for UPS, FedEx, USPS, DHL and
  about 1,500 other carriers; the carrier is detected automatically). Needs SHIP24_API_KEY.
- ``demo``:   made-up but realistic progress, so you can try the app without an API key.
- ``none``:   no live tracking; packages can still be logged and opened on the carrier's site.

If TRACKING_PROVIDER is not set, ``ship24`` is used when SHIP24_API_KEY is set, otherwise ``none``.
"""
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from flask import current_app

from .db import get_db

log = logging.getLogger(__name__)

# status -> (label, css class). Order is the normal life of a package.
STATUSES = {
    "pending": ("Awaiting carrier info", "st-pending"),
    "info_received": ("Label created", "st-pending"),
    "in_transit": ("In transit", "st-transit"),
    "out_for_delivery": ("Out for delivery", "st-ofd"),
    "available_for_pickup": ("Ready for pickup", "st-ofd"),
    "failed_attempt": ("Delivery attempted", "st-problem"),
    "exception": ("Problem / exception", "st-problem"),
    "delivered": ("Delivered", "st-delivered"),
}

CARRIERS = {
    "ups": ("UPS", "https://www.ups.com/track?tracknum={tn}"),
    "fedex": ("FedEx", "https://www.fedex.com/fedextrack/?trknbr={tn}"),
    "usps": ("USPS", "https://tools.usps.com/go/TrackConfirmAction?tLabels={tn}"),
    "dhl": ("DHL", "https://www.dhl.com/global-en/home/tracking.html?tracking-id={tn}&submit=1"),
    "amazon": ("Amazon", "https://track.amazon.com/tracking/{tn}"),
    "postal": ("Postal service", None),
    "other": ("Other", None),
}
UNIVERSAL_TRACK_URL = "https://www.ship24.com/tracking?p={tn}"

# Most specific patterns first.
_CARRIER_PATTERNS = [
    ("ups", r"1Z[0-9A-Z]{16}"),
    ("amazon", r"TBA\d{12}"),
    ("usps", r"9[1-5]\d{20}|[A-Z]{2}\d{9}US"),
    ("fedex", r"96\d{20}|\d{12}|\d{15}|\d{34}"),
    ("dhl", r"\d{10}|JD\d{18}|GM\d{16,18}|JJD\d{10,}"),
    ("postal", r"[A-Z]{2}\d{9}[A-Z]{2}"),
]


def normalize_tracking_number(value):
    return re.sub(r"[\s-]", "", value or "").upper()


def detect_carrier(tracking_number):
    tn = normalize_tracking_number(tracking_number)
    for code, pattern in _CARRIER_PATTERNS:
        if re.fullmatch(pattern, tn):
            return code
    return None


def carrier_label(code):
    return CARRIERS.get(code, (code or "Unknown", None))[0] if code else "Unknown"


def carrier_url(code, tracking_number):
    template = CARRIERS.get(code, (None, None))[1] or UNIVERSAL_TRACK_URL
    return template.format(tn=urllib.request.quote(tracking_number))


def _carrier_from_courier_code(courier_code):
    c = (courier_code or "").lower()
    for code in ("fedex", "usps", "ups", "dhl", "amazon"):
        if code in c:
            return code
    return c or None


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def change_stamp():
    """Timestamp for packages.updated_at; microseconds so that pages notice back-to-back changes."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def _short_dt(value):
    """'2026-07-03T10:22:00.000Z' -> '2026-07-03 10:22'."""
    if not value:
        return None
    return str(value).replace("T", " ")[:16]


# ---------------------------------------------------------------- providers

class TrackingError(Exception):
    pass


@dataclass
class TrackResult:
    status: str
    events: list = field(default_factory=list)  # dicts: occurred_at, status, description, location (newest first)
    carrier: str = None
    eta: str = None
    delivered_at: str = None


class NoProvider:
    name = "none"
    live = False

    def track(self, pkg):
        return None


class Ship24Provider:
    """https://docs.ship24.com — 'Create a tracker and get tracking results' endpoint."""

    name = "ship24"
    live = True
    URL = "https://api.ship24.com/public/v1/trackers/track"

    def __init__(self, api_key, timeout=20):
        self.api_key = api_key
        self.timeout = timeout

    def track(self, pkg):
        body = json.dumps({"trackingNumber": pkg["tracking_number"]}).encode()
        req = urllib.request.Request(
            self.URL,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                errors = json.load(exc).get("errors") or []
                detail = "; ".join(e.get("message", "") for e in errors if isinstance(e, dict))
            except Exception:  # noqa: BLE001 - body may not be JSON
                pass
            if exc.code == 429:
                raise TrackingError("Tracking service rate limit reached; will retry later.") from exc
            if exc.code in (401, 403):
                raise TrackingError("Tracking service rejected the API key (check SHIP24_API_KEY).") from exc
            raise TrackingError(f"Tracking service error {exc.code}{': ' + detail if detail else ''}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise TrackingError(f"Could not reach the tracking service: {exc}") from exc
        return self.parse(payload)

    @staticmethod
    def parse(payload):
        trackings = ((payload or {}).get("data") or {}).get("trackings") or []
        if not trackings:
            return TrackResult(status="pending")
        t = trackings[0]
        shipment = t.get("shipment") or {}
        tracker = t.get("tracker") or {}
        stamps = ((t.get("statistics") or {}).get("timestamps")) or {}
        events = []
        for e in t.get("events") or []:
            events.append({
                "occurred_at": _short_dt(e.get("occurrenceDatetime") or e.get("datetime")),
                "status": e.get("statusMilestone"),
                "description": e.get("status") or e.get("statusCode") or "",
                "location": e.get("location"),
            })
        events.sort(key=lambda e: e["occurred_at"] or "", reverse=True)
        status = shipment.get("statusMilestone") or (events[0]["status"] if events else None) or "pending"
        if status not in STATUSES:
            status = "in_transit" if events else "pending"
        courier = tracker.get("courierCode")
        if isinstance(courier, list):
            courier = courier[0] if courier else None
        if not courier and t.get("events"):
            courier = (t["events"][0] or {}).get("courierCode")
        return TrackResult(
            status=status,
            events=events,
            carrier=_carrier_from_courier_code(courier),
            eta=_short_dt(((shipment.get("delivery") or {}).get("estimatedDeliveryDate"))),
            delivered_at=_short_dt(stamps.get("deliveredDatetime"))
            or (events[0]["occurred_at"] if status == "delivered" and events else None),
        )


class DemoProvider:
    """Simulated tracking: each package moves one step forward every few minutes.

    Tracking numbers containing 'EXC' end in an exception instead of a delivery.
    """

    name = "demo"
    live = True
    STEPS = [
        ("info_received", "Shipment information received", "Shipper"),
        ("in_transit", "Picked up", "Origin facility"),
        ("in_transit", "Departed facility", "Regional hub"),
        ("in_transit", "Arrived at destination facility", "Local depot"),
        ("out_for_delivery", "Out for delivery", "Local depot"),
        ("delivered", "Delivered, left at reception", "Front desk"),
    ]
    CITIES = ["Shenzhen, CN", "Hong Kong, HK", "Leipzig, DE", "Memphis, US", "Louisville, US", "Chicago, US",
              "Toronto, CA", "Dallas, US", "Mumbai, IN", "Rotterdam, NL"]

    def __init__(self, step_minutes=None):
        self.step_minutes = step_minutes

    def track(self, pkg):
        h = int(hashlib.sha1(pkg["tracking_number"].encode()).hexdigest(), 16)
        step = self.step_minutes or 1 + h % 4
        start = datetime.strptime(pkg["created_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - start).total_seconds() / 60
        reached = min(len(self.STEPS), int(elapsed // step) + 1)
        steps = list(self.STEPS)
        if "EXC" in pkg["tracking_number"]:
            steps[4] = ("exception", "Delivery exception: address information needed", "Local depot")
            reached = min(reached, 5)
        events = []
        for i in range(reached):
            status, text, where = steps[i]
            city = self.CITIES[(h >> (i * 3)) % len(self.CITIES)] if i < 3 else self.CITIES[h % len(self.CITIES)]
            when = start + timedelta(minutes=i * step)
            events.append({"occurred_at": when.strftime("%Y-%m-%d %H:%M"), "status": status,
                           "description": text, "location": f"{where}, {city}"})
        events.reverse()
        status = events[0]["status"]
        eta = (start + timedelta(minutes=5 * step)).strftime("%Y-%m-%d %H:%M")
        return TrackResult(
            status=status,
            events=events,
            carrier=pkg.get("carrier") or detect_carrier(pkg["tracking_number"]) or "other",
            eta=None if status == "delivered" else eta,
            delivered_at=events[0]["occurred_at"] if status == "delivered" else None,
        )


def get_provider():
    app = current_app
    if "TRACKING_PROVIDER_OBJ" in app.config:  # injected (tests)
        return app.config["TRACKING_PROVIDER_OBJ"]
    name = (app.config.get("TRACKING_PROVIDER") or "").lower()
    key = app.config.get("SHIP24_API_KEY")
    if not name:
        name = "ship24" if key else "none"
    if name == "ship24":
        if not key:
            log.warning("TRACKING_PROVIDER=ship24 but SHIP24_API_KEY is not set; live tracking is off.")
            return NoProvider()
        return Ship24Provider(key)
    if name == "demo":
        return DemoProvider()
    return NoProvider()


# ---------------------------------------------------------------- refreshing

def refresh_package(package_id, provider=None):
    """Ask the provider for the latest status and store it. Returns True if anything changed.

    The caller commits.
    """
    db = get_db()
    provider = provider or get_provider()
    pkg = db.execute("SELECT * FROM packages WHERE id = ?", (package_id,)).fetchone()
    if pkg is None or not provider.live:
        return False
    now = utcnow()
    try:
        result = provider.track(dict(pkg))
    except TrackingError as exc:
        changed = pkg["tracking_error"] != str(exc)
        db.execute(
            "UPDATE packages SET tracking_error = ?, last_checked_at = ?"
            + (", updated_at = ?" if changed else "") + " WHERE id = ?",
            (str(exc), now, change_stamp(), package_id) if changed else (str(exc), now, package_id),
        )
        return changed
    if result is None:
        return False

    new_events = 0
    for e in result.events:
        cur = db.execute(
            "INSERT OR IGNORE INTO package_events (package_id, occurred_at, status, description, location)"
            " VALUES (?, ?, ?, ?, ?)",
            (package_id, e.get("occurred_at"), e.get("status"), e.get("description") or "", e.get("location")),
        )
        new_events += cur.rowcount
    latest = result.events[0] if result.events else {}
    fields = {
        "status": result.status,
        "status_detail": latest.get("description") or pkg["status_detail"],
        "last_location": latest.get("location") or pkg["last_location"],
        "last_event_at": latest.get("occurred_at") or pkg["last_event_at"],
        "eta": result.eta,
        "delivered_at": result.delivered_at or (pkg["delivered_at"] if result.status == "delivered" else None),
        "carrier": pkg["carrier"] or result.carrier,
        "tracking_error": None,
    }
    changed = bool(new_events) or any(pkg[k] != v for k, v in fields.items())
    fields["last_checked_at"] = now
    if changed:
        fields["updated_at"] = change_stamp()
    db.execute(
        f"UPDATE packages SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
        (*fields.values(), package_id),
    )
    return changed


def refresh_due(interval_minutes=None, provider=None):
    """Refresh every active package not checked in the last `interval_minutes`. Returns the count refreshed."""
    provider = provider or get_provider()
    if not provider.live:
        return 0
    interval = interval_minutes if interval_minutes is not None else current_app.config["TRACKING_REFRESH_MINUTES"]
    if interval_minutes is None and provider.name == "demo":
        interval = min(interval, 1)  # simulated packages move every few minutes
    db = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=interval)).strftime("%Y-%m-%d %H:%M:%S")
    ids = [r["id"] for r in db.execute(
        "SELECT id FROM packages WHERE archived = 0 AND status != 'delivered'"
        " AND created_at >= datetime('now', '-120 days')"
        " AND (last_checked_at IS NULL OR last_checked_at < ?) ORDER BY last_checked_at",
        (cutoff,),
    ).fetchall()]
    done = 0
    for package_id in ids:
        # Claim the row so that several app processes don't all refresh the same package.
        claimed = db.execute(
            "UPDATE packages SET last_checked_at = ? WHERE id = ? AND (last_checked_at IS NULL OR last_checked_at < ?)",
            (utcnow(), package_id, cutoff),
        ).rowcount
        db.commit()
        if not claimed:
            continue
        refresh_package(package_id, provider)
        db.commit()
        done += 1
    return done


def start_background_refresher(app):
    """Refresh active packages in a daemon thread, checking every minute for anything due."""

    def loop():
        while True:
            try:
                with app.app_context():
                    refresh_due()
            except Exception:  # noqa: BLE001 - keep the thread alive
                log.exception("Package refresh failed")
            time.sleep(60)

    threading.Thread(target=loop, name="package-refresher", daemon=True).start()
