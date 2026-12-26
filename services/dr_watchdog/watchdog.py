import datetime
import os
import threading
import time

import requests
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

app = Flask(__name__)
app.url_map.strict_slashes = False
CORS(app)

PORT = int(os.environ.get("PORT", 7004))
AWS_NODE_URL = os.environ.get("AWS_NODE_URL", "http://aws_node:7001")
AZURE_NODE_URL = os.environ.get("AZURE_NODE_URL", "http://azure_node:7002")
SYNC_DAEMON_URL = os.environ.get("SYNC_DAEMON_URL", "http://sync_daemon:7003")
INGRESS_URL = os.environ.get("INGRESS_URL", "http://ingress:80")
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", 3))
FAILURE_THRESHOLD = int(os.environ.get("FAILURE_THRESHOLD", 2))
RECOVERY_THRESHOLD = int(os.environ.get("RECOVERY_THRESHOLD", 2))

STATE_LOCK = threading.Lock()
FAILURE_STREAK = 0
RECOVERY_STREAK = 0
OUTAGE_DETECTED_AT = None
AUTO_PROMOTIONS = 0
LAST_RTO_MS = None
INCIDENTS = []
GAMEDAY_REPORTS = []
ALERTS_RECEIVED = []
GAMEDAY_RUNNING = False

# Prometheus Metrics
AUTO_PROMO_COUNTER = Counter("cloudsync_watchdog_auto_promotions_total", "Total automated Azure promotions")
FAILBACK_COUNTER = Counter("cloudsync_watchdog_failbacks_total", "Total safe failbacks completed")
LAST_RTO_GAUGE = Gauge("cloudsync_watchdog_last_rto_ms", "Most recent measured RTO in milliseconds")
ALERTS_COUNTER = Counter("cloudsync_watchdog_alerts_received_total", "Total Alertmanager webhooks received", ["alertname"])


def record_incident(event_type, details):
    with STATE_LOCK:
        INCIDENTS.insert(0, {
            "type": event_type,
            "details": details,
            "timestamp": datetime.datetime.utcnow().isoformat(),
        })
        del INCIDENTS[40:]


def execute_safe_failback(trigger="manual"):
    try:
        # 1. Confirm AWS is healthy
        aws_r = requests.get(f"{AWS_NODE_URL}/health", timeout=3)
        if aws_r.status_code != 200:
            return {"status": "BLOCKED", "message": "AWS primary is still unhealthy; failback aborted."}, 409

        # 2. Reverse delta sync Azure Blob -> AWS S3
        rev_r = requests.post(f"{SYNC_DAEMON_URL}/api/sync/reverse", timeout=10)
        rev_data = rev_r.json() if rev_r.status_code == 200 else {}
        replicated = (rev_data.get("sync_event") or {}).get("objects_replicated", 0)
        verified = (rev_data.get("sync_event") or {}).get("checksum_verified", False)
        if not verified and rev_r.status_code == 200:
            return {"status": "BLOCKED", "message": "Checksum verification failed during reverse sync; staying on Azure."}, 500

        # 3. Demote Azure back to warm standby
        dem_r = requests.post(f"{AZURE_NODE_URL}/api/failover/demote", timeout=4)
        if dem_r.status_code != 200:
            return {"status": "ERROR", "message": "Failed to demote Azure node."}, 502

        FAILBACK_COUNTER.inc()
        record_incident("SAFE_FAILBACK", f"Trigger={trigger}; reverse_synced={replicated}; checksum_verified={verified}")
        return {
            "status": "COMPLETED",
            "reverse_synced": replicated,
            "checksum_verified": verified,
            "message": f"Safe failback complete! Reverse-synced {replicated} delta object(s) to AWS before demoting Azure.",
        }, 200
    except Exception as exc:
        return {"status": "ERROR", "message": str(exc)}, 502


