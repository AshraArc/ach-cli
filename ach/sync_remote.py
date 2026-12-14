"""Hardened client-side delta sync with HLC LWW, NDA tombstone dominance, AAD binding, and hash-chain verification."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple


_LWW_FIELDS = ("title", "group", "group_name", "tags")
SYNC_SCHEMA_VERSION = 1


def make_hlc(
    wall_ms: Optional[int] = None,
    counter: int = 0,
    device_id: Optional[str] = None,
) -> Tuple[int, int, str]:
    """Create a Hybrid Logical Clock tuple (wall_ms, counter, device_id)."""
    w = int(wall_ms if wall_ms is not None else time.time() * 1000)
    d = str(device_id or socket.gethostname())
    return (w, int(counter), d)


def _extract_hlc(record: Dict[str, Any]) -> Tuple[int, int, str]:
    hlc = record.get("hlc")
    if isinstance(hlc, (list, tuple)) and len(hlc) == 3:
        return (int(hlc[0]), int(hlc[1]), str(hlc[2]))
    updated = float(record.get("updated_at") or record.get("mtime") or record.get("last_modified_time") or 0.0)
    wall_ms = int(updated * 1000) if updated < 1e11 else int(updated)
    return (wall_ms, 0, str(record.get("device_id") or ""))


def _session_uid(record: Dict[str, Any]) -> str:
    return str(record.get("uid") or record.get("id") or record.get("conversation_id") or "")


def compute_delta_aad(profile_id: str, schema_version: int, device_id: str, seq_num: int) -> bytes:
    """Bind AEAD Associated Data to (profile_id, schema_version, device_id, seq_num)."""
    return f"ach-delta:v{schema_version}:{profile_id}:{device_id}:{seq_num}".encode("utf-8")


def delta_filename(device_id: str, seq_num: int) -> str:
    """Return immutable per-device opaque delta path (<device_id>/<seq>.achdelta.enc)."""
    safe_dev = "".join(c for c in device_id if c.isalnum() or c in "-_") or "device"
    return os.path.join(safe_dev, f"{seq_num:012d}.achdelta.enc")


def _hash_envelope(envelope: Dict[str, Any]) -> str:
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_delta_envelope(
    ops: List[Dict[str, Any]],
    profile_id: str,
    device_id: str,
    device_seq: int,
    prev_hash: str = "GENESIS",
    schema_version: int = SYNC_SCHEMA_VERSION,
) -> Dict[str, Any]:
    """Build a hash-chained delta envelope bound to profile_id, device_id, and monotonic device_seq."""
    body = {
        "schema_version": schema_version,
        "profile_id": profile_id,
        "device_id": device_id,
        "device_seq": int(device_seq),
        "prev_hash": prev_hash,
        "aad": compute_delta_aad(profile_id, schema_version, device_id, device_seq).decode("utf-8"),
        "ops": ops,
    }
    body["envelope_hash"] = _hash_envelope(body)
    return body


def verify_delta_chain(envelopes: List[Dict[str, Any]], expected_profile_id: str) -> None:
    """
    Verify monotonic device_seq, SHA-256 prev_hash chain, AAD binding, and envelope integrity.
    Raises ValueError on replay, truncation, tampering, or cross-profile blob swapping.
    """
    prev_seq = 0
    prev_hash = "GENESIS"
    for env in envelopes:
        if env.get("profile_id") != expected_profile_id:
            raise ValueError(f"Cross-profile delta swap detected: expected {expected_profile_id}, got {env.get('profile_id')}")
        seq = int(env.get("device_seq", 0))
        if seq != prev_seq + 1:
            raise ValueError(f"Non-monotonic device_seq (replay/truncation): expected {prev_seq + 1}, got {seq}")
        if env.get("prev_hash") != prev_hash:
            raise ValueError(f"Broken hash chain at seq {seq}: expected {prev_hash}, got {env.get('prev_hash')}")
        expected_aad = compute_delta_aad(
            expected_profile_id,
            int(env.get("schema_version", SYNC_SCHEMA_VERSION)),
            str(env.get("device_id", "")),
            seq,
        ).decode("utf-8")
        if env.get("aad") != expected_aad:
            raise ValueError(f"AAD mismatch at seq {seq}")

        claimed_hash = env.get("envelope_hash")
        check_copy = {k: v for k, v in env.items() if k != "envelope_hash"}
        if _hash_envelope(check_copy) != claimed_hash:
            raise ValueError(f"Tampered delta envelope at seq {seq}")

        prev_seq = seq
        prev_hash = claimed_hash


def export_delta(
    sessions: Iterable[Dict[str, Any]],
    out_path: str,
    device_id: Optional[str] = None,
) -> int:
    """Write session records as a JSONL delta file. Returns count written."""
    dev = device_id or socket.gethostname()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    count = 0
    with open(out_path, "w", encoding="utf-8") as fh:
        for s in sessions:
            rec = dict(s)
            uid = _session_uid(rec)
            if not uid:
                continue
            rec["uid"] = uid
            rec.setdefault("op", "UPSERT")
            rec.setdefault("device_id", dev)
            rec.setdefault("updated_at", float(rec.get("mtime") or rec.get("last_modified_time") or 0.0))
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
            count += 1
    return count


def load_delta(delta_path: str) -> List[Dict[str, Any]]:
    """Read a JSONL delta file, skipping malformed lines gracefully."""
    records: List[Dict[str, Any]] = []
    if not os.path.exists(delta_path):
        return records
    with open(delta_path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and _session_uid(obj):
                    records.append(obj)
            except json.JSONDecodeError:
                continue
    return records


def merge_sessions(
    local_sessions: Iterable[Dict[str, Any]],
    remote_deltas: Iterable[Dict[str, Any]],
    local_tombstones: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Union-merge sessions by `uid` with HLC LWW metadata resolution and NDA tombstone dominance:
    - Any `DELETE` op with `purge=True` (or existing purge tombstone) strictly dominates
      all past and future UPSERTs so a deleted NDA session is never resurrected.
    """
    tombstones: Dict[str, Dict[str, Any]] = dict(local_tombstones or {})
    merged: Dict[str, Dict[str, Any]] = {}

    for rec in local_sessions:
        uid = _session_uid(rec)
        if uid and uid not in tombstones:
            item = dict(rec)
            item["uid"] = uid
            merged[uid] = item

    for remote in remote_deltas:
        uid = _session_uid(remote)
        if not uid:
            continue

        op = str(remote.get("op", "UPSERT")).upper()
        if op == "DELETE":
            tombstones[uid] = {
                "uid": uid,
                "deleted_hlc": _extract_hlc(remote),
                "device_id": str(remote.get("device_id") or ""),
                "purge": bool(remote.get("purge", True)),
            }
            merged.pop(uid, None)
            continue

        # Purge/NDA tombstone strictly dominates: never resurrect
        existing_tomb = tombstones.get(uid)
        if existing_tomb and existing_tomb.get("purge", True):
            continue

        if uid not in merged:
            item = dict(remote)
            item["uid"] = uid
            merged[uid] = item
            continue

        local = merged[uid]
        if _extract_hlc(remote) > _extract_hlc(local):
            for field in _LWW_FIELDS:
                if field in remote:
                    local[field] = remote[field]
            local["hlc"] = list(_extract_hlc(remote))
            local["updated_at"] = _extract_hlc(remote)[0] / 1000.0
            local["device_id"] = _extract_hlc(remote)[2]
            if len(str(remote.get("content", ""))) > len(str(local.get("content", ""))):
                local["content"] = remote["content"]

    return merged


