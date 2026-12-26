import base64
import datetime
import hashlib
import json
import os
import random
import threading
import time

from azure.core.exceptions import ResourceExistsError
from azure.storage.blob import BlobServiceClient
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

app = Flask(__name__)
app.url_map.strict_slashes = False
CORS(app)

PORT = int(os.environ.get("PORT", 7002))
AZURITE_CONN_STRING = os.environ.get(
    "AZURITE_CONN_STRING",
    "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
    "BlobEndpoint=http://azurite:10000/devstoreaccount1;",
)
BLOB_CONTAINER = os.environ.get("BLOB_CONTAINER", "cloudsync-backup-vault")

START_TIME = datetime.datetime.utcnow()
ROLE = "SECONDARY_STANDBY"
LAST_PROMOTED_AT = None
STATE_LOCK = threading.Lock()

# Prometheus Metrics
REQ_COUNTER = Counter("cloudsync_azure_requests_total", "Total HTTP requests to Azure node", ["endpoint", "status"])
PROMOTED_GAUGE = Gauge("cloudsync_azure_is_promoted", "1 if Azure standby is promoted to active else 0")
CPU_GAUGE = Gauge("cloudsync_azure_cpu_percent", "Azure VM CPU utilization percent")
LAG_GAUGE = Gauge("cloudsync_azure_replication_lag_ms", "Last observed replication lag in ms")
OBJ_COUNT_GAUGE = Gauge("cloudsync_azure_blob_objects", "Number of blobs in Azure Blob / Azurite container")

IN_MEMORY_BLOBS = {}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def get_container_client():
    svc = BlobServiceClient.from_connection_string(AZURITE_CONN_STRING, connection_timeout=2, read_timeout=3)
    return svc.get_container_client(BLOB_CONTAINER)


def ensure_azurite_ready():
    try:
        cc = get_container_client()
        try:
            cc.create_container()
        except ResourceExistsError:
            pass
        return True
    except Exception:
        return False


AZURITE_READY = ensure_azurite_ready()


def list_blobs_unified():
    global AZURITE_READY
    if not AZURITE_READY:
        AZURITE_READY = ensure_azurite_ready()
    if AZURITE_READY:
        try:
            cc = get_container_client()
            blobs = []
            for props in cc.list_blobs(include=["metadata"]):
                meta = props.metadata or {}
                digest = meta.get("sha256", "")
                if not digest:
                    data = cc.download_blob(props.name).readall()
                    digest = sha256_hex(data)
                blobs.append({
                    "name": props.name,
                    "key": props.name,
                    "size_bytes": props.size,
                    "etag": (props.etag or "").strip('"'),
                    "sha256": digest,
                    "synced_from": meta.get("origin", "s3://cloudsync-primary-vault"),
                    "replication_lag_ms": int(meta.get("lag_ms", 110)),
                    "last_replicated": props.last_modified.isoformat() if props.last_modified else datetime.datetime.utcnow().isoformat(),
                })
            blobs.sort(key=lambda b: b["last_replicated"], reverse=True)
            return blobs, "Azurite (Blob Emulator)"
        except Exception:
            AZURITE_READY = False

    blobs = [{k: v for k, v in rec.items() if k != "data"} for rec in IN_MEMORY_BLOBS.values()]
    blobs.sort(key=lambda b: b["last_replicated"], reverse=True)
    return blobs, "In-Memory Fallback"


def put_blob_unified(name: str, payload: bytes, origin: str = "azure-api", lag_ms: int = 0):
    global AZURITE_READY
    digest = sha256_hex(payload)
    now = datetime.datetime.utcnow().isoformat()
    if not AZURITE_READY:
        AZURITE_READY = ensure_azurite_ready()
    if AZURITE_READY:
        try:
            cc = get_container_client()
            cc.upload_blob(
                name=name,
                data=payload,
                overwrite=True,
                metadata={"sha256": digest, "origin": origin, "lag_ms": str(lag_ms)},
            )
            return {
                "name": name,
                "key": name,
                "size_bytes": len(payload),
                "etag": f"0x8DC{digest[:8].upper()}",
                "sha256": digest,
                "synced_from": origin,
                "replication_lag_ms": lag_ms,
                "last_replicated": now,
            }, "Azurite (Blob Emulator)"
        except Exception:
            AZURITE_READY = False

    IN_MEMORY_BLOBS[name] = {
        "name": name,
        "key": name,
        "data": payload,
        "size_bytes": len(payload),
        "etag": f"0x8DC{digest[:8].upper()}",
        "sha256": digest,
        "synced_from": origin,
        "replication_lag_ms": lag_ms,
        "last_replicated": now,
    }
    return {k: v for k, v in IN_MEMORY_BLOBS[name].items() if k != "data"}, "In-Memory Fallback"


def update_metrics():
    PROMOTED_GAUGE.set(1 if ROLE == "PROMOTED_ACTIVE" else 0)
    CPU_GAUGE.set(round(random.uniform(35.0, 65.0) if ROLE == "PROMOTED_ACTIVE" else random.uniform(4.0, 12.0), 2))
    LAG_GAUGE.set(random.randint(65, 190))
    blobs, _ = list_blobs_unified()
    OBJ_COUNT_GAUGE.set(len(blobs))


