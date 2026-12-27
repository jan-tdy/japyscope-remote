"""Routes: catalog."""
from __future__ import annotations

import csv
import io
import sqlite3

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, url_for

from shared.db import CatalogRepo, db_session

from webui.catalog_csv import _catalog_csv_rows, _catalog_full_error, _catalog_lookup, _coordinate_error, _item_text_error, _parse_catalog_csv, _safe_download_filename
from webui.forms import _json_payload, _text
from webui.security import auth_required


def register(app: Flask) -> None:
    @app.route("/catalog")
    @auth_required
    def catalog():
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            catalogs = [(row, repo.list_items(row["id"])) for row in repo.list_catalogs()]
        return render_template("catalog.html", catalogs=catalogs)

    @app.route("/catalog/create", methods=["POST"])
    @auth_required
    def catalog_create():
        name = request.form.get("name", "").strip()
        if not name or len(name) > 80: abort(400, "Catalog name is required and must be at most 80 characters")
        try:
            with db_session(app.config["DATABASE"]) as conn: CatalogRepo(conn).create_catalog(name)
        except sqlite3.IntegrityError:
            flash("A catalog with that name already exists.", "error")
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/rename", methods=["POST"])
    @auth_required
    def catalog_rename(catalog_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 80: abort(400)
        try:
            with db_session(app.config["DATABASE"]) as conn:
                repo = CatalogRepo(conn)
                if repo.get_catalog(catalog_id) is None: abort(404)
                repo.rename_catalog(catalog_id, name)
        except sqlite3.IntegrityError:
            flash("A catalog with that name already exists.", "error")
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/delete", methods=["POST"])
    @auth_required
    def catalog_delete(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            repo.delete_catalog(catalog_id)
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/items", methods=["POST"])
    @auth_required
    def item_add(catalog_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 120: abort(400)
        coordinate_error = _coordinate_error(request.form.get("ra", "").strip(), request.form.get("dec", "").strip())
        coordinate_error = coordinate_error or _item_text_error(request.form.get("type", "").strip(), request.form.get("note", "").strip())
        if coordinate_error:
            flash(f"{name}: {coordinate_error}. Nothing was saved.", "error")
            return redirect(url_for("catalog"))
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            full_error = _catalog_full_error(repo.count_items(catalog_id), 1)
            if full_error:
                flash(f"{name}: {full_error}. Nothing was saved.", "error")
                return redirect(url_for("catalog"))
            repo.add_item(catalog_id, name, request.form.get("ra", "").strip(), request.form.get("dec", "").strip(), request.form.get("type", "").strip(), request.form.get("note", "").strip())
        return redirect(url_for("catalog"))

    @app.route("/catalog/items/<rowid:item_id>/delete", methods=["POST"])
    @auth_required
    def item_delete(item_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None: abort(404)
            repo.delete_item(item_id)
        return redirect(url_for("catalog"))

    @app.route("/catalog/items/<rowid:item_id>/edit", methods=["POST"])
    @auth_required
    def item_edit(item_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 120: abort(400)
        coordinate_error = _coordinate_error(request.form.get("ra", "").strip(), request.form.get("dec", "").strip())
        coordinate_error = coordinate_error or _item_text_error(request.form.get("type", "").strip(), request.form.get("note", "").strip())
        if coordinate_error:
            flash(f"{name}: {coordinate_error}. Nothing was saved.", "error")
            return redirect(url_for("catalog"))
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None: abort(404)
            repo.update_item(item_id, name, request.form.get("ra", "").strip(), request.form.get("dec", "").strip(), request.form.get("type", "").strip(), request.form.get("note", "").strip())
        return redirect(url_for("catalog"))

    @app.route("/catalog/lookup")
    @auth_required
    def catalog_lookup():
        name = request.args.get("name", "").strip()
        if not name or len(name) > 120:
            return jsonify(error="Enter an object name to look up"), 400
        payload, status = _catalog_lookup(name)
        return jsonify(payload), status

    @app.route("/catalog/import-template")
    @auth_required
    def catalog_import_template():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["name", "ra", "dec", "type", "note"])
        writer.writerow(["M31", "00:42:44", "+41:16:09", "Galaxy", "Andromeda Galaxy"])
        writer.writerow(["M42", "05:35:17", "-05:23:28", "Nebula", "Orion Nebula"])
        return Response(
            buffer.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=japyscope-catalog-import-template.csv"},
        )

    @app.route("/catalog/<rowid:catalog_id>/export")
    @auth_required
    def catalog_export(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            row = repo.get_catalog(catalog_id)
            if row is None: abort(404)
            items = repo.list_items(catalog_id)
        filename = _safe_download_filename(row["name"], ".csv")
        return Response(
            _catalog_csv_rows(items),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/catalog/<rowid:catalog_id>/import", methods=["POST"])
    @auth_required
    def catalog_import(catalog_id: int):
        try:
            items = _parse_catalog_csv(request.files.get("file"))
        except ValueError as exc:
            abort(400, str(exc))
        merge = request.form.get("merge") == "1"
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            full_error = _catalog_full_error(repo.count_items(catalog_id), len(items))
            if not items:
                flash("Nothing imported: the CSV contains no objects.", "warning")
            elif full_error:
                abort(400, full_error)
            elif merge:
                inserted, updated = repo.merge_items(catalog_id, items)
                flash(f"Imported {inserted} new object(s), updated {updated} existing.", "ok")
            else:
                repo.add_items(catalog_id, items)
                flash(f"Imported {len(items)} object(s).", "ok")
        return redirect(url_for("catalog"))

    def _serialize_catalog(conn, row) -> dict:
        repo = CatalogRepo(conn)
        return {**dict(row), "items": [dict(item) for item in repo.list_items(row["id"])]}

    @app.route("/api/v1/catalog", methods=["GET", "POST"])
    @auth_required
    def api_catalog():
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                name = _text(payload.get("name")).strip()
                if not name or len(name) > 80:
                    return jsonify(error="Catalog name is required and must be at most 80 characters"), 400
                try:
                    catalog_id = repo.create_catalog(name)
                except sqlite3.IntegrityError:
                    return jsonify(error="A catalog with that name already exists."), 409
                return jsonify(_serialize_catalog(conn, repo.get_catalog(catalog_id)))
            catalogs = [_serialize_catalog(conn, row) for row in repo.list_catalogs()]
        return jsonify(catalogs=catalogs)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/rename", methods=["POST"])
    @auth_required
    def api_catalog_rename(catalog_id: int):
        payload = _json_payload()
        name = _text(payload.get("name")).strip()
        if not name or len(name) > 80:
            return jsonify(error="Catalog name is required and must be at most 80 characters"), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            try:
                repo.rename_catalog(catalog_id, name)
            except sqlite3.IntegrityError:
                return jsonify(error="A catalog with that name already exists."), 409
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/delete", methods=["POST"])
    @auth_required
    def api_catalog_delete(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            repo.delete_catalog(catalog_id)
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/items", methods=["POST"])
    @auth_required
    def api_item_add(catalog_id: int):
        payload = _json_payload()
        name = _text(payload.get("name")).strip()
        if not name or len(name) > 120:
            return jsonify(error="Object name is required and must be at most 120 characters"), 400
        coordinate_error = _coordinate_error(_text(payload.get("ra")).strip(), _text(payload.get("dec")).strip())
        coordinate_error = coordinate_error or _item_text_error(_text(payload.get("type")).strip(), _text(payload.get("note")).strip())
        if coordinate_error:
            return jsonify(error=coordinate_error), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            full_error = _catalog_full_error(repo.count_items(catalog_id), 1)
            if full_error:
                return jsonify(error=full_error), 409
            item_id = repo.add_item(
                catalog_id, name,
                _text(payload.get("ra")).strip(), _text(payload.get("dec")).strip(),
                _text(payload.get("type")).strip(), _text(payload.get("note")).strip(),
            )
            item = repo.get_item(item_id)
        return jsonify(dict(item))

    @app.route("/api/v1/catalog/items/<rowid:item_id>/edit", methods=["POST"])
    @auth_required
    def api_item_edit(item_id: int):
        payload = _json_payload()
        name = _text(payload.get("name")).strip()
        if not name or len(name) > 120:
            return jsonify(error="Object name is required and must be at most 120 characters"), 400
        coordinate_error = _coordinate_error(_text(payload.get("ra")).strip(), _text(payload.get("dec")).strip())
        coordinate_error = coordinate_error or _item_text_error(_text(payload.get("type")).strip(), _text(payload.get("note")).strip())
        if coordinate_error:
            return jsonify(error=coordinate_error), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None:
                return jsonify(error="Object not found"), 404
            repo.update_item(
                item_id, name,
                _text(payload.get("ra")).strip(), _text(payload.get("dec")).strip(),
                _text(payload.get("type")).strip(), _text(payload.get("note")).strip(),
            )
            item = repo.get_item(item_id)
        return jsonify(dict(item))

    @app.route("/api/v1/catalog/items/<rowid:item_id>/delete", methods=["POST"])
    @auth_required
    def api_item_delete(item_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None:
                return jsonify(error="Object not found"), 404
            repo.delete_item(item_id)
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/lookup")
    @auth_required
    def api_catalog_lookup():
        name = request.args.get("name", "").strip()
        if not name or len(name) > 120:
            return jsonify(error="Enter an object name to look up"), 400
        payload, status = _catalog_lookup(name)
        return jsonify(payload), status

    @app.route("/api/v1/catalog/<rowid:catalog_id>/import", methods=["POST"])
    @auth_required
    def api_catalog_import(catalog_id: int):
        try:
            items = _parse_catalog_csv(request.files.get("file"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        merge = request.form.get("merge") == "1"
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            if not items:
                counts = {"inserted": 0, "updated": 0} if merge else {"imported": 0}
                return jsonify(ok=True, warning="Nothing imported: the CSV contains no objects.", **counts)
            full_error = _catalog_full_error(repo.count_items(catalog_id), len(items))
            if full_error:
                return jsonify(error=full_error), 400
            if merge:
                inserted, updated = repo.merge_items(catalog_id, items)
                return jsonify(ok=True, inserted=inserted, updated=updated)
            repo.add_items(catalog_id, items)
        return jsonify(ok=True, imported=len(items))
