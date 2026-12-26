import datetime
import hashlib
import json
import os
import random
import threading
import time

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

app = Flask(__name__)
app.url_map.strict_slashes = False
CORS(app)

PORT = int(os.environ.get("PORT", 7001))
MINIO_ENDPOINT = os.environ.get("MINIO_ENDPOINT", "http://minio:9000")
MINIO_ACCESS_KEY = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
S3_BUCKET = os.environ.get("S3_BUCKET", "cloudsync-primary-vault")

START_TIME = datetime.datetime.utcnow()
IS_HEALTHY = True
INJECTED_LATENCY_MS = 0
ERROR_RATE_PCT = 0
STATE_LOCK = threading.Lock()

# Prometheus Metrics
REQ_COUNTER = Counter("cloudsync_aws_requests_total", "Total HTTP requests to AWS node", ["endpoint", "status"])
HEALTH_GAUGE = Gauge("cloudsync_aws_status_check_failed", "1 if AWS EC2 StatusCheckFailed else 0")
CPU_GAUGE = Gauge("cloudsync_aws_cpu_percent", "AWS EC2 CPU utilization percent")
LATENCY_GAUGE = Gauge("cloudsync_aws_latency_ms", "AWS EC2 average latency in ms")
ERROR_RATE_GAUGE = Gauge("cloudsync_aws_error_rate_pct", "Injected chaos error rate percent")
OBJ_COUNT_GAUGE = Gauge("cloudsync_aws_s3_objects", "Number of objects in AWS S3 / MinIO vault")

# Seed payloads for initial demo objects
SEED_OBJECTS = {
    "customer_database_dump_20261120.sql.gz": b"-- CloudSync Customer DB Snapshot v1 -- " + (b"ROW|" * 512),
    "product_catalog_index.parquet": b"PAR1-CLOUDSYNC-CATALOG-INDEX-" + (b"ITEM|" * 384),
    "auth_identity_tokens_backup.enc": b"ENC-AES256-IDENTITY-VAULT-" + (b"TOK|" * 256),
}

IN_MEMORY_OBJECTS = {}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def seed_in_memory():
    now = datetime.datetime.utcnow().isoformat()
    for key, payload in SEED_OBJECTS.items():
        IN_MEMORY_OBJECTS[key] = {
            "key": key,
            "data": payload,
            "size_bytes": len(payload),
            "sha256": sha256_hex(payload),
            "last_modified": now,
            "storage_tier": "STANDARD",
        }


seed_in_memory()


def get_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=MINIO_ENDPOINT,
        aws_access_key_id=MINIO_ACCESS_KEY,
        aws_secret_access_key=MINIO_SECRET_KEY,
        region_name="us-east-1",
        config=Config(signature_version="s3v4", connect_timeout=2, read_timeout=3, retries={"max_attempts": 1}),
    )


def ensure_minio_seeded():
    try:
        s3 = get_s3_client()
        existing = [b["Name"] for b in s3.list_buckets().get("Buckets", [])]
        if S3_BUCKET not in existing:
            s3.create_bucket(Bucket=S3_BUCKET)
        listed = s3.list_objects_v2(Bucket=S3_BUCKET)
        if listed.get("KeyCount", 0) == 0:
            for key, payload in SEED_OBJECTS.items():
                s3.put_object(
                    Bucket=S3_BUCKET,
                    Key=key,
                    Body=payload,
                    Metadata={"sha256": sha256_hex(payload), "origin": "aws-seed"},
                )
        return True
    except Exception:
        return False


MINIO_READY = ensure_minio_seeded()


def list_objects_unified():
    global MINIO_READY
    if not MINIO_READY:
        MINIO_READY = ensure_minio_seeded()
    if MINIO_READY:
        try:
            s3 = get_s3_client()
            resp = s3.list_objects_v2(Bucket=S3_BUCKET)
            objects = []
            for item in resp.get("Contents", []):
                key = item["Key"]
                head = s3.head_object(Bucket=S3_BUCKET, Key=key)
                digest = head.get("Metadata", {}).get("sha256", "")
                if not digest:
                    body = s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
                    digest = sha256_hex(body)
                objects.append({
                    "key": key,
                    "size_bytes": item["Size"],
                    "etag": item.get("ETag", "").strip('"'),
                    "sha256": digest,
                    "last_modified": item["LastModified"].isoformat(),
                    "storage_tier": item.get("StorageClass", "STANDARD"),
                })
            objects.sort(key=lambda o: o["last_modified"], reverse=True)
            return objects, "MinIO (S3-Compatible)"
        except (BotoCoreError, ClientError, Exception):
            MINIO_READY = False

    objs = [
        {k: v for k, v in rec.items() if k != "data"}
        for rec in IN_MEMORY_OBJECTS.values()
    ]
    objs.sort(key=lambda o: o["last_modified"], reverse=True)
    return objs, "In-Memory Fallback"


