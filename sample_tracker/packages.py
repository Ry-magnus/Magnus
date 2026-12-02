"""Package tracker: inbound and outbound packages with live carrier tracking."""
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for

from . import tracking
from .db import get_db
from .services import ValidationError, _clean, audit

bp = Blueprint("packages", __name__, url_prefix="/packages")

DIRECTIONS = {"inbound": "Inbound", "outbound": "Outbound"}
ACTIVE_SQL = "p.archived = 0 AND p.status != 'delivered'"
EDIT_FIELDS = ("direction", "tracking_number", "carrier", "counterparty", "contents", "reference", "notes")


@bp.record_once
def register_template_globals(state):
    env = state.app.jinja_env
    env.globals.update(PACKAGE_STATUSES=tracking.STATUSES, CARRIERS=tracking.CARRIERS, DIRECTIONS=DIRECTIONS)
    env.globals["carrier_label"] = tracking.carrier_label
    env.globals["carrier_url"] = tracking.carrier_url


def user():
    return session["operator"]


def party_names():
    return get_db().execute("SELECT id, name, party_type FROM parties ORDER BY name").fetchall()


def _clean_package(data):
    direction = data.get("direction")
    if direction not in DIRECTIONS:
        raise ValidationError("Choose inbound or outbound.")
    tn = tracking.normalize_tracking_number(data.get("tracking_number"))
    if not tn:
        raise ValidationError("Tracking number is required.")
    if len(tn) < 6 or len(tn) > 40:
        raise ValidationError("That doesn't look like a tracking number (6–40 letters and digits).")
    contents = _clean(data.get("contents"))
    if not contents:
        raise ValidationError("Describe what is in the package (write 'unknown' if you don't know yet).")
    counterparty = _clean(data.get("counterparty"))
    if not counterparty:
        raise ValidationError(
            "Enter who the package is coming from." if direction == "inbound" else "Enter who the package is going to."
        )
    carrier = _clean(data.get("carrier"))
    if carrier in (None, "auto"):
        carrier = tracking.detect_carrier(tn)
    party = get_db().execute("SELECT id, name FROM parties WHERE name = ?", (counterparty,)).fetchone()
    return {
        "direction": direction,
        "tracking_number": tn,
        "carrier": carrier,
        "counterparty": party["name"] if party else counterparty,
        "party_id": party["id"] if party else None,
        "contents": contents,
        "reference": _clean(data.get("reference")),
        "notes": _clean(data.get("notes")),
    }


def _check_duplicate(fields, exclude_id=None):
    dup = get_db().execute(
        "SELECT id FROM packages WHERE tracking_number = ? AND direction = ? AND archived = 0 AND id != ?",
        (fields["tracking_number"], fields["direction"], exclude_id or 0),
    ).fetchone()
    if dup:
        raise ValidationError(
            f"Tracking number {fields['tracking_number']} is already being tracked (package #{dup['id']})."
        )


def _refresh_now(package_id):
    """Fetch status right away; tracking problems are shown on the package, never block saving."""
    try:
        tracking.refresh_package(package_id)
    except Exception:  # noqa: BLE001
        tracking.log.exception("Immediate refresh failed for package %s", package_id)


# ---------------------------------------------------------------- list

@bp.route("/")
def index():
    args = request.args
    direction = args.get("direction", "")
    view = args.get("view", "active")
    q = (args.get("q") or "").strip()
    where, params = [], []
    if direction in DIRECTIONS:
        where.append("p.direction = ?")
        params.append(direction)
    if view == "active":
        where.append(ACTIVE_SQL)
    elif view == "delivered":
        where.append("p.archived = 0 AND p.status = 'delivered'")
    elif view == "problems":
        where.append("p.archived = 0 AND (p.status IN ('exception', 'failed_attempt') OR p.tracking_error IS NOT NULL)")
    elif view == "archived":
        where.append("p.archived = 1")
    if q:
        like = f"%{q}%"
        where.append("(p.tracking_number LIKE ? OR p.counterparty LIKE ? OR p.contents LIKE ? OR p.reference LIKE ?"
                     " OR p.notes LIKE ?)")
        params.extend([like] * 5)
    sql = "SELECT p.* FROM packages p" + (" WHERE " + " AND ".join(where) if where else "")
    sql += (" ORDER BY CASE p.status WHEN 'out_for_delivery' THEN 0 WHEN 'exception' THEN 1 WHEN 'failed_attempt' THEN 1"
            " WHEN 'available_for_pickup' THEN 1 ELSE 2 END, COALESCE(p.last_event_at, p.created_at) DESC LIMIT 500")
    rows = get_db().execute(sql, params).fetchall()
    counts = get_db().execute(
        f"SELECT SUM(direction = 'inbound' AND {ACTIVE_SQL}) AS inbound,"
        f" SUM(direction = 'outbound' AND {ACTIVE_SQL}) AS outbound,"
        " SUM(archived = 0 AND status = 'out_for_delivery') AS ofd,"
        " SUM(archived = 0 AND (status IN ('exception', 'failed_attempt') OR tracking_error IS NOT NULL)) AS problems,"
        " SUM(archived = 0 AND status = 'delivered' AND delivered_at >= date('now', '-7 days')) AS delivered_week"
        " FROM packages p"
    ).fetchone()
    return render_template(
        "packages.html", rows=rows, counts=counts, direction=direction, view=view, q=q,
        provider=tracking.get_provider(),
    )


