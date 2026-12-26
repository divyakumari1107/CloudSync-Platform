import datetime
import json
import os
import random
import threading
import time

import requests
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

app = Flask(__name__)
app.url_map.strict_slashes = False
CORS(app)

PORT = int(os.environ.get("PORT", 7003))
AWS_NODE_URL = os.environ.get("AWS_NODE_URL", "http://aws_node:7001")
AZURE_NODE_URL = os.environ.get("AZURE_NODE_URL", "http://azure_node:7002")
SYNC_INTERVAL_SECONDS = int(os.environ.get("SYNC_INTERVAL_SECONDS", 15))

SYNC_LOCK = threading.Lock()
SYNC_LOGS = []
LAST_RPO_LAG_MS = 0
CHECKSUM_MISMATCHES = 0

# Prometheus Metrics
SYNC_RUNS = Counter("cloudsync_sync_runs_total", "Total cross-cloud sync cycles", ["direction", "status"])
SYNC_BYTES = Counter("cloudsync_sync_bytes_transferred_total", "Total bytes replicated across clouds")
RPO_LAG_GAUGE = Gauge("cloudsync_sync_rpo_lag_ms", "Measured cross-cloud replication lag in ms")
MISMATCH_GAUGE = Gauge("cloudsync_sync_checksum_mismatches", "Current SHA-256 checksum mismatches between S3 and Blob")


def perform_sync(direction="aws_to_azure"):
    """Real SHA-256 verified object replication between aws_node (MinIO) and azure_node (Azurite)."""
    global LAST_RPO_LAG_MS, CHECKSUM_MISMATCHES
    t0 = time.time()
    src_url = AWS_NODE_URL if direction == "aws_to_azure" else AZURE_NODE_URL
    dst_url = AZURE_NODE_URL if direction == "aws_to_azure" else AWS_NODE_URL

    try:
        src_list_resp = requests.get(f"{src_url}/api/storage/objects", timeout=4)
        dst_list_resp = requests.get(f"{dst_url}/api/storage/objects", timeout=4)
        if src_list_resp.status_code != 200 or dst_list_resp.status_code != 200:
            SYNC_RUNS.labels(direction=direction, status="error").inc()
            return {"status": "ERROR", "message": "Source or destination storage endpoint unavailable"}

        src_objs = src_list_resp.json().get("objects", [])
        dst_objs = dst_list_resp.json().get("objects", [])
        dst_map = {(o.get("key") or o.get("name")): o for o in dst_objs}

        replicated = []
        bytes_copied = 0
        mismatches = 0

        for obj in src_objs:
            key = obj.get("key") or obj.get("name")
            src_hash = obj.get("sha256", "")
            dst_obj = dst_map.get(key)
            if dst_obj and dst_obj.get("sha256") == src_hash and src_hash:
                continue

            # Fetch full object bytes and replicate with SHA-256 check
            get_resp = requests.get(f"{src_url}/api/storage/objects/{key}", timeout=5)
            if get_resp.status_code != 200:
                mismatches += 1
                continue
            full = get_resp.json()
            post_body = {
                "key": key,
                "name": key,
                "content_base64": full["content_base64"],
                "origin": "sync-daemon-s3-to-blob" if direction == "aws_to_azure" else "failback-blob-to-s3",
                "lag_ms": max(1, int((time.time() - t0) * 1000)),
            }
            put_resp = requests.post(f"{dst_url}/api/storage/objects", json=post_body, timeout=5)
            if put_resp.status_code in (200, 201):
                dst_saved = put_resp.json().get("object") or put_resp.json().get("blob") or {}
                verified = (dst_saved.get("sha256") == full.get("sha256"))
                if not verified:
                    mismatches += 1
                bytes_copied += full.get("size_bytes", 0)
                replicated.append({
                    "key": key,
                    "size_bytes": full.get("size_bytes", 0),
                    "sha256": full.get("sha256", ""),
                    "checksum_verified": verified,
                })
            else:
                mismatches += 1

        elapsed_ms = max(1, int((time.time() - t0) * 1000))
        with SYNC_LOCK:
            LAST_RPO_LAG_MS = elapsed_ms
            CHECKSUM_MISMATCHES = mismatches
            entry = {
                "sync_id": f"sync-{random.randint(1000, 9999)}",
                "direction": direction,
                "source": "s3://cloudsync-primary-vault" if direction == "aws_to_azure" else "azure://cloudsync-backup-vault",
                "target": "azure://cloudsync-backup-vault" if direction == "aws_to_azure" else "s3://cloudsync-primary-vault",
                "objects_replicated": len(replicated),
                "replicated_keys": [r["key"] for r in replicated],
                "bytes_transferred": bytes_copied,
                "duration_seconds": round(elapsed_ms / 1000.0, 3),
                "rpo_lag_ms": elapsed_ms,
                "checksum_verified": (mismatches == 0),
                "mismatches": mismatches,
                "status": "COMPLETED" if mismatches == 0 else "DEGRADED",
                "timestamp": datetime.datetime.utcnow().isoformat(),
            }
            SYNC_LOGS.insert(0, entry)
            del SYNC_LOGS[50:]

        RPO_LAG_GAUGE.set(elapsed_ms)
        MISMATCH_GAUGE.set(mismatches)
        SYNC_BYTES.inc(bytes_copied)
        SYNC_RUNS.labels(direction=direction, status="ok" if mismatches == 0 else "mismatch").inc()
        return entry
    except Exception as exc:
        SYNC_RUNS.labels(direction=direction, status="error").inc()
        return {"status": "ERROR", "message": str(exc)}


