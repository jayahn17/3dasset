"""Bridge: assetpipe assets -> son's LifeTwin / JayAsset twin.

son (github.com/jayahn17/son) already owns the twin *platform*: the
canonical schema, the spatial model, `api/quest-asset-scan.js` (the Quest
scan ingest + closet), and `src/son/cad_urdf_usd.py` (mesh -> URDF/USD).
What it does NOT have is the thing that actually *produces* detections —
the CV + reconstruction compute. That is assetpipe.

This module maps assetpipe's catalog rows into the exact payload
`api/quest-asset-scan.js` consumes (action `ingest_scan` / `preview_scan`),
so the GPU worker feeds the twin directly. See docs/SON_INTEGRATION.md.

Only the POST needs `requests`; building the payload is pure stdlib.

``build_quest_scan_payload`` is where export-son sets ``capture_id``. That
field is the string son requires on
``docs/cloud/scene_capture_reconstruction_contract.json`` (a stable id for a
room, object, or scene capture batch). Asset identity stays ``asset_id``,
which son saves in JayAsset. This body does not read JayFin and does not
carry a price. Meshes stay URLs (or a short local path when no blob upload
ran); the bytes never ride in the JSON.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Iterable

# Son's scene contract: capture_id is a required string.
_PRICE_KEYS = frozenset({
    "price", "price_usd", "price_cents", "resale_price", "resale_value",
    "estimated_value", "market_value", "value_usd", "jayfin",
})
_MESH_KEYS = frozenset({
    "point_cloud", "pointcloud", "point_cloud_data", "scene_mesh_data",
    "rgb_frames", "rgb_keyframes", "image_data_url", "photo_data_url",
    "video_data_url", "mesh_bytes", "mesh_data", "glb_bytes", "ply_bytes",
    "obj_data",
})

# recon method -> son's per-detection `jay3d_state`
_JAY3D_STATE = {
    "procedural_box": "box proxy ready",
    "trellis": "single-image mesh — owner review",
    "nerfstudio": "multi-view scan mesh",
}

# capture source -> son capture-packet `evidence` (subset of its allowed set)
_EVIDENCE = {
    "quest3": ["rgb_keyframes", "spatial_anchors", "depth"],
    "folder": ["rgb_keyframes"],
    "demo": ["manual_note"],
}


def _pose_to_xyz_yaw(world_pose: list[float] | None) -> tuple[float, float, float, float]:
    """Row-major 4x4 camera/object-to-world -> (x, y, z, yaw_deg).

    Translation is the last column; yaw is rotation about world-up (approx).
    Returns zeros when no pose is available.
    """
    if not world_pose or len(world_pose) < 12:
        return (0.0, 0.0, 0.0, 0.0)
    m = world_pose
    x, y, z = m[3], m[7], m[11]
    yaw = math.degrees(math.atan2(m[4], m[0]))  # atan2(r10, r00)
    return (round(x, 4), round(y, 4), round(z, 4), round(yaw, 2))


def asset_to_detection(row: dict[str, Any], mesh_ref: str | None = None) -> dict[str, Any]:
    """One assetpipe catalog row -> one son `detected_assets[]` entry.

    ``mesh_ref`` overrides ``model_3d_ref`` with a blob URL when the mesh was
    uploaded to storage (see build_quest_scan_payload's ``uploader``); the raw
    PLY/GLB never travels through son's API body.
    """
    extra = _loads(row.get("extra"), {})
    tags = _loads(row.get("tags"), [])
    method = extra.get("recon_method", "")
    source = row.get("source", "folder")
    x, y, z, yaw = _pose_to_xyz_yaw(_loads(row.get("world_pose"), None))
    loc_label = row.get("location") or "unassigned zone"

    return {
        "asset_id": row["asset_id"],
        "label": row["label"],
        "kind": row.get("category", "physical_asset"),
        "category": (tags[0] if tags else "physical"),
        "confidence": float(extra.get("detection_score", 0.7)),
        "location": {
            "site": "Home Lab",
            "room": loc_label,
            "zone": loc_label,
            "shelf": "unassigned shelf",
            "x": x, "y": y, "z": z, "yaw": yaw,
        },
        "method": f"assetpipe: {method or 'procedural'} + open-vocab detect",
        "evidence": _EVIDENCE.get(source, ["rgb_keyframes"]),
        "closet_action": "upsert",
        "state_change": "assetpipe reconstruction ready for owner review",
        "jay3d_state": _JAY3D_STATE.get(method, "proxy pending"),
        # extra refs son's TwinItem schema can carry (model_3d_ref etc.)
        "model_3d_ref": mesh_ref if mesh_ref is not None else row.get("mesh_path", ""),
        "urdf_ref": row.get("urdf_path") or "",
        "preview_image_ref": row.get("thumbnail_path") or "",
        "dimensions_m": [row.get("dim_w"), row.get("dim_h"), row.get("dim_d")],
    }


def _walk(node: Any):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _string_has_mesh_bytes(text: str) -> bool:
    """True when a JSON string is mesh file contents, not a URL or path."""
    if "glTF" in text or text.startswith("data:"):
        return True
    first = text.lstrip().splitlines()[0].strip() if text.strip() else ""
    if first == "ply":
        return True
    if "end_header" in text and ("element vertex" in text or "property float" in text):
        return True
    if text.count("\n") >= 3 and sum(
        1 for line in text.splitlines() if line.startswith("v ")
    ) >= 3:
        return True
    if len(text) > 4096:
        return True
    return _base64_mesh_prefix(text)


def _base64_mesh_prefix(text: str) -> bool:
    compact = "".join(text.split())
    if len(compact) < 80 or len(compact) % 4 != 0:
        return False
    alphabet = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
    if any(ch not in alphabet for ch in compact):
        return False
    import base64
    try:
        raw = base64.b64decode(compact[:64], validate=True)
    except (ValueError, TypeError):
        return False
    return raw.startswith(b"glTF") or raw.startswith(b"ply")


def export_son_contract_errors(payload: dict[str, Any]) -> list[str]:
    """CPU check for an export-son body.

    Fails when ``capture_id`` is missing, blank, or not a string, when the
    body carries mesh bytes, or when it carries a price. JayFin is not a
    field on this record.
    """
    if not isinstance(payload, dict):
        return ["capture_id omitted or not a string"]
    errors: list[str] = []
    capture_id = payload.get("capture_id")
    if not isinstance(capture_id, str) or not capture_id.strip():
        errors.append("capture_id omitted or not a string")
    saw_mesh = False
    saw_price = False
    for key, value in _walk(payload):
        key_name = key.lower() if isinstance(key, str) else ""
        if key_name in _PRICE_KEYS:
            saw_price = True
        if key_name in _MESH_KEYS:
            saw_mesh = True
        if isinstance(value, (bytes, bytearray)) or (
            isinstance(value, str) and _string_has_mesh_bytes(value)
        ):
            saw_mesh = True
    if saw_mesh:
        errors.append("payload carries mesh bytes")
    if saw_price:
        errors.append("payload carries a price")
    return errors


def build_quest_scan_payload(
    rows: Iterable[dict[str, Any]],
    scan_id: str = "assetpipe-scan",
    label: str = "assetpipe reconstruction batch",
    account_id: str = "acct_lifetwin_shared",
    action: str = "preview_scan",
    uploader=None,
    capture_id: str | None = None,
) -> dict[str, Any]:
    """Assemble the full POST body for `api/quest-asset-scan.js`.

    Sets ``capture_id`` on the envelope. Callers that omit it cite ``scan_id``,
    so the quest-asset-scan batch and son's scene contract share one string.
    Pass ``capture_id`` when the capture already has its own id.

    When ``uploader`` is given (see integrations.blob), each asset's mesh file
    is uploaded to blob storage and ``model_3d_ref`` is set to the returned
    URL — so a 30 MB+ PLY/GLB flows to storage while only its URL + metadata
    go through son's 4 MB API body.
    """
    detections = []
    for r in rows:
        mesh_ref = None
        if uploader is not None:
            mesh_path = r.get("mesh_path", "")
            if mesh_path and os.path.exists(mesh_path):
                # namespace by asset_id so identically-named meshes
                # (every asset has a "model.obj") don't collide in storage
                dest = f"{r['asset_id']}/{os.path.basename(mesh_path)}"
                mesh_ref = uploader.upload(mesh_path, dest_name=dest)
        detections.append(asset_to_detection(r, mesh_ref=mesh_ref))
    # None means "cite the batch id". An explicit value, including "", is kept
    # so the CPU check can fail a blank id instead of inventing one.
    cited_capture_id = scan_id if capture_id is None else capture_id
    return {
        "action": action,  # preview_scan (no persist) | ingest_scan
        "capture_id": cited_capture_id,
        "scan_id": scan_id,
        "account_id": account_id,
        "label": label,
        "source_device": {
            "platform": "meta_quest",
            "device_label": "Meta Quest 3 (Passthrough Camera API)",
            "app_label": "assetpipe capture + reconstruction worker",
        },
        "capture_types": sorted({e for d in detections for e in d["evidence"]})
        or ["rgb_keyframes"],
        "detected_assets": detections,
        "scene_version": {
            "version_id": f"{scan_id}-v1",
            "label": label,
            "changed": f"{len(detections)} assets reconstructed by assetpipe",
        },
    }


def post_scan(payload: dict[str, Any], endpoint: str, timeout_s: float = 30.0) -> dict[str, Any]:
    """POST the payload to a running son `/api/quest-asset-scan`. Needs requests.

    Refuses a body that omits ``capture_id``, carries mesh bytes, or carries
    a price. The mesh stays at its URL.
    """
    errors = export_son_contract_errors(payload)
    if errors:
        raise ValueError("export-son contract: " + "; ".join(errors))
    import requests  # lazy

    resp = requests.post(endpoint, json=payload, timeout=timeout_s)
    resp.raise_for_status()
    return resp.json()


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default
