import json
import sys
import time
import urllib.error
import urllib.request

BASE_URL = "http://localhost:8070"


def log_test(name, passed, details=""):
    symbol = "[PASS]" if passed else "[FAIL]"
    print(f"{symbol} {name}")
    if details:
        print(f"       -> {details}")


def http_json(path, method="GET", body=None, timeout=15):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_nginx_ingress():
    try:
        req = urllib.request.Request(f"{BASE_URL}/")
        with urllib.request.urlopen(req, timeout=5) as resp:
            content = resp.read().decode("utf-8")
            passed = resp.status == 200 and "CloudSync" in content
            log_test("Nginx Edge DR Dashboard (Port 8070)", passed, f"Status: {resp.status}")
            return passed
    except Exception as e:
        log_test("Nginx Edge DR Dashboard (Port 8070)", False, str(e))
        return False


def test_aws_primary():
    try:
        status, data = http_json("/api/aws/health")
        passed = status == 200 and data.get("provider") == "AWS" and data.get("status") == "HEALTHY"
        log_test("AWS Primary Node (EC2 us-east-1)", passed, f"Instance: {data.get('instance_id')}, Status: {data.get('status')}")
        return passed
    except Exception as e:
        log_test("AWS Primary Node (EC2 us-east-1)", False, str(e))
        return False


def test_azure_standby():
    try:
        status, data = http_json("/api/azure/health")
        passed = status == 200 and data.get("provider") == "Microsoft Azure" and data.get("status") == "HEALTHY"
        log_test("Azure Standby Node (Azure VM East US 2)", passed, f"VM: {data.get('vm_name')}, Role: {data.get('role')}")
        return passed
    except Exception as e:
        log_test("Azure Standby Node (Azure VM East US 2)", False, str(e))
        return False


def test_storage_sync_sha256():
    try:
        status, trig = http_json("/api/sync/trigger", method="POST")
        ev = trig.get("sync_event", {})
        _, st = http_json("/api/sync/status")
        passed = (
            status in (200, 201)
            and ev.get("checksum_verified") is True
            and st.get("checksum_mismatches") == 0
        )
        log_test(
            "SHA-256 Verified Cross-Cloud Sync (MinIO <-> Azurite)",
            passed,
            f"Replicated: {ev.get('objects_replicated')} obj, lag: {ev.get('rpo_lag_ms')}ms, mismatches: {st.get('checksum_mismatches')}",
        )
        return passed
    except Exception as e:
        log_test("SHA-256 Verified Cross-Cloud Sync (MinIO <-> Azurite)", False, str(e))
        return False


def test_automated_failover_routing():
    try:
        _, d1 = http_json("/cloud/health")
        initial_provider = d1.get("provider")

        http_json("/api/aws/api/chaos/outage", method="POST", body={"healthy": False})
        time.sleep(0.6)

        _, d2 = http_json("/cloud/health")
        failover_provider = d2.get("provider")

        http_json("/api/aws/api/chaos/outage", method="POST", body={"healthy": True})
        time.sleep(3.5)  # allow Nginx fail_timeout=3s window to reset
        passed = initial_provider == "AWS" and failover_provider == "Microsoft Azure"
        log_test(
            "Automated Active-Passive 503 Failover",
            passed,
            f"Normal: {initial_provider} -> Outage -> Failover Target: {failover_provider}",
        )
        return passed
    except Exception as e:
        log_test("Automated Active-Passive 503 Failover", False, str(e))
        return False


def test_latency_timeout_failover():
    try:
        http_json("/api/aws/api/chaos/latency", method="POST", body={"latency_ms": 3000})
        time.sleep(0.3)
        _, d = http_json("/cloud/health", timeout=10)
        provider = d.get("provider")
        http_json("/api/aws/api/chaos/latency", method="POST", body={"latency_ms": 0})
        time.sleep(3.5)  # allow Nginx fail_timeout=3s window to reset
        passed = provider == "Microsoft Azure"
        log_test("Chaos Latency Timeout Failover (3000ms > 2s Nginx Timeout)", passed, f"Routed to: {provider}")
        return passed
    except Exception as e:
        try:
            http_json("/api/aws/api/chaos/latency", method="POST", body={"latency_ms": 0})
        except Exception:
            pass
        log_test("Chaos Latency Timeout Failover (3000ms > 2s Nginx Timeout)", False, str(e))
        return False


def test_watchdog_and_gameday():
    try:
        status, wd = http_json("/api/watchdog/status")
        _, report = http_json("/api/gameday/run", method="POST", timeout=30)
        passed = (
            status == 200
            and wd.get("status") == "ACTIVE"
            and report.get("passed") is True
            and report.get("checksum_verified") is True
        )
        log_test(
            "DR Watchdog & End-to-End GameDay Drill (with Safe Failback)",
            passed,
            f"RTO: {report.get('measured_rto_ms')}ms, RPO: {report.get('measured_rpo_ms')}ms, Dropped: {report.get('dropped_requests')}",
        )
        return passed
    except Exception as e:
        log_test("DR Watchdog & End-to-End GameDay Drill (with Safe Failback)", False, str(e))
        return False


def test_telemetry_and_prometheus_metrics():
    try:
        _, cw = http_json("/api/aws/api/metrics/cloudwatch")
        _, am = http_json("/api/azure/api/metrics/azure_monitor")
        req = urllib.request.Request(f"{BASE_URL}/api/aws/metrics")
        with urllib.request.urlopen(req, timeout=5) as resp:
            prom_text = resp.read().decode("utf-8")
        passed = (
            "CPUUtilization" in cw.get("metrics", {})
            and "Percentage_CPU" in am.get("metrics", {})
            and "cloudsync_aws_status_check_failed" in prom_text
        )
        log_test(
            "Telemetry & Prometheus /metrics Exposition",
            passed,
            f"CloudWatch: {cw.get('alarm_state')}, Azure: {am.get('alert_status')}",
        )
        return passed
    except Exception as e:
        log_test("Telemetry & Prometheus /metrics Exposition", False, str(e))
        return False


def main():
    print("=" * 72)
    print("CloudSync Multi-Cloud DR Platform - Enhanced Integration Test Suite")
    print("Target Ingress: " + BASE_URL)
    print("=" * 72)

    tests = [
        test_nginx_ingress,
        test_aws_primary,
        test_azure_standby,
        test_storage_sync_sha256,
        test_automated_failover_routing,
        test_latency_timeout_failover,
        test_watchdog_and_gameday,
        test_telemetry_and_prometheus_metrics,
    ]

    results = [t() for t in tests]
    passed_count = sum(results)
    total_count = len(results)

    print("=" * 72)
    print(f"Summary: {passed_count}/{total_count} tests passed ({passed_count / total_count * 100:.1f}%)")
    print("=" * 72)
    sys.exit(0 if passed_count == total_count else 1)


if __name__ == "__main__":
    main()