@bp.route("/status.json")
def status_json():
    """Lightweight change feed so open pages can reload themselves when tracking updates arrive."""
    row = get_db().execute("SELECT COUNT(*) AS n, MAX(updated_at) AS ts FROM packages").fetchone()
    return jsonify({"version": f"{row['n']}:{row['ts']}"})


# ---------------------------------------------------------------- create / edit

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
            package_id = cur.lastrowid
            audit(user(), "package", package_id, "create", fields)
            db.commit()
            _refresh_now(package_id)
            db.commit()
            flash("Package added. Tracking updates will appear automatically.", "success")
            if request.form.get("add_another"):
                return redirect(url_for("packages.new", direction=fields["direction"]))
            return redirect(url_for("packages.detail", package_id=package_id))
        except ValidationError as exc:
            db.rollback()
            flash(str(exc), "error")
    return render_template("package_form.html", form=form, parties=party_names(), is_new=True)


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
                if renumbered or "carrier" in changes:
                    _refresh_now(package_id)
                    db.commit()
            flash("Package updated.", "success")
            return redirect(url_for("packages.detail", package_id=package_id))
        except ValidationError as exc:
            db.rollback()
            flash(str(exc), "error")
    return render_template("package_form.html", form=form, parties=party_names(), is_new=False, pkg=pkg)


# ---------------------------------------------------------------- detail & actions

@bp.route("/<int:package_id>")
def detail(package_id):
    db = get_db()
    pkg = db.execute(
        "SELECT p.*, pa.party_type, m.movement_type AS linked_type, m.sample_id AS linked_sample_id"
        " FROM packages p LEFT JOIN parties pa ON pa.id = p.party_id LEFT JOIN movements m ON m.id = p.movement_id"
        " WHERE p.id = ?",
        (package_id,),
    ).fetchone()
    if pkg is None:
        abort(404)
    events = db.execute(
        "SELECT * FROM package_events WHERE package_id = ? ORDER BY occurred_at DESC, id DESC", (package_id,)
    ).fetchall()
    audit_rows = db.execute(
        "SELECT * FROM audit_log WHERE entity = 'package' AND entity_id = ? ORDER BY id DESC", (package_id,)
    ).fetchall()
    return render_template("package_detail.html", pkg=pkg, events=events, audit=audit_rows,
                           provider=tracking.get_provider())


@bp.route("/<int:package_id>/refresh", methods=["POST"])
def refresh(package_id):
    db = get_db()
    if db.execute("SELECT 1 FROM packages WHERE id = ?", (package_id,)).fetchone() is None:
        abort(404)
    provider = tracking.get_provider()
    if not provider.live:
        flash("Live tracking is not set up. See the note at the top of the Packages page.", "error")
    else:
        changed = tracking.refresh_package(package_id, provider)
        db.commit()
        err = db.execute("SELECT tracking_error FROM packages WHERE id = ?", (package_id,)).fetchone()[0]
        if err:
            flash(err, "error")
        else:
            flash("Tracking updated." if changed else "No new tracking updates.", "success")
    return redirect(url_for("packages.detail", package_id=package_id))


@bp.route("/refresh-all", methods=["POST"])
def refresh_all():
    provider = tracking.get_provider()
    if not provider.live:
        flash("Live tracking is not set up.", "error")
    else:
        n = tracking.refresh_due(interval_minutes=0, provider=provider)
        flash(f"Checked {n} active package(s) with the carrier.", "success")
    return redirect(request.referrer or url_for("packages.index"))


@bp.route("/<int:package_id>/archive", methods=["POST"])
def archive(package_id):
    db = get_db()
    pkg = db.execute("SELECT archived FROM packages WHERE id = ?", (package_id,)).fetchone()
    if pkg is None:
        abort(404)
    new_value = 0 if pkg["archived"] else 1
    db.execute("UPDATE packages SET archived = ?, updated_at = ? WHERE id = ?", (new_value, tracking.change_stamp(), package_id))
    audit(user(), "package", package_id, "archive" if new_value else "unarchive", {})
    db.commit()
    flash("Package archived." if new_value else "Package restored.", "success")
    return redirect(url_for("packages.detail", package_id=package_id))


def link_movement(package_id, movement_id):
    """Called by the receive / send-out forms when they were started from a package."""
    db = get_db()
    try:
        package_id = int(package_id)
    except (TypeError, ValueError):
        return
    db.execute("UPDATE packages SET movement_id = ?, updated_at = ? WHERE id = ? AND movement_id IS NULL",
               (movement_id, tracking.change_stamp(), package_id))