def watchdog_loop():
    global FAILURE_STREAK, RECOVERY_STREAK, OUTAGE_DETECTED_AT, AUTO_PROMOTIONS, LAST_RTO_MS
    time.sleep(5)
    while True:
        time.sleep(POLL_INTERVAL_SECONDS)
        if GAMEDAY_RUNNING:
            continue

        aws_ok = False
        try:
            r = requests.get(f"{AWS_NODE_URL}/health", timeout=2.2)
            aws_ok = (r.status_code == 200)
        except Exception:
            aws_ok = False

        az_role = "SECONDARY_STANDBY"
        try:
            az_r = requests.get(f"{AZURE_NODE_URL}/health", timeout=2.5)
            if az_r.status_code == 200:
                az_role = az_r.json().get("role", "SECONDARY_STANDBY")
        except Exception:
            continue

        if not aws_ok:
            with STATE_LOCK:
                if FAILURE_STREAK == 0:
                    OUTAGE_DETECTED_AT = time.time()
                FAILURE_STREAK += 1
                RECOVERY_STREAK = 0
                streak = FAILURE_STREAK

            if streak >= FAILURE_THRESHOLD and az_role != "PROMOTED_ACTIVE":
                try:
                    prom = requests.post(f"{AZURE_NODE_URL}/api/failover/promote", timeout=4)
                    if prom.status_code == 200:
                        with STATE_LOCK:
                            rto_ms = max(1, int((time.time() - (OUTAGE_DETECTED_AT or time.time())) * 1000))
                            LAST_RTO_MS = rto_ms
                            AUTO_PROMOTIONS += 1
                        AUTO_PROMO_COUNTER.inc()
                        LAST_RTO_GAUGE.set(rto_ms)
                        record_incident("AUTO_FAILOVER", f"AWS failed {streak} checks -> Azure auto-promoted (RTO: {rto_ms}ms)")
                except Exception as exc:
                    record_incident("AUTO_FAILOVER_ERROR", str(exc))
        else:
            with STATE_LOCK:
                FAILURE_STREAK = 0
                OUTAGE_DETECTED_AT = None
                if az_role == "PROMOTED_ACTIVE":
                    RECOVERY_STREAK += 1
                    rec_streak = RECOVERY_STREAK
                else:
                    RECOVERY_STREAK = 0
                    rec_streak = 0

            if az_role == "PROMOTED_ACTIVE" and rec_streak >= RECOVERY_THRESHOLD:
                execute_safe_failback(trigger="watchdog-auto-recovery")
                with STATE_LOCK:
                    RECOVERY_STREAK = 0


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "HEALTHY",
        "service": "cloudsync-dr-watchdog",
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "failure_threshold": FAILURE_THRESHOLD,
        "timestamp": datetime.datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/watchdog/status", methods=["GET"])
def watchdog_status():
    with STATE_LOCK:
        return jsonify({
            "status": "ACTIVE",
            "failure_streak": FAILURE_STREAK,
            "recovery_streak": RECOVERY_STREAK,
            "auto_promotions": AUTO_PROMOTIONS,
            "last_rto_ms": LAST_RTO_MS,
            "incidents": list(INCIDENTS[:15]),
            "recent_alerts": list(ALERTS_RECEIVED[:10]),
        }), 200


@app.route("/api/watchdog/failback", methods=["POST"])
def manual_failback():
    body, code = execute_safe_failback(trigger="manual-dashboard")
    return jsonify(body), code


@app.route("/api/alerts/webhook", methods=["POST"])
def alertmanager_webhook():
    payload = request.get_json(silent=True) or {}
    alerts = payload.get("alerts", [])
    handled = []
    for alert in alerts:
        name = (alert.get("labels") or {}).get("alertname", "unknown")
        status = alert.get("status", "firing")
        summary = (alert.get("annotations") or {}).get("summary", "")
        ALERTS_COUNTER.labels(alertname=name).inc()
        record = {
            "alertname": name,
            "status": status,
            "summary": summary,
            "received_at": datetime.datetime.utcnow().isoformat(),
        }
        with STATE_LOCK:
            ALERTS_RECEIVED.insert(0, record)
            del ALERTS_RECEIVED[30:]
        handled.append(record)
        record_incident("ALERTMANAGER_WEBHOOK", f"{name} [{status}] {summary}")

        if name == "CloudSyncAWSPrimaryDown" and status == "firing":
            try:
                requests.post(f"{AZURE_NODE_URL}/api/failover/promote", timeout=3)
            except Exception:
                pass
    return jsonify({"status": "RECEIVED", "count": len(handled), "alerts": handled}), 200