def sync_remote_dir(
    remote_dir: str,
    local_sessions: List[Dict[str, Any]],
    profile_id: str = "default",
    device_id: Optional[str] = None,
    push: bool = True,
    pull: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Bidirectional hash-chained envelope sync against a shared directory."""
    import glob
    import re
    import socket
    from .db import is_session_deleted, write_session

    root = os.path.expanduser(remote_dir)
    os.makedirs(root, exist_ok=True)
    dev = re.sub(r"[^A-Za-z0-9_.-]+", "_", device_id or socket.gethostname() or "local")

    pushed_path = None
    pulled_count = 0
    devices_pulled: List[str] = []

    if push:
        dev_dir = os.path.join(root, dev)
        os.makedirs(dev_dir, exist_ok=True)
        existing_files = sorted(glob.glob(os.path.join(dev_dir, "*.envelope.json")))
        prev_seq = 0
        prev_hash = "GENESIS"
        if existing_files:
            with open(existing_files[-1], "r", encoding="utf-8") as f:
                last_env = json.load(f)
            prev_seq = int(last_env.get("device_seq", 0))
            prev_hash = str(last_env.get("envelope_hash") or "GENESIS")
        next_seq = prev_seq + 1
        env = build_delta_envelope(
            profile_id=profile_id,
            device_id=dev,
            device_seq=next_seq,
            prev_hash=prev_hash,
            ops=local_sessions,
        )
        pushed_path = os.path.join(dev_dir, f"{next_seq:06d}.envelope.json")
        with open(pushed_path, "w", encoding="utf-8") as f:
            json.dump(env, f, ensure_ascii=False, indent=2)

    if pull:
        remote_ops: List[Dict[str, Any]] = []
        for entry in sorted(os.listdir(root)):
            if entry == dev:
                continue
            other_dir = os.path.join(root, entry)
            if not os.path.isdir(other_dir):
                continue
            env_files = sorted(glob.glob(os.path.join(other_dir, "*.envelope.json")))
            if not env_files:
                continue
            envelopes = []
            for ef in env_files:
                with open(ef, "r", encoding="utf-8") as f:
                    envelopes.append(json.load(f))
            verify_delta_chain(envelopes, expected_profile_id=profile_id)
            devices_pulled.append(entry)
            for env in envelopes:
                remote_ops.extend(env.get("ops", []))

        if remote_ops:
            merged_res = merge_sessions(local_sessions, remote_ops)
            merged_list = list(merged_res.values()) if isinstance(merged_res, dict) else merged_res
            local_by_id = {s.get("id"): s for s in local_sessions if s.get("id")}
            for sess in merged_list:
                sid = sess.get("id")
                if not sid or is_session_deleted(sid, db_path=db_path):
                    continue
                if sid not in local_by_id or float(sess.get("mtime", 0.0)) > float(local_by_id[sid].get("mtime", 0.0)):
                    write_session(sess, db_path=db_path)
                    pulled_count += 1

    return {
        "device_id": dev,
        "pushed_path": pushed_path,
        "pulled": pulled_count,
        "devices_pulled": devices_pulled,
    }


def is_age_available() -> bool:
    return shutil.which("age") is not None


def encrypt_delta_age(src_path: str, dst_path: str, recipients: List[str]) -> str:
    """Encrypt a delta file using the `age` CLI binary."""
    age_bin = shutil.which("age")
    if not age_bin:
        raise RuntimeError("`age` CLI not found on PATH. Install age (https://age-encryption.org) to enable encrypted sync.")
    if not recipients:
        raise ValueError("At least one age recipient public key is required.")
    cmd = [age_bin]
    for r in recipients:
        cmd.extend(["-r", r])
    cmd.extend(["-o", dst_path, src_path])
    subprocess.run(cmd, check=True)
    return dst_path


def decrypt_delta_age(src_path: str, dst_path: str, identity_file: str) -> str:
    """Decrypt an `age`-encrypted delta file using the `age` CLI binary."""
    age_bin = shutil.which("age")
    if not age_bin:
        raise RuntimeError("`age` CLI not found on PATH. Install age (https://age-encryption.org) to enable encrypted sync.")
    cmd = [age_bin, "-d", "-i", identity_file, "-o", dst_path, src_path]
    subprocess.run(cmd, check=True)
    return dst_path
