"""verbatim.voiceprints — persistent local speaker voice-print gallery.

Stores L2-normalized speaker embeddings (from ECAPA-TDNN or compatible 16 kHz
speaker encoders) in a private JSON file at ~/.config/verbatim/voiceprints.json
(overrideable with VERBATIM_VOICEPRINTS_PATH). Stdlib-only so verbatim.core and
verbatim.cli stay dependency-free.
"""
from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_VOICEPRINTS_PATH = Path.home() / ".config/verbatim/voiceprints.json"
MAX_PROTOTYPES_PER_CHANNEL = 8
AUTO_THRESH = 0.42
MARGIN_THRESH = 0.08
SUGGEST_THRESH = 0.30
VALID_CHANNELS = ("mic", "loopback")


def gallery_path(path: str | Path | None = None) -> Path:
    """Resolve the voice-print gallery file path."""
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get("VERBATIM_VOICEPRINTS_PATH")
    if env:
        return Path(env).expanduser()
    return DEFAULT_VOICEPRINTS_PATH


def normalize_channel(channel: str | None) -> str:
    """Map channel aliases ('microphone', 'mic', 'loopback', 'mixed') to 'mic' or 'loopback'."""
    ch = (channel or "loopback").strip().lower()
    if ch in ("mic", "microphone", "left", "you"):
        return "mic"
    if ch in ("loopback", "remote", "right", "mixed"):
        return "loopback"
    raise ValueError(f"invalid voiceprint channel {channel!r} (expected 'mic' or 'loopback')")


def l2_normalize(vec: Iterable[float]) -> list[float]:
    """Return a unit-length list[float] from a numeric sequence."""
    vals = [float(x) for x in vec]
    if not vals:
        raise ValueError("embedding vector must not be empty")
    if any(not math.isfinite(x) for x in vals):
        raise ValueError("embedding vector contains non-finite values")
    norm = math.sqrt(sum(x * x for x in vals))
    if norm <= 1e-12:
        raise ValueError("embedding vector has zero norm")
    return [x / norm for x in vals]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Exact cosine similarity between two equal-length vectors."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    sim = dot / (na * nb)
    return max(-1.0, min(1.0, sim))


def compute_centroid(vectors: list[list[float]], weights: list[float] | None = None) -> list[float]:
    """Compute a (possibly weighted) L2-normalized centroid from equal-length vectors."""
    if not vectors:
        raise ValueError("cannot compute centroid of empty vector list")
    dim = len(vectors[0])
    if any(len(v) != dim for v in vectors):
        raise ValueError("all vectors must have the same dimension")
    if weights is None:
        w_list = [1.0] * len(vectors)
    else:
        if len(weights) != len(vectors):
            raise ValueError("weights length must match vectors length")
        w_list = [max(0.0, float(w)) for w in weights]
        if sum(w_list) <= 1e-12:
            w_list = [1.0] * len(vectors)
    acc = [0.0] * dim
    for v, w in zip(vectors, w_list):
        uv = l2_normalize(v)
        for i, x in enumerate(uv):
            acc[i] += w * x
    return l2_normalize(acc)


def _empty_gallery() -> dict[str, Any]:
    return {"version": 1, "speakers": {}}


def load_gallery(path: str | Path | None = None) -> dict[str, Any]:
    """Load the gallery JSON, returning an empty gallery if absent."""
    p = gallery_path(path)
    if not p.exists():
        return _empty_gallery()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_gallery()
    if not isinstance(data, dict) or not isinstance(data.get("speakers"), dict):
        return _empty_gallery()
    data.setdefault("version", 1)
    return data


def save_gallery(gallery: dict[str, Any], path: str | Path | None = None) -> Path:
    """Atomically write the gallery JSON with strict 0600 permissions."""
    p = gallery_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(gallery, indent=2) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, p)
        os.chmod(p, 0o600)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return p


def _recompute_centroids(entry: dict[str, Any]) -> None:
    protos = entry.get("prototypes") or []
    by_ch: dict[str, list[list[float]]] = {}
    all_vecs: list[list[float]] = []
    for pr in protos:
        vec = pr.get("vec")
        if not vec:
            continue
        ch = pr.get("channel", "loopback")
        by_ch.setdefault(ch, []).append(vec)
        all_vecs.append(vec)
    centroids = {ch: compute_centroid(vs) for ch, vs in by_ch.items() if vs}
    entry["centroids"] = centroids
    entry["centroid"] = compute_centroid(all_vecs) if all_vecs else []