@app.route("/api/gameday/run", methods=["POST"])
def run_gameday():
    global GAMEDAY_RUNNING, LAST_RTO_MS
    if GAMEDAY_RUNNING:
        return jsonify({"error": "GameDay drill already running"}), 409

    GAMEDAY_RUNNING = True
    steps = []
    dropped = 0
    checksum_verified = False
    measured_rto_ms = 0
    measured_rpo_ms = 0
    delta_key = f"gameday_delta_{int(time.time())}.json"
    passed = False

    try:
        # 1. Baseline check
        r1 = requests.get(f"{INGRESS_URL}/cloud/health", timeout=4)
        p1 = r1.json().get("provider") if r1.status_code == 200 else "UNKNOWN"
        steps.append(f"1. Baseline /cloud/health served by: {p1} (HTTP {r1.status_code})")

        # 2. Inject AWS outage
        t0 = time.time()
        requests.post(f"{AWS_NODE_URL}/api/chaos/outage", json={"healthy": False}, timeout=4)
        steps.append("2. Injected simulated AWS EC2 503 outage")

        # 3. Verify failover routing through Nginx
        failover_provider = "UNKNOWN"
        for _ in range(5):
            try:
                rf = requests.get(f"{INGRESS_URL}/cloud/health", timeout=4)
                if rf.status_code == 200:
                    failover_provider = rf.json().get("provider", "UNKNOWN")
                    if failover_provider == "Microsoft Azure":
                        break
                else:
                    dropped += 1
            except Exception:
                dropped += 1
            time.sleep(0.2)

        requests.post(f"{AZURE_NODE_URL}/api/failover/promote", timeout=4)
        measured_rto_ms = max(1, int((time.time() - t0) * 1000))
        with STATE_LOCK:
            LAST_RTO_MS = measured_rto_ms
        LAST_RTO_GAUGE.set(measured_rto_ms)
        steps.append(f"3. Nginx failed over to {failover_provider} & Azure promoted (RTO: {measured_rto_ms}ms, dropped: {dropped})")

        # 4. Write delta object to Azure while AWS is down
        wr = requests.post(
            f"{AZURE_NODE_URL}/api/storage/objects",
            json={"name": delta_key, "payload": {"gameday": True, "ts": datetime.datetime.utcnow().isoformat()}},
            timeout=4,
        )
        az_sha = (wr.json().get("blob") or {}).get("sha256", "") if wr.status_code in (200, 201) else ""
        steps.append(f"4. Wrote failover delta object {delta_key} to Azure Blob")

        # 5. Restore AWS & run safe failback reverse sync
        requests.post(f"{AWS_NODE_URL}/api/chaos/outage", json={"healthy": True}, timeout=4)
        steps.append("5. Restored AWS primary health to HTTP 200")

        fb_body, fb_code = execute_safe_failback(trigger="gameday-drill")
        rev_objs = requests.get(f"{AWS_NODE_URL}/api/storage/objects", timeout=4).json().get("objects", [])
        aws_match = next((o for o in rev_objs if o.get("key") == delta_key), None)
        checksum_verified = bool(aws_match and az_sha and aws_match.get("sha256") == az_sha)

        sync_st = requests.get(f"{SYNC_DAEMON_URL}/api/sync/status", timeout=4).json()
        measured_rpo_ms = sync_st.get("rpo_lag_ms", 0)
        steps.append(f"6. Safe failback HTTP {fb_code}: reverse-synced delta & verified SHA-256 match = {checksum_verified}")

        passed = (
            p1 == "AWS"
            and failover_provider == "Microsoft Azure"
            and fb_code == 200
            and checksum_verified
        )
    except Exception as exc:
        steps.append(f"ERROR: {exc}")
    finally:
        # Ensure AWS is healthy again even if drill errored
        try:
            requests.post(f"{AWS_NODE_URL}/api/chaos/outage", json={"healthy": True}, timeout=3)
        except Exception:
            pass
        GAMEDAY_RUNNING = False

    report = {
        "report_id": f"gd-{int(time.time())}",
        "passed": passed,
        "measured_rto_ms": measured_rto_ms,
        "measured_rpo_ms": measured_rpo_ms,
        "dropped_requests": dropped,
        "checksum_verified": checksum_verified,
        "delta_object": delta_key,
        "steps": steps,
        "timestamp": datetime.datetime.utcnow().isoformat(),
    }
    with STATE_LOCK:
        GAMEDAY_REPORTS.insert(0, report)
        del GAMEDAY_REPORTS[20:]
    record_incident("GAMEDAY_REPORT", f"passed={passed}; RTO={measured_rto_ms}ms; RPO={measured_rpo_ms}ms")
    return jsonify(report), 200


@app.route("/api/gameday/reports", methods=["GET"])
def list_gameday_reports():
    with STATE_LOCK:
        return jsonify({"reports": list(GAMEDAY_REPORTS)}), 200


@app.route("/metrics", methods=["GET"])
def prometheus_metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    t = threading.Thread(target=watchdog_loop, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=PORT)
