"""Face names from the camera's own gallery (opt-in ``faces.from_camera``).

A person named in the Tapo app is named in alerts without copying the camera's face id into
the ``names_env`` variable. Read-only: one ``searchFacesInfo`` per camera and hour, on the
session the control pass already holds. The env mapping wins over the gallery.
"""

from __future__ import annotations

import logging

from . import camera

log = logging.getLogger(__name__)

REFRESH_S = 3600
RETRY_S = 300       # once, after a first failed read
# The parameters the Tapo app sends; 50 is the gallery's size (20 familiar + 30 strangers).
QUERY = {"update_time": 0, "strategy": "select", "face_id": [], "tag": [],
         "trans_limit": 50, "sort_by": "fresh_time"}


def parse_gallery(result) -> dict:
    """``{face_id: name}`` for the named faces of a ``searchFacesInfo`` answer. Pure.

    Unnamed faces carry ``tag: stranger`` and a generated name; they stay unnamed here, so
    ``ignore_known`` never treats them as known.
    """
    names = {}
    for face in result["face_detection"]["search_faces_info_result"]["faces_infos"]:
        name = str(face.get("name") or "").strip()
        if isinstance(face.get("face_id"), int) and name and face.get("tag") != "stranger":
            names[face["face_id"]] = name
    return names


def refresh(app, cam_clients, state, *, now, secrets):
    """Re-read the galleries that are due and publish the merged ``secrets["face_names"]``.

    A failed read keeps the last names. An authentication error stops the reads of that
    camera until restart: repeating it could lock the camera's account.
    """
    if not (app.faces or {}).get("from_camera"):
        return
    from .cli import _no_login_reason

    if state.face_env_names is None:
        state.face_env_names = dict(secrets.get("face_names") or {})
    for cfg in app.cameras:
        client = cam_clients.get(cfg.name)
        if client is None or _no_login_reason(cfg):
            continue
        if now < state.face_gallery_due.get(cfg.name, 0):
            continue
        state.face_gallery_due[cfg.name] = now + REFRESH_S
        try:
            names = parse_gallery(client.executeFunction(
                "searchFacesInfo", {"face_detection": {"search_faces_info": QUERY}}))
        except Exception as exc:  # noqa: BLE001 - names are a caption extra
            if camera.is_authentication_error(exc):
                state.face_gallery_due[cfg.name] = float("inf")
                log.warning("%s: face gallery read refused as unauthorised; not asking "
                            "again until restart", cfg.name)
            elif cfg.name not in state.face_gallery_failed:
                state.face_gallery_failed.add(cfg.name)
                state.face_gallery_due[cfg.name] = now + RETRY_S
                log.warning("%s: face gallery not read (%s)", cfg.name, type(exc).__name__)
            else:
                log.debug("%s: face gallery not read (%s)", cfg.name, type(exc).__name__)
            continue
        state.face_gallery_failed.discard(cfg.name)
        if names != state.face_gallery.get(cfg.name):
            log.info("%s: %d named face(s) in the camera gallery", cfg.name, len(names))
        state.face_gallery[cfg.name] = names
    merged = {}
    for names in state.face_gallery.values():
        merged.update(names)
    merged.update(state.face_env_names)
    secrets["face_names"] = merged