def enroll_speaker(
    name: str,
    vec: Iterable[float],
    *,
    channel: str = "loopback",
    duration_s: float = 0.0,
    meeting_id: str = "",
    role: str = "",
    path: str | Path | None = None,
    max_prototypes: int = MAX_PROTOTYPES_PER_CHANNEL,
) -> dict[str, Any]:
    """Enroll (or update) a speaker prototype in the local gallery.

    Keeps up to `max_prototypes` (default 8) L2-normalized prototypes per
    (person, channel) and updates the computed unit centroids.
    """
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("speaker name must not be empty")
    ch = normalize_channel(channel)
    unit_vec = l2_normalize(vec)
    dur = max(0.0, float(duration_s))
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    gallery = load_gallery(path)
    speakers = gallery.setdefault("speakers", {})
    # Reuse existing entry matching case-insensitively if present.
    key = clean_name
    for existing_name in speakers:
        if existing_name.lower() == clean_name.lower():
            key = existing_name
            break
    entry = speakers.setdefault(key, {
        "name": key,
        "role": role.strip(),
        "prototypes": [],
        "centroids": {},
        "centroid": [],
    })
    if role.strip():
        entry["role"] = role.strip()

    proto = {
        "vec": unit_vec,
        "channel": ch,
        "duration_s": round(dur, 2),
        "meeting_id": str(meeting_id or ""),
        "enrolled_at": now_iso,
    }
    protos = list(entry.get("prototypes") or [])
    # Replace an existing prototype from the exact same meeting + channel.
    if proto["meeting_id"]:
        protos = [
            p for p in protos
            if not (p.get("meeting_id") == proto["meeting_id"] and p.get("channel") == ch)
        ]
    protos.append(proto)

    # Cap prototypes per channel to the most recent `max_prototypes`.
    cap = max(1, int(max_prototypes))
    ch_indices = [i for i, p in enumerate(protos) if p.get("channel") == ch]
    if len(ch_indices) > cap:
        drop = set(ch_indices[:-cap])
        protos = [p for i, p in enumerate(protos) if i not in drop]

    entry["prototypes"] = protos
    _recompute_centroids(entry)
    save_gallery(gallery, path)
    return entry


