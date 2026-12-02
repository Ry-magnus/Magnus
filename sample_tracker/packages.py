"""Package tracker: inbound and outbound packages with live carrier tracking."""
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for

from . import tracking
from .db import get_db
from .services import ValidationError, _clean, audit

bp = Blueprint("packages", __name__, url_prefix="/packages")

DIRECTIONS = {"inbound": "Inbound", "outbound": "Outbound"}


@bp.record_once
def register_template_globals(state):
    env = state.app.jinja_env
    env.globals.update(PACKAGE_STATUSES=tracking.STATUSES, DIRECTIONS=DIRECTIONS)
    env.globals["carrier_label"] = tracking.carrier_label
    env.globals["carrier_url"] = tracking.carrier_url


def user():
    return session["operator"]


def party_names():
    return get_db().execute("SELECT name FROM parties ORDER BY name").fetchall()


def _clean_package(data):
    direction = data.get("direction")
    if direction not in DIRECTIONS:
        raise ValidationError("Choose inbound or outbound.")
    tn = tracking.normalize_tracking_number(data.get("tracking_number"))
    if not tn:
        raise ValidationError("Tracking number is required.")
    if len(tn) < 6 or len(tn) > 40:
        raise ValidationError("That doesn't look like a tracking number (6–40 letters and digits).")
    counterparty = _clean(data.get("counterparty"))
    if not counterparty:
        raise ValidationError(
            "Enter who the package is coming from." if direction == "inbound" else "Enter who the package is going to."
        )
    contents = _clean(data.get("contents"))
    if not contents:
        raise ValidationError("Enter what is in the package (write 'unknown' if you don't know yet).")
    # Link to a saved vendor/customer when the name matches one.
    party = get_db().execute("SELECT id, name FROM parties WHERE name = ?", (counterparty,)).fetchone()
    return {
        "direction": direction,
        "tracking_number": tn,
        "carrier": tracking.detect_carrier(tn),
        "counterparty": party["name"] if party else counterparty,
        "party_id": party["id"] if party else None,
        "contents": contents,
    }


def _check_duplicate(fields, exclude_id=None):
    dup = get_db().execute(
        "SELECT id FROM packages WHERE tracking_number = ? AND direction = ? AND archived = 0 AND id != ?",
        (fields["tracking_number"], fields["direction"], exclude_id or 0),
    ).fetchone()
    if dup:
        raise ValidationError(f"Tracking number {fields['tracking_number']} is already in the list.")


def _refresh_now(package_id):
    """Fetch status right away; tracking problems are shown on the package and never block saving."""
    try:
        tracking.refresh_package(package_id)
    except Exception:  # noqa: BLE001
        tracking.log.exception("Immediate refresh failed for package %s", package_id)


# ---------------------------------------------------------------- list

@bp.route("/")
def index():
    direction = request.args.get("direction")
    if direction not in DIRECTIONS:
        direction = "inbound"
    show_delivered = request.args.get("show") == "delivered"
    db = get_db()
    rows = db.execute(
        "SELECT * FROM packages WHERE archived = 0 AND direction = ? AND "
        + ("status = 'delivered' ORDER BY delivered_at DESC" if show_delivered
           else "status != 'delivered' ORDER BY COALESCE(eta, '9999'), created_at DESC")
        + " LIMIT 500",
        (direction,),
    ).fetchall()
    counts = {d: db.execute(
        "SELECT COUNT(*) FROM packages WHERE archived = 0 AND status != 'delivered' AND direction = ?", (d,)
    ).fetchone()[0] for d in DIRECTIONS}
    return render_template("packages.html", rows=rows, direction=direction, show_delivered=show_delivered,
                           counts=counts, provider=tracking.get_provider())


@bp.route("/status.json")
def status_json():
    """Change feed so open pages can reload themselves when tracking updates arrive."""
    row = get_db().execute("SELECT COUNT(*) AS n, MAX(updated_at) AS ts FROM packages").fetchone()
    return jsonify({"version": f"{row['n']}:{row['ts']}"})


# ---------------------------------------------------------------- add / edit

