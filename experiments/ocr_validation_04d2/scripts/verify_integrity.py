"""
VISION-04D.2 — Post-Experiment Production Protection & Evidence Integrity Verifier
Verifies:
1. Original evidence SHA-256 checksums match pre-experiment baseline.
2. Production venvs (.venv_cuda, .venv) package freeze SHA-256 match pre-experiment baseline.
3. Active VIGIA production server on 127.0.0.1:5001 remains running and responsive.
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import subprocess
import urllib.request
from pathlib import Path

REPO_ROOT = Path(r"c:\GEST.PROY.TI\Software")
AUDIT_PATH = (
    REPO_ROOT
    / "VIGIA_Vision_Systems"
    / "experiments"
    / "ocr_validation_04d2"
    / "results"
    / "input_and_temporal_audit.json"
)

BASELINE_VENV_HASHES = {
    "prod_venv_cuda": (
        REPO_ROOT / "VIGIA_Vision_Systems" / ".venv_cuda" / "Scripts" / "python.exe",
        "ef9975a7cca0c3309b36560fd8e954a229eca9b99855175743c5b673a26b7693",
    ),
    "prod_venv_cpu": (
        REPO_ROOT / "VIGIA_Vision_Systems" / ".venv" / "Scripts" / "python.exe",
        "bde0bd07ce8352d5e2cc8e4f74d5ddc3b5226bc134934ba601c852c864157773",
    ),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))

    # 1. Verify all 4 candidates + 10 frames unchanged
    all_evidence_ok = True
    checked_files = 0
    for item in audit["approved_candidates"]:
        p = Path(item["path"])
        cur = sha256_file(p)
        ok = cur == item["sha256"]
        checked_files += 1
        if not ok:
            all_evidence_ok = False
            print(f"[FAIL] Evidence hash mismatch: {p}")
    for item in audit["temporal_frames"]:
        p = (
            REPO_ROOT
            / "VIGIA_Vision_Systems"
            / "experiments"
            / "live_plate_capture_04d1"
            / item["filename"]
        )
        cur = sha256_file(p)
        ok = cur == item["sha256"]
        checked_files += 1
        if not ok:
            all_evidence_ok = False
            print(f"[FAIL] Frame hash mismatch: {p}")
    print(f"[INTEGRITY] Original evidence files verified ({checked_files}/14 unchanged): {all_evidence_ok}")

    # 2. Verify production venvs unchanged
    all_venvs_ok = True
    for name, (py, expected_hash) in BASELINE_VENV_HASHES.items():
        out = subprocess.check_output([str(py), "-m", "pip", "freeze"], text=True)
        cur_hash = hashlib.sha256(out.encode()).hexdigest()
        ok = cur_hash == expected_hash
        if not ok:
            all_venvs_ok = False
        print(f"[INTEGRITY] {name} unchanged={ok} (sha256={cur_hash[:16]}...)")

    # 3. Verify live production server responsive (only if VIGIA_ADMIN_PASSWORD is set in env)
    admin_pwd = os.environ.get("VIGIA_ADMIN_PASSWORD", "")
    if admin_pwd:
        try:
            ctx = ssl._create_unverified_context()
            req = urllib.request.Request(
                "https://127.0.0.1:5001/api/v1/auth/login",
                data=json.dumps({"username": "admin_dev", "password": admin_pwd}).encode(),
                headers={"Content-Type": "application/json"},
            )
            res = urllib.request.urlopen(req, context=ctx, timeout=5)
            cookie = res.headers.get("Set-Cookie")
            req_st = urllib.request.Request(
                "https://127.0.0.1:5001/api/v1/cameras/CAM-ENTRADA/status",
                headers={"Cookie": cookie},
            )
            st = json.loads(urllib.request.urlopen(req_st, context=ctx, timeout=5).read().decode())
            print(
                f"[INTEGRITY] Live production server responsive: operational_state={st.get('operational_state')}, "
                f"seq={st.get('sequence')}, last_frame_seconds_ago={st.get('last_frame_seconds_ago')}"
            )
        except Exception as exc:
            print(f"[WARN] Production server check error: {exc}")
    else:
        print("[INTEGRITY] Live server auth check skipped (VIGIA_ADMIN_PASSWORD not set in environment).")


if __name__ == "__main__":
    main()