def list_speakers(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return summary rows for all enrolled speakers, sorted by name."""
    gallery = load_gallery(path)
    rows: list[dict[str, Any]] = []
    for name, entry in sorted(gallery.get("speakers", {}).items(), key=lambda kv: kv[0].lower()):
        protos = entry.get("prototypes") or []
        channels = sorted({p.get("channel", "loopback") for p in protos})
        total_dur = round(sum(float(p.get("duration_s") or 0.0) for p in protos), 2)
        last_at = max((p.get("enrolled_at") or "" for p in protos), default="")
        rows.append({
            "name": entry.get("name") or name,
            "role": entry.get("role") or "",
            "prototype_count": len(protos),
            "channels": channels,
            "total_duration_s": total_dur,
            "last_enrolled_at": last_at,
        })
    return rows


def forget_speaker(name: str, path: str | Path | None = None) -> bool:
    """Remove an enrolled speaker from the gallery. Returns True if removed."""
    target = (name or "").strip()
    if not target:
        return False
    gallery = load_gallery(path)
    speakers = gallery.get("speakers", {})
    found = None
    if target in speakers:
        found = target
    else:
        for k in speakers:
            if k.lower() == target.lower():
                found = k
                break
    if found is None:
        return False
    del speakers[found]
    save_gallery(gallery, path)
    return True


def _hungarian_max_weight(weights: list[list[float]]) -> list[tuple[int, int]]:
    """Exact maximum-weight 1-to-1 assignment (Kuhn-Munkres / Hungarian).

    Accepts an R x C matrix of non-negative weights and returns matched (row, col)
    pairs with positive weight.
    """
    rows = len(weights)
    if rows == 0:
        return []
    cols = len(weights[0])
    if cols == 0:
        return []
    n = max(rows, cols)
    max_w = max((w for row in weights for w in row), default=0.0)
    if max_w <= 0.0:
        return []

    # Build 1-indexed n x n minimization cost matrix.
    cost = [[max_w] * (n + 1) for _ in range(n + 1)]
    for i in range(rows):
        for j in range(cols):
            cost[i + 1][j + 1] = max_w - weights[i][j]

    u = [0.0] * (n + 1)
    v = [0.0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = 0
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0][j] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, n + 1):
        i = p[j]
        if 1 <= i <= rows and 1 <= j <= cols and weights[i - 1][j - 1] > 0.0:
            pairs.append((i - 1, j - 1))
    return pairs


def _speaker_centroid(entry: Mapping[str, Any], channel: str | None) -> list[float] | None:
    centroids = entry.get("centroids") or {}
    if channel and isinstance(centroids, Mapping) and channel in centroids and centroids[channel]:
        return l2_normalize(centroids[channel])
    overall = entry.get("centroid")
    if overall:
        return l2_normalize(overall)
    protos = entry.get("prototypes") or []
    vecs = [p["vec"] for p in protos if isinstance(p, Mapping) and p.get("vec")]
    if vecs:
        return compute_centroid(vecs)
    return None


def match_clusters(
    cluster_centroids: Mapping[str, Any],
    gallery: Mapping[str, Any] | None,
    auto_thresh: float = AUTO_THRESH,
    margin_thresh: float = MARGIN_THRESH,
    suggest_thresh: float = SUGGEST_THRESH,
) -> dict[str, Any]:
    """1-to-1 Hungarian cosine matching of cluster centroids against a gallery.

    Bands:
      - sim >= auto_thresh AND (sim - runner_up) >= margin_thresh -> auto_labels
      - sim >= suggest_thresh (but below auto band or margin)     -> suggested_speakers
      - sim < suggest_thresh                                      -> unmatched (never forced)

    `cluster_centroids` values may be plain float vectors (`[0.1, ...]`) or
    dicts (`{"vec": [...], "channel": "mic"|"loopback"}`).
    """
    speakers_raw = (
        gallery.get("speakers", {}) if isinstance(gallery, Mapping) and "speakers" in gallery
        else (gallery or {})
    )
    if not cluster_centroids or not speakers_raw:
        return {"auto_labels": {}, "suggested_speakers": {}, "scores": {}}

    cluster_ids: list[str] = []
    cluster_vecs: list[list[float]] = []
    cluster_channels: list[str | None] = []
    for cid, val in cluster_centroids.items():
        if isinstance(val, Mapping):
            raw_vec = val.get("vec")
            ch = normalize_channel(val.get("channel")) if val.get("channel") else None
        else:
            raw_vec = val
            ch = "mic" if str(cid).strip().lower() == "you" else None
        if raw_vec is None:
            continue
        try:
            uvec = l2_normalize(raw_vec)
        except ValueError:
            continue
        cluster_ids.append(str(cid))
        cluster_vecs.append(uvec)
        cluster_channels.append(ch)

    speaker_names = sorted(str(k) for k in speakers_raw.keys())
    if not cluster_ids or not speaker_names:
        return {"auto_labels": {}, "suggested_speakers": {}, "scores": {}}

    # Compute full cosine similarity matrix S[i][j].
    sim_matrix: list[list[float]] = []
    weights: list[list[float]] = []
    scores_out: dict[str, dict[str, float]] = {}

    for i, cid in enumerate(cluster_ids):
        row_sim: list[float] = []
        row_w: list[float] = []
        c_scores: dict[str, float] = {}
        for name in speaker_names:
            entry = speakers_raw[name]
            sc = _speaker_centroid(entry, cluster_channels[i]) if isinstance(entry, Mapping) else None
            if sc is None or len(sc) != len(cluster_vecs[i]):
                sim = 0.0
            else:
                sim = cosine_similarity(cluster_vecs[i], sc)
            row_sim.append(sim)
            # Edges below suggest_thresh get zero weight and are never matched.
            row_w.append(sim if sim >= suggest_thresh else 0.0)
            c_scores[name] = round(sim, 4)
        sim_matrix.append(row_sim)
        weights.append(row_w)
        scores_out[cid] = c_scores

    matched_pairs = _hungarian_max_weight(weights)

    auto_labels: dict[str, str] = {}
    suggested_speakers: dict[str, dict[str, Any]] = {}

    for r, c in matched_pairs:
        cid = cluster_ids[r]
        name = speaker_names[c]
        sim = sim_matrix[r][c]
        if sim < suggest_thresh:
            continue
        other_sims = [sim_matrix[r][j] for j in range(len(speaker_names)) if j != c]
        runner_up = max(other_sims) if other_sims else 0.0
        margin = sim - max(0.0, runner_up) if other_sims else sim
        if sim >= auto_thresh and margin >= margin_thresh:
            auto_labels[cid] = name
        else:
            suggested_speakers[cid] = {
                "name": name,
                "score": round(sim, 4),
                "margin": round(margin, 4),
            }

    return {
        "auto_labels": auto_labels,
        "suggested_speakers": suggested_speakers,
        "scores": scores_out,
    }