def put_object_unified(key: str, payload: bytes, origin: str = "aws-api"):
    global MINIO_READY
    digest = sha256_hex(payload)
    now = datetime.datetime.utcnow().isoformat()
    if not MINIO_READY:
        MINIO_READY = ensure_minio_seeded()
    if MINIO_READY:
        try:
            s3 = get_s3_client()
            s3.put_object(
                Bucket=S3_BUCKET,
                Key=key,
                Body=payload,
                Metadata={"sha256": digest, "origin": origin},
            )
            return {
                "key": key,
                "size_bytes": len(payload),
                "etag": digest[:12],
                "sha256": digest,
                "last_modified": now,
                "storage_tier": "STANDARD",
            }, "MinIO (S3-Compatible)"
        except (BotoCoreError, ClientError, Exception):
            MINIO_READY = False

    IN_MEMORY_OBJECTS[key] = {
        "key": key,
        "data": payload,
        "size_bytes": len(payload),
        "sha256": digest,
        "last_modified": now,
        "storage_tier": "STANDARD",
    }
    return {k: v for k, v in IN_MEMORY_OBJECTS[key].items() if k != "data"}, "In-Memory Fallback"


def update_metrics():
    if not IS_HEALTHY:
        HEALTH_GAUGE.set(1)
        CPU_GAUGE.set(0.0)
        LATENCY_GAUGE.set(999.0)
    else:
        HEALTH_GAUGE.set(0)
        cpu = round(random.uniform(72.0, 91.0) if INJECTED_LATENCY_MS > 0 else random.uniform(15.2, 35.8), 2)
        lat = float(INJECTED_LATENCY_MS) if INJECTED_LATENCY_MS > 0 else round(random.uniform(12.4, 18.2), 2)
        CPU_GAUGE.set(cpu)
        LATENCY_GAUGE.set(lat)
    ERROR_RATE_GAUGE.set(ERROR_RATE_PCT)
    objs, _ = list_objects_unified()
    OBJ_COUNT_GAUGE.set(len(objs))


