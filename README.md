# ZEDCloud Quality Dashboard

A self-hosted web dashboard that shows real-time quality metrics for ZEDCloud releases,
pulled from Jira every 20 minutes.

## What it shows

| Widget | Data source | JQL scope |
|---|---|---|
| Features delivered | ZEDCLOUD project · Stories | `created >= startOfQuarter()` |
| Test Execution status | SYSTEST project · Test Execution (Xray) | `created >= startOfQuarter()` |
| New test cases | SYSTEST project · Test | `created >= startOfQuarter()` |
| Bugs | CI (escaped) + CSD (internal) + ZEDCLOUD | `created >= startOfQuarter()` |
| Regression trend | SYSTEST · Test Executions | last 90 days, grouped by week |

---

## Prerequisites

| Tool | Version |
|---|---|
| Docker | 24+ |
| Docker Compose | v2+ |

---

## Quick start (< 5 minutes)

### 1 — Get a Jira API token

Go to → https://id.atlassian.com/manage-profile/security/api-tokens
and create a token. Copy it.

### 2 — Configure credentials

```bash
cp .env.example .env
nano .env          # fill in JIRA_EMAIL and JIRA_API_TOKEN
```

### 3 — Build and run

```bash
docker compose up -d --build
```

The dashboard is now live at **http://localhost:8080**

### 4 — Put it behind your VPN / reverse proxy

Point nginx or your cloud load balancer to port 8080. Example nginx snippet:

```nginx
server {
    listen 443 ssl;
    server_name quality.internal.zededa.com;

    ssl_certificate     /etc/ssl/certs/your-cert.pem;
    ssl_certificate_key /etc/ssl/private/your-key.pem;

    location / {
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Real-IP $remote_addr;
    }
}
```

---

## Cloud deployment (AWS EC2 example)

```bash
# 1. Launch a t3.micro (or t3.small) Amazon Linux 2023 instance
# 2. SSH in and install Docker
sudo dnf install -y docker
sudo systemctl enable --now docker
sudo usermod -aG docker ec2-user
newgrp docker

# 3. Install docker compose plugin
sudo dnf install -y docker-compose-plugin

# 4. Clone / upload this directory
scp -r ./zedcloud-quality-dashboard ec2-user@<IP>:~
ssh ec2-user@<IP>

# 5. Configure and run
cd zedcloud-quality-dashboard
cp .env.example .env && nano .env
docker compose up -d --build
```

For GCP: use an `e2-micro` VM. For Azure: use a `B1s` VM. Same steps apply.

---

## API endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Dashboard HTML |
| `/api/metrics` | GET | Cached JSON metrics |
| `/api/refresh` | POST | Force immediate refresh |
| `/api/health` | GET | Health check (uptime monitoring) |

---

## Customizing JQL queries

Edit `backend/main.py` → `refresh_metrics()` to change which Jira projects,
issue types, or date ranges are queried. The queries are plain JQL strings.

Example: filter by a specific Jira fixVersion instead of `startOfQuarter()`:

```python
# Change this line in refresh_metrics():
f"project = ZEDCLOUD AND issuetype = Story AND created >= '{qs}'"
# To:
"project = ZEDCLOUD AND issuetype = Story AND fixVersion = '2Q26'"
```

---

## Auto-update data

The backend refreshes automatically every `REFRESH_MINUTES` minutes (default: 20).
You can also trigger a manual refresh by clicking the **Refresh** button in the UI
or calling `POST /api/refresh` from a CI pipeline after a release.

---

## File structure

```
zedcloud-quality-dashboard/
├── backend/
│   ├── main.py            # FastAPI server + Jira polling + scheduler
│   └── requirements.txt
├── frontend/
│   └── index.html         # Self-contained dashboard (HTML/CSS/JS)
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── README.md
```
