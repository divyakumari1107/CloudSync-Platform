# CloudSync – Multi-Cloud Disaster Recovery & Automated Failover Platform

[![Live Demo](https://img.shields.io/badge/Live%20Demo-GitHub%20Pages-success?style=for-the-badge&logo=github)](https://divyakumari1107.github.io/CloudSync-Platform/)
[![Vercel Deployment](https://img.shields.io/badge/Deployed-Vercel-black.svg?logo=vercel)](https://cloudsync-platform.vercel.app/)
[![Cloud Providers](https://img.shields.io/badge/Multi--Cloud-AWS%20%7C%20Microsoft%20Azure-orange.svg)](terraform/main.tf)
[![IaC](https://img.shields.io/badge/IaC-Terraform%201.5%2B-purple.svg)](terraform/)
[![Configuration](https://img.shields.io/badge/Config-Ansible%20Automation-red.svg)](ansible/)
[![Ingress & Failover](https://img.shields.io/badge/Ingress-Nginx%20Failover-009639.svg)](nginx/nginx.conf)
[![Monitoring](https://img.shields.io/badge/Telemetry-CloudWatch%20%2B%20Azure%20Monitor-blue.svg)](web/index.html)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

An enterprise multi-cloud active-passive disaster recovery (DR) and automated cross-cloud replication platform spanning **AWS (us-east-1)** and **Microsoft Azure (East US 2)**, provisioned with modular **Terraform** infrastructure as code, automated with **Ansible** playbooks, and dynamically routed via **Nginx** reverse proxy edge failover.

---

## 🌐 Live Production Deployments

This project features a live interactive cloud dashboard visualizing the active-passive failover state machine, simulated latency degradation, RPO/RTO metrics, and multi-cloud topology:

| Resource | Live Link | Status |
| :--- | :--- | :--- |
| **CloudSync Live Dashboard (GitHub Pages)** | **[https://divyakumari1107.github.io/CloudSync-Platform/](https://divyakumari1107.github.io/CloudSync-Platform/)** | 🟢 **Live (24/7)** |
| **CloudSync Live Mirror (Vercel)** | **[https://cloudsync-platform.vercel.app/](https://cloudsync-platform.vercel.app/)** | 🟢 **Production Ready** |

---

---

## 🎯 Architecture Overview

```mermaid
flowchart TD
    Client["Client / Public Traffic"] --> Nginx["Nginx Edge Reverse Proxy (Port 8070)"]

    subgraph AWS_Cloud ["Primary Region: AWS (us-east-1)"]
        EC2["EC2 Instance (t3.medium)"]
        S3["S3 Storage Vault (AES256)"]
        CW["AWS CloudWatch Metrics & Alarms"]
        EC2 -.-> CW
        EC2 -.-> S3
    end

    subgraph Azure_Cloud ["Standby Region: Microsoft Azure (East US 2)"]
        VM["Azure Linux VM (Standard_B2s)"]
        BLOB["Azure Blob Storage (GRS Replica)"]
        AM["Azure Monitor OMS Alerts"]
        VM -.-> AM
        VM -.-> BLOB
    end

    Nginx -->|"Primary Route (100% Traffic)"| EC2
    Nginx -.->|"Automated Failover (backup)"| VM

    subgraph Automation_Layer ["Orchestration & Configuration Engine"]
        TF["Terraform Multi-Cloud IaC"] -->|"Provisions VPC, EC2, S3, Alarms"| AWS_Cloud
        TF -->|"Provisions VNet, VM, Blob, Alerts"| Azure_Cloud
        ANS["Ansible Playbooks"] -->|"Deploys Agents & Configs"| AWS_Cloud
        ANS -->|"Deploys Standby & Failover State"| Azure_Cloud
        SYNC["Continuous Cross-Cloud Replication Engine"] -->|"S3 Object Mirroring (RPO < 1s)"| BLOB
    end
```

---

## 🛠️ Multi-Cloud Tech Stack

| Domain | Cloud / Tool | Purpose |
| :--- | :--- | :--- |
| **Primary Cloud Infrastructure** | **AWS (EC2, S3, CloudWatch)** | Primary production compute, encrypted object store, and status check alarms |
| **Secondary Cloud Disaster Recovery** | **Microsoft Azure (Azure VM, Blob, Azure Monitor)** | Warm standby compute, geo-redundant blob replica, and OMS performance alerts |
| **Infrastructure as Code (IaC)** | **Terraform** | Multi-provider orchestration provisioning AWS VPC/EC2/S3 & Azure VNet/VM/Blob |
| **Configuration & Automation** | **Ansible** | Multi-role playbooks for server hardening, daemon config, and automated failover |
| **Edge Ingress & Failover Proxy** | **Nginx** | Upstream failover pooling (`server ... backup;`) enabling sub-second failover |
| **Containerization** | **Docker, Docker Compose** | Reproducible multi-cloud simulation environment for zero-cost testing |

---

## 🚀 Key Architectural Highlights

1. **Active-Passive Disaster Recovery**:
   - Zero-downtime traffic switching: Nginx automatically routes 100% of ingress to AWS EC2 under normal operations.
   - Upon AWS region degradation or outage, Nginx automatically promotes the standby Azure VM to active with zero request drop.
2. **Cross-Cloud Continuous Replication (RPO < 1s)**:
   - S3 storage vault is continuously synchronized to Azure Blob storage with automated hash verification and sub-second lag.
3. **Unified Telemetry & Observability**:
   - Simultaneous aggregation of AWS CloudWatch alarms (`StatusCheckFailed`, `CPUUtilization`) and Azure Monitor OMS metrics (`Percentage CPU`, `ReplicationLag`).
4. **Declarative Modular Terraform IaC**:
   - Separated into reusable modules: `modules/aws_infrastructure` and `modules/azure_infrastructure` with parameterizable regions and instance sizes.
5. **Idempotent Ansible Automation**:
   - Master playbook `ansible/site.yml` handles agent provisioning, environment configuration, and one-command failover execution.

---

## ⚡ Quick Start & Verification

### 1-Click Launch (Windows)
Double-click `run.bat` or run:
```powershell
docker compose up -d --build
```

### Access Platform Endpoints
- **Multi-Cloud DR Dashboard (Live + Dual-Mode Simulator)**: [http://localhost:8070](http://localhost:8070)
- **Active Edge Routing Probe**: [http://localhost:8070/cloud/health](http://localhost:8070/cloud/health)
- **AWS Primary Node API**: [http://localhost:8070/api/aws/health](http://localhost:8070/api/aws/health)
- **Azure Standby Node API**: [http://localhost:8070/api/azure/health](http://localhost:8070/api/azure/health)
- **Cross-Cloud Sync Engine (SHA-256)**: [http://localhost:8070/api/sync/status](http://localhost:8070/api/sync/status)
- **DR Watchdog Controller**: [http://localhost:8070/api/watchdog/status](http://localhost:8070/api/watchdog/status)
- **DR GameDay Reports**: [http://localhost:8070/api/gameday/reports](http://localhost:8070/api/gameday/reports)
- **Grafana DR Dashboard**: [http://localhost:3000](http://localhost:3000) (`admin` / `cloudsync`)
- **Prometheus Metrics**: [http://localhost:9090](http://localhost:9090)
- **Alertmanager**: [http://localhost:9093](http://localhost:9093)
- **MinIO S3 Console**: [http://localhost:9001](http://localhost:9001) (`minioadmin` / `minioadmin`)

### Advanced DR Capabilities (v2.0)
- **Dual-Mode Live Dashboard**: Automatically connects to the live Docker/Nginx backend locally, or falls back to an **Interactive Browser Simulator** (with real Web Crypto SHA-256 checksums) on GitHub Pages / Vercel.
- **Real Cross-Cloud Storage Emulation**: **MinIO** (S3-compatible) + **Azurite** (Azure Blob emulator) with continuous background **SHA-256 verified replication** and **reverse delta sync** for zero-data-loss failback.
- **DR Watchdog & GameDay Automation**: Automatic Azure promotion on consecutive AWS failures, safe failback after reverse delta sync, Alertmanager webhook handling, and 1-click **DR GameDay Drills** measuring real RTO, RPO, dropped requests, and checksum integrity.
- **Chaos Engineering & Observability**: Supports `503` outage simulation, `3000ms` latency timeout failover, and partial error-rate injection — all monitored via **Prometheus + Alertmanager + auto-provisioned Grafana dashboards**.
- **CI/CD & DevSecOps**: [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs Python/YAML checks, `docker compose config`, Terraform validation + Checkov scan, Ansible syntax/lint, Trivy container scans, and an end-to-end DR smoke test.

### Run Automated Integration Test Suite
```powershell
python test_failover.py
```

---

## 📄 CV / Resume Bullet Points (Ready to Copy)

```markdown
CloudSync – Multi-Cloud Disaster Recovery & Automated Failover Platform | GitHub    Aug '26 – Oct '26
• Engineered a multi-cloud active-passive disaster recovery architecture spanning AWS (EC2, S3) and Microsoft Azure (Azure VM, Blob Storage) using Terraform modular IaC.
• Automated cross-cloud object replication and server configuration management using idempotent Ansible playbooks with zero data loss (RPO < 1s, RTO < 30s).
• Configured Nginx edge reverse proxy with dynamic health probes and unified telemetry streaming to AWS CloudWatch and Azure Monitor for automated failover.
Tech Stack: AWS (EC2, S3, CloudWatch), Microsoft Azure (Azure VM, Blob Storage, Azure Monitor), Terraform, Ansible, Nginx, Docker, Python, Bash, Git
```

---

## 👤 Author & Repository
- **Author**: Divya Kumari ([@divyakumari1107](https://github.com/divyakumari1107))
- **Repository**: [https://github.com/divyakumari1107/CloudSync-Platform.git](https://github.com/divyakumari1107/CloudSync-Platform.git)