def background_sync_loop():
    time.sleep(3)
    while True:
        perform_sync("aws_to_azure")
        time.sleep(SYNC_INTERVAL_SECONDS)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "HEALTHY",
        "service": "cloudsync-replication-daemon",
        "engine": "SHA-256 Verified MinIO <-> Azurite Sync Engine",
        "sync_interval_seconds": SYNC_INTERVAL_SECONDS,
        "last_rpo_lag_ms": LAST_RPO_LAG_MS,
        "checksum_mismatches": CHECKSUM_MISMATCHES,
        "timestamp": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/sync/status", methods=["GET"])
def sync_status():
    with SYNC_LOCK:
        logs = list(SYNC_LOGS[:15])
        lag = LAST_RPO_LAG_MS
        mm = CHECKSUM_MISMATCHES
    return jsonify({
        "status": "ACTIVE_SYNCHRONIZED" if mm == 0 else "CHECKSUM_MISMATCH",
        "rpo_seconds": "< 1s" if lag < 1000 else f"{round(lag/1000, 2)}s",
        "rpo_lag_ms": lag,
        "rto_target_seconds": "< 30s",
        "checksum_mismatches": mm,
        "sync_interval_seconds": SYNC_INTERVAL_SECONDS,
        "last_sync": logs[0]["timestamp"] if logs else None,
        "total_sync_runs": len(SYNC_LOGS),
        "history": logs,
    }), 200


@app.route("/api/sync/trigger", methods=["POST"])
def trigger_sync():
    data = request.get_json(silent=True) or {}
    new_filename = data.get("key") or f"transaction_audit_log_{datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')}.json"
    payload = {
        "event": "cloudsync_replicated_write",
        "filename": new_filename,
        "timestamp": datetime.datetime.utcnow().isoformat(),
        "batch_id": random.randint(10000, 99999),
        "records": [random.randint(1, 9999) for _ in range(25)],
    }

    try:
        up_resp = requests.post(f"{AWS_NODE_URL}/api/storage/objects", json={"key": new_filename, "payload": payload}, timeout=4)
        if up_resp.status_code not in (200, 201):
            return jsonify({"error": "Failed to upload object to AWS primary vault"}), 502
    except Exception as exc:
        return jsonify({"error": f"AWS node unreachable: {exc}"}), 502

    entry = perform_sync("aws_to_azure")
    return jsonify({
        "message": "Object written to AWS S3/MinIO and replicated to Azure Blob/Azurite with SHA-256 verification",
        "sync_event": entry,
    }), 201


@app.route("/api/sync/reverse", methods=["POST"])
def reverse_sync():
    """Reverse delta sync (Azure Blob -> AWS S3) executed prior to safe failback."""
    entry = perform_sync("azure_to_aws")
    return jsonify({
        "message": f"Reverse failback delta sync completed ({entry.get('objects_replicated', 0)} objects copied Azure -> AWS)",
        "sync_event": entry,
    }), 200 if entry.get("status") != "ERROR" else 502


@app.route("/metrics", methods=["GET"])
def prometheus_metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    t = threading.Thread(target=background_sync_loop, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=PORT)