@app.route("/health", methods=["GET"])
def health():
    with STATE_LOCK:
        healthy = IS_HEALTHY
        latency_ms = INJECTED_LATENCY_MS
        err_rate = ERROR_RATE_PCT

    if latency_ms > 0:
        time.sleep(latency_ms / 1000.0)

    if not healthy or (err_rate > 0 and random.randint(1, 100) <= err_rate):
        REQ_COUNTER.labels(endpoint="/health", status="503").inc()
        HEALTH_GAUGE.set(1)
        return jsonify({
            "status": "UNHEALTHY",
            "provider": "AWS",
            "region": "us-east-1",
            "role": "PRIMARY (OUTAGE SIMULATED)",
            "message": "AWS Region degraded / EC2 StatusCheckFailed. Failover to Azure Standby required.",
        }), 503

    REQ_COUNTER.labels(endpoint="/health", status="200").inc()
    HEALTH_GAUGE.set(0)
    uptime = str(datetime.datetime.utcnow() - START_TIME).split(".")[0]
    return jsonify({
        "status": "HEALTHY",
        "provider": "AWS",
        "instance_id": "i-094bf32e8d1a12001",
        "instance_type": "t3.medium",
        "region": "us-east-1",
        "availability_zone": "us-east-1a",
        "role": "PRIMARY_ACTIVE",
        "uptime": uptime,
        "latency_injected_ms": latency_ms,
        "error_rate_pct": err_rate,
        "load_percentage": round(random.uniform(22.0, 48.0), 1),
        "active_traffic_percentage": 100,
        "timestamp": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/storage/objects", methods=["GET", "POST"])
def storage_objects():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        key = data.get("key") or f"object_snapshot_{int(time.time())}.json"
        if "content_base64" in data:
            import base64
            payload = base64.b64decode(data["content_base64"])
        elif "payload" in data:
            payload = json.dumps(data["payload"], sort_keys=True).encode("utf-8")
        else:
            payload = json.dumps({
                "key": key,
                "source": "aws-s3",
                "timestamp": datetime.datetime.utcnow().isoformat(),
                "nonce": random.randint(100000, 999999),
            }, sort_keys=True).encode("utf-8")
        obj, backend = put_object_unified(key, payload, origin=data.get("origin", "aws-api"))
        REQ_COUNTER.labels(endpoint="/api/storage/objects", status="201").inc()
        return jsonify({
            "message": "Object uploaded to S3 vault successfully",
            "object": obj,
            "bucket": S3_BUCKET,
            "storage_backend": backend,
        }), 201

    objects, backend = list_objects_unified()
    OBJ_COUNT_GAUGE.set(len(objects))
    REQ_COUNTER.labels(endpoint="/api/storage/objects", status="200").inc()
    return jsonify({
        "bucket": S3_BUCKET,
        "region": "us-east-1",
        "storage_backend": backend,
        "objects": objects,
        "total_count": len(objects),
        "total_size_mb": round(sum(o["size_bytes"] for o in objects) / (1024 * 1024), 3),
    }), 200


@app.route("/api/storage/objects/<path:key>", methods=["GET"])
def get_single_object(key):
    global MINIO_READY
    if MINIO_READY:
        try:
            s3 = get_s3_client()
            resp = s3.get_object(Bucket=S3_BUCKET, Key=key)
            body = resp["Body"].read()
            import base64
            return jsonify({
                "key": key,
                "size_bytes": len(body),
                "sha256": resp.get("Metadata", {}).get("sha256") or sha256_hex(body),
                "content_base64": base64.b64encode(body).decode("ascii"),
            }), 200
        except Exception:
            pass
    if key in IN_MEMORY_OBJECTS:
        import base64
        rec = IN_MEMORY_OBJECTS[key]
        return jsonify({
            "key": key,
            "size_bytes": rec["size_bytes"],
            "sha256": rec["sha256"],
            "content_base64": base64.b64encode(rec["data"]).decode("ascii"),
        }), 200
    return jsonify({"error": "Object not found"}), 404


@app.route("/api/metrics/cloudwatch", methods=["GET"])
def cloudwatch_metrics():
    with STATE_LOCK:
        healthy = IS_HEALTHY
        lat_ms = INJECTED_LATENCY_MS
        err_rate = ERROR_RATE_PCT

    cpu = 0.0 if not healthy else round(random.uniform(72.0, 91.0) if lat_ms > 0 else random.uniform(15.2, 35.8), 2)
    avg_lat = 999.0 if not healthy else (float(lat_ms) if lat_ms > 0 else round(random.uniform(12.4, 18.2), 2))
    CPU_GAUGE.set(cpu)
    LATENCY_GAUGE.set(avg_lat)
    HEALTH_GAUGE.set(0 if healthy else 1)

    return jsonify({
        "namespace": "AWS/EC2",
        "instance_id": "i-094bf32e8d1a12001",
        "latency_injected": lat_ms > 0,
        "metrics": {
            "StatusCheckFailed": 0 if healthy else 1,
            "CPUUtilization": cpu,
            "NetworkIn_KBps": 0.0 if not healthy else round(random.uniform(120.5, 450.2), 1),
            "NetworkOut_KBps": 0.0 if not healthy else round(random.uniform(320.1, 890.4), 1),
            "AverageLatency_ms": avg_lat,
            "ErrorRate_pct": err_rate,
        },
        "alarm_state": "OK" if (healthy and lat_ms == 0 and err_rate == 0) else "ALARM",
        "alarm_name": "cloudsync-aws-primary-unhealthy",
        "last_updated": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/chaos/outage", methods=["POST"])
def toggle_outage():
    global IS_HEALTHY
    data = request.get_json(silent=True) or {}
    with STATE_LOCK:
        if "healthy" in data:
            IS_HEALTHY = bool(data["healthy"])
        else:
            IS_HEALTHY = not IS_HEALTHY
        healthy = IS_HEALTHY
    HEALTH_GAUGE.set(0 if healthy else 1)
    state = "HEALTHY_RESTORED" if healthy else "OUTAGE_SIMULATED"
    return jsonify({
        "action": state,
        "is_healthy": healthy,
        "message": f"AWS region simulated health state changed to: {state}",
    }), 200


@app.route("/api/chaos/latency", methods=["POST"])
def set_latency():
    global INJECTED_LATENCY_MS
    data = request.get_json(silent=True) or {}
    ms = max(0, min(10000, int(data.get("latency_ms", 0))))
    with STATE_LOCK:
        INJECTED_LATENCY_MS = ms
    LATENCY_GAUGE.set(float(ms) if ms > 0 else 15.0)
    return jsonify({
        "latency_ms": ms,
        "message": f"AWS latency injection set to {ms}ms" if ms > 0 else "AWS latency injection cleared",
    }), 200


@app.route("/api/chaos/error-rate", methods=["POST"])
def set_error_rate():
    global ERROR_RATE_PCT
    data = request.get_json(silent=True) or {}
    pct = max(0, min(100, int(data.get("error_rate_pct", 0))))
    with STATE_LOCK:
        ERROR_RATE_PCT = pct
    ERROR_RATE_GAUGE.set(pct)
    return jsonify({
        "error_rate_pct": pct,
        "message": f"AWS chaos error rate set to {pct}%",
    }), 200


@app.route("/metrics", methods=["GET"])
def prometheus_metrics():
    update_metrics()
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