@bp.route("/new", methods=["GET", "POST"])
def new():
    form = request.form if request.method == "POST" else {"direction": request.args.get("direction", "inbound")}
    if request.method == "POST":
        db = get_db()
        try:
            fields = _clean_package(request.form)
            _check_duplicate(fields)
            cur = db.execute(
                f"INSERT INTO packages ({', '.join(fields)}, created_by, created_at, updated_at)"
                f" VALUES ({', '.join('?' for _ in fields)}, ?, ?, ?)",
                (*fields.values(), user(), tracking.utcnow(), tracking.change_stamp()),
            )
            audit(user(), "package", cur.lastrowid, "create", fields)
            db.commit()
            _refresh_now(cur.lastrowid)
            db.commit()
            flash("Package added.", "success")
            return redirect(url_for("packages.index", direction=fields["direction"]))
        except ValidationError as exc:
            db.rollback()
            flash(str(exc), "error")
    return render_template("package_form.html", form=form, parties=party_names(), pkg=None)


@bp.route("/<int:package_id>/edit", methods=["GET", "POST"])
def edit(package_id):
    db = get_db()
    pkg = db.execute("SELECT * FROM packages WHERE id = ?", (package_id,)).fetchone()
    if pkg is None:
        abort(404)
    form = dict(pkg)
    if request.method == "POST":
        form = request.form
        try:
            fields = _clean_package(request.form)
            _check_duplicate(fields, exclude_id=package_id)
            changes = {k: {"from": pkg[k], "to": v} for k, v in fields.items() if pkg[k] != v}
            if changes:
                renumbered = "tracking_number" in changes
                if renumbered:
                    # A new tracking number starts a fresh history.
                    db.execute("DELETE FROM package_events WHERE package_id = ?", (package_id,))
                    fields.update(status="pending", status_detail=None, last_location=None, eta=None,
                                  delivered_at=None, last_event_at=None, last_checked_at=None, tracking_error=None)
                fields["updated_at"] = tracking.change_stamp()
                db.execute(
                    f"UPDATE packages SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                    (*fields.values(), package_id),
                )
                audit(user(), "package", package_id, "update", changes)
                db.commit()
                if renumbered:
                    _refresh_now(package_id)
                    db.commit()
            flash("Package updated.", "success")
            return redirect(url_for("packages.detail", package_id=package_id))
        except ValidationError as exc:
            db.rollback()
            flash(str(exc), "error")
    return render_template("package_form.html", form=form, parties=party_names(), pkg=pkg)


# ---------------------------------------------------------------- detail & actions

@bp.route("/<int:package_id>")
def detail(package_id):
    db = get_db()
    pkg = db.execute("SELECT * FROM packages WHERE id = ?", (package_id,)).fetchone()
    if pkg is None:
        abort(404)
    events = db.execute(
        "SELECT * FROM package_events WHERE package_id = ? ORDER BY occurred_at DESC, id DESC", (package_id,)
    ).fetchall()
    return render_template("package_detail.html", pkg=pkg, events=events, provider=tracking.get_provider())


@bp.route("/<int:package_id>/refresh", methods=["POST"])
def refresh(package_id):
    db = get_db()
    if db.execute("SELECT 1 FROM packages WHERE id = ?", (package_id,)).fetchone() is None:
        abort(404)
    provider = tracking.get_provider()
    if not provider.live:
        flash("Live tracking is not set up yet.", "error")
    else:
        changed = tracking.refresh_package(package_id, provider)
        db.commit()
        err = db.execute("SELECT tracking_error FROM packages WHERE id = ?", (package_id,)).fetchone()[0]
        if err:
            flash(err, "error")
        else:
            flash("Tracking updated." if changed else "No new tracking updates.", "success")
    return redirect(url_for("packages.detail", package_id=package_id))


@bp.route("/<int:package_id>/remove", methods=["POST"])
def remove(package_id):
    """Take a package off the list (kept in the database and audit trail)."""
    db = get_db()
    pkg = db.execute("SELECT direction FROM packages WHERE id = ?", (package_id,)).fetchone()
    if pkg is None:
        abort(404)
    db.execute("UPDATE packages SET archived = 1, updated_at = ? WHERE id = ?", (tracking.change_stamp(), package_id))
    audit(user(), "package", package_id, "archive", {})
    db.commit()
    flash("Package removed from the list.", "success")
    return redirect(url_for("packages.index", direction=pkg["direction"]))