@app.route("/health", methods=["GET"])
def health():
    REQ_COUNTER.labels(endpoint="/health", status="200").inc()
    uptime = str(datetime.datetime.utcnow() - START_TIME).split(".")[0]
    with STATE_LOCK:
        role = ROLE
        promoted_at = LAST_PROMOTED_AT
    return jsonify({
        "status": "HEALTHY",
        "provider": "Microsoft Azure",
        "vm_name": "vm-cloudsync-azure-standby",
        "vm_size": "Standard_B2s",
        "region": "East US 2",
        "role": role,
        "is_active_serving": (role == "PROMOTED_ACTIVE"),
        "last_promoted_at": promoted_at,
        "uptime": uptime,
        "cpu_percentage": round(random.uniform(4.0, 12.0) if role == "SECONDARY_STANDBY" else random.uniform(35.0, 65.0), 1),
        "timestamp": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/storage/objects", methods=["GET", "POST"])
def storage_objects():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        name = data.get("name") or data.get("key") or f"failover_blob_{int(time.time())}.json"
        if "content_base64" in data:
            payload = base64.b64decode(data["content_base64"])
        elif "payload" in data:
            payload = json.dumps(data["payload"], sort_keys=True).encode("utf-8")
        else:
            payload = json.dumps({
                "name": name,
                "source": "azure-failover-write",
                "timestamp": datetime.datetime.utcnow().isoformat(),
                "nonce": random.randint(100000, 999999),
            }, sort_keys=True).encode("utf-8")
        blob, backend = put_blob_unified(
            name,
            payload,
            origin=data.get("origin", "azure-failover-write"),
            lag_ms=int(data.get("lag_ms", 0)),
        )
        REQ_COUNTER.labels(endpoint="/api/storage/objects", status="201").inc()
        return jsonify({
            "message": "Blob written to Azure Storage",
            "blob": blob,
            "container": BLOB_CONTAINER,
            "storage_backend": backend,
        }), 201

    blobs, backend = list_blobs_unified()
    OBJ_COUNT_GAUGE.set(len(blobs))
    REQ_COUNTER.labels(endpoint="/api/storage/objects", status="200").inc()
    return jsonify({
        "storage_account": "cloudsyncvaultbackup",
        "container": BLOB_CONTAINER,
        "region": "East US 2",
        "storage_backend": backend,
        "objects": blobs,
        "total_count": len(blobs),
        "total_size_mb": round(sum(b["size_bytes"] for b in blobs) / (1024 * 1024), 3),
    }), 200


@app.route("/api/storage/objects/<path:name>", methods=["GET"])
def get_single_blob(name):
    global AZURITE_READY
    if AZURITE_READY:
        try:
            cc = get_container_client()
            bc = cc.get_blob_client(name)
            props = bc.get_blob_properties()
            data = bc.download_blob().readall()
            return jsonify({
                "name": name,
                "size_bytes": len(data),
                "sha256": (props.metadata or {}).get("sha256") or sha256_hex(data),
                "content_base64": base64.b64encode(data).decode("ascii"),
            }), 200
        except Exception:
            pass
    if name in IN_MEMORY_BLOBS:
        rec = IN_MEMORY_BLOBS[name]
        return jsonify({
            "name": name,
            "size_bytes": rec["size_bytes"],
            "sha256": rec["sha256"],
            "content_base64": base64.b64encode(rec["data"]).decode("ascii"),
        }), 200
    return jsonify({"error": "Blob not found"}), 404


@app.route("/api/metrics/azure_monitor", methods=["GET"])
def azure_monitor_metrics():
    with STATE_LOCK:
        role = ROLE
    cpu = round(random.uniform(5.1, 14.2) if role == "SECONDARY_STANDBY" else random.uniform(45.0, 72.0), 2)
    lag = random.randint(65, 190)
    CPU_GAUGE.set(cpu)
    LAG_GAUGE.set(lag)
    PROMOTED_GAUGE.set(1 if role == "PROMOTED_ACTIVE" else 0)
    return jsonify({
        "resource_group": "rg-cloudsync-production",
        "resource_id": "/subscriptions/sub-id/resourceGroups/rg-cloudsync-production/providers/Microsoft.Compute/virtualMachines/vm-cloudsync-azure-standby",
        "metrics": {
            "Percentage_CPU": cpu,
            "NetworkIn_Bytes": random.randint(45000, 180000),
            "NetworkOut_Bytes": random.randint(25000, 120000),
            "DiskReadBytesSec": random.randint(1024, 8192),
            "ReplicationLag_ms": lag,
        },
        "alert_status": "MONITORING_WARM_STANDBY" if role == "SECONDARY_STANDBY" else "ALERT_ACTIVE_PROMOTED",
        "last_sync": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/failover/promote", methods=["POST"])
def promote_to_primary():
    global ROLE, LAST_PROMOTED_AT
    with STATE_LOCK:
        ROLE = "PROMOTED_ACTIVE"
        LAST_PROMOTED_AT = datetime.datetime.utcnow().isoformat()
    PROMOTED_GAUGE.set(1)
    return jsonify({
        "status": "SUCCESS",
        "role": ROLE,
        "promoted_at": LAST_PROMOTED_AT,
        "message": "Azure VM promoted to PROMOTED_ACTIVE node.",
    }), 200


@app.route("/api/failover/demote", methods=["POST"])
def demote_to_standby():
    global ROLE
    with STATE_LOCK:
        ROLE = "SECONDARY_STANDBY"
    PROMOTED_GAUGE.set(0)
    return jsonify({
        "status": "SUCCESS",
        "role": ROLE,
        "message": "Azure VM returned to SECONDARY_STANDBY warm mode.",
    }), 200


@app.route("/metrics", methods=["GET"])
def prometheus_metrics():
    update_metrics()
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
