# AI infrastructure labs: payment ledger and incident triage

A deliberately small Kubernetes demo for practicing application delivery, predictive resource monitoring, Helm, and configurable AI incident triage.

> **Demo only:** This is not a bank or a payment processor. It has no authentication and must not be exposed to the public internet or used for real money or personal data.

## What it includes

- A Python standard-library HTTP API backed by SQLite, with atomic transfers and idempotency keys.
- A Helm chart with a persistent volume, health probes, non-root security settings, and low default resource requests.
- A Prometheus-backed trend predictor that projects node memory, ledger memory, and ledger storage usage toward a configurable threshold.
- Alert rules for application failures and hard resource thresholds, alongside alerts for forecast threshold crossings.
- A read-only web dashboard for recent Alertmanager events, with optional LLM triage and an optional ntfy notification channel.
- Safe tests for ledger behavior, provider configuration, trend prediction, and simulated Prometheus threshold metrics.

The predictor polls Prometheus history; it does not call an LLM for every sample. A small, conservative trend calculation can warn about a projected threshold crossing before the existing hard-threshold rule fires. Prometheus still needs to scrape and store the measurements first, so this is forecasting before the alert threshold, not before Prometheus observes the pattern. Hard-threshold rules remain as a fallback.

Alertmanager calls the receiver when an alert fires or resolves. The receiver displays the event in a local web dashboard; notifications are disabled by default. LLM triage is also optional and only summarizes alert labels and annotations—it does not detect trends. Logs are not collected or forwarded. Ollama can stay on your machine, while cloud providers receive the selected alert context; do not send sensitive data to them.

## Layout

| Path | Purpose |
| --- | --- |
| `ledger/` | HTTP API, SQLite ledger, and Prometheus metrics |
| `monitor/` | Alert dashboard/receiver, provider clients, trend predictor/exporter, and optional ntfy push |
| `deploy/helm/payment-ledger/` | Ledger API chart |
| `deploy/helm/incident-monitor/` | AI triage, prediction exporter, and notification chart |
| `monitoring/` | Prometheus rules, rule tests, and low-footprint monitoring values |
| `tests/` | Standard-library unit and HTTP tests |

## Local checks

Python 3.12+ is used, with no Python packages to install:

```powershell
python -m unittest discover -s tests -v
```

## Resource footprint

The chart defaults are intentionally modest:

| Component | Request | Limit |
| --- | --- | --- |
| Ledger API | 25m CPU, 64 MiB memory | 250m CPU, 128 MiB memory |
| Incident receiver | 25m CPU, 48 MiB memory | 200m CPU, 128 MiB memory |
| Trend predictor | 25m CPU, 32 MiB memory | 100m CPU, 96 MiB memory |
| Prometheus | 100m CPU, 256 MiB memory | 500m CPU, 512 MiB memory |
| Alertmanager | 25m CPU, 64 MiB memory | 200m CPU, 128 MiB memory |

Prometheus keeps 24 hours of data on a 2 GiB PVC. Grafana is disabled by default; enable it if you want dashboards and have the resources. The Kubernetes monitoring chart also runs supporting components, so check the combined usage against your cluster before installing. The Ollama model file is about 2 GiB on disk; loading it for inference uses additional RAM and CPU. In a local test, inference used roughly 1.8 GiB of RAM and saturated the CPU, though actual usage varies by model and machine. WSL/K3s and Windows share the same physical resources, so do not treat their free-memory readings as separate pools. The predictor itself does not load a model; only the receiver makes an optional LLM call when handling an alert.

The ledger uses a single SQLite database on a PVC, so keep `replicaCount: 1`. The charts do not set up a database cluster or horizontal scaling.

## Running on K3s without a local image builder

For a small personal cluster where Docker/Podman is unavailable, both charts can mount application source from ConfigMaps and run it using the upstream `python:3.12-alpine` image. This is a convenient demo/development mode, not the recommended production packaging approach. It requires the cluster to be able to pull the Python image.

```powershell
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap payment-ledger-code --namespace monitoring --from-file=ledger --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install payment-ledger deploy/helm/payment-ledger `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true `
  --set serviceMonitor.enabled=false
```

Keep the ServiceMonitor disabled until the Prometheus Operator chart has installed its custom resource definition. Then turn it on with another `helm upgrade` and apply the alert rules. To run the incident receiver this way, first create its code ConfigMap:

```powershell
kubectl create configmap incident-monitor-code --namespace monitoring --from-file=monitor --dry-run=client -o yaml | kubectl apply -f -
```

For a distributable project deployment, build and publish the app image and use the Dockerfile instructions instead.

## Build images

Build both images from the repository root:

```powershell
docker build -t payment-ledger:1.0.0 .
docker build -f monitor/Dockerfile -t incident-monitor:1.0.0 .
```

Make these images available to your Kubernetes cluster (for example, load them into a local cluster or push them to a private registry). Set `image.repository` and `image.tag` in the Helm commands below to match. Docker/Podman is not available in the current environment, so the ConfigMap mode above is used for the live demo deployment.

## Install monitoring and the ledger

Add the Prometheus Community chart and install its low-footprint configuration:

```powershell
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack `
  --namespace monitoring --create-namespace `
  --values monitoring/kube-prometheus-stack-values.yaml
```

Install the ledger chart in the same namespace. The default ServiceMonitor label expects the Prometheus release name `monitoring`:

```powershell
helm upgrade --install payment-ledger deploy/helm/payment-ledger `
  --namespace monitoring `
  --set image.repository=payment-ledger `
  --set image.tag=1.0.0
kubectl apply --namespace monitoring --filename monitoring/ledger-alerts.yaml
```

The API is a ClusterIP service and is not exposed outside the cluster. For a local test:

```powershell
kubectl port-forward --namespace monitoring service/payment-ledger 8080:8080
```

In another terminal, create two simulated accounts and transfer 250 minor units:

```powershell
curl.exe -X POST http://localhost:8080/api/accounts -H "Content-Type: application/json" -d "{\"account_id\":\"alice\",\"initial_balance_minor\":1000}"
curl.exe -X POST http://localhost:8080/api/accounts -H "Content-Type: application/json" -d "{\"account_id\":\"bob\"}"
curl.exe -X POST http://localhost:8080/api/payments -H "Content-Type: application/json" -d "{\"idempotency_key\":\"demo-001\",\"from_account\":\"alice\",\"to_account\":\"bob\",\"amount_minor\":250}"
curl.exe http://localhost:8080/metrics
```

Amounts are integer minor units to avoid floating-point currency calculations. `initial_balance_minor` is simulated demo funding.

## Prediction and model configuration

The predictor defaults to a 15-minute Prometheus range, one-minute query samples, at least six usable samples, and a 10-minute forecast horizon. It uses a robust median of pairwise slopes and requires a consistent positive trend before forecasting a threshold crossing. It exports `ai_resource_*` metrics for node memory, node root filesystem usage, ledger memory, and ledger storage; the included Prometheus rules alert on those forecasts. It also retains the existing direct threshold rules. Expect a few minutes of history before forecasts become available.

The included PromQL assumes the ledger container is named `payment-ledger` and its PVC is named `payment-ledger-data`; change those queries in `monitor/predictor.py` if you use different chart names. Prediction is a recommendation/alert only: it does not scale workloads, change resource limits, or mutate the cluster. Prometheus remains the telemetry source. No MCP server is needed between Prometheus and the predictor or between the receiver and an LLM. A read-only MCP interface could be added later for natural-language questions, but it is a separate user-facing feature.

The receiver supports these LLM settings through Helm values. It defaults to `none`, so the dashboard works without an LLM endpoint or API key:

| Provider | Required values |
| --- | --- |
| None (default) | No LLM call; alerts still appear in the dashboard |
| Ollama | `llm.provider=ollama`, `llm.baseUrl` reachable from the receiver pod, and `llm.model` |
| OpenAI | `llm.provider=openai`, account-supported `llm.model`, and `LLM_API_KEY` from a Kubernetes Secret |
| Gemini | `llm.provider=gemini`, account-supported `llm.model`, and `LLM_API_KEY` from a Kubernetes Secret |
| OpenAI-compatible local endpoint | `llm.provider=openai-compatible`, `llm.baseUrl`, `llm.model`, and optionally `LLM_API_KEY` |

For OpenAI or Gemini, create the Secret without putting the key in `values.yaml` or source control. Use your organization’s secret manager where available; for a personal demo, for example:

```powershell
kubectl create secret generic llm-api-key --namespace monitoring `
  --from-literal=api-key="REPLACE_WITH_YOUR_KEY"
```

The chart reads this Secret only in the incident receiver. In Kubernetes, `localhost` means the receiver pod itself—not Windows or WSL—so an Ollama URL must actually be reachable from the pod. Do not expose Ollama to the public internet; if you choose to make it reachable outside localhost, restrict access with host firewall rules and account for the model’s RAM/CPU use.

## Deploy and open the alert dashboard

The dashboard works without an email address, mail password, ntfy topic, or LLM configuration. Install the receiver and predictor after Prometheus Operator is ready:

```powershell
kubectl create configmap incident-monitor-code --namespace monitoring --from-file=monitor --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install incident-monitor deploy/helm/incident-monitor `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true
kubectl apply --namespace monitoring --filename monitoring/ledger-alerts.yaml
kubectl port-forward --namespace monitoring service/incident-monitor 8090:8090
```

Open `http://localhost:8090/` in your browser. The dashboard shows recent firing and resolved events, including bounded labels and annotations. It keeps at most 100 events in receiver memory; history is lost if the receiver restarts. The service is ClusterIP-only by default; do not expose this unauthenticated demo dashboard publicly.

To enable AI triage later, choose a provider from the table above. For OpenAI or Gemini, set the provider and model and create the `llm-api-key` Secret. For Ollama or another local endpoint, configure a base URL reachable from the pod; an address such as `host.docker.internal` may not resolve from K3s.

## Optional notifications for later

Notifications are disabled by default. The current receiver can optionally send to ntfy; it does not send email yet. To use ntfy in the future, create a unique private topic and store its URL in a Kubernetes Secret—not in Git or Helm values:

```powershell
kubectl create secret generic incident-notification --namespace monitoring `
  --from-literal=ntfy-url="https://ntfy.sh/REPLACE_WITH_A_PRIVATE_TOPIC"
helm upgrade --install incident-monitor deploy/helm/incident-monitor `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true `
  --set notification.enabled=true
```

Treat the topic URL like a password. If you later add email/SMTP, store SMTP credentials (for Gmail, an App Password rather than your regular password) in a Kubernetes Secret. Never commit email credentials, API keys, or notification tokens to this repository. If an optional ntfy delivery fails, the receiver returns an error so Alertmanager can retry; the alert is still recorded in the dashboard.

## Safe failure testing

The internal-error endpoint is off by default. In a test namespace or a local cluster, enable it explicitly:

```powershell
helm upgrade --install payment-ledger deploy/helm/payment-ledger `
  --namespace monitoring `
  --set image.repository=payment-ledger `
  --set image.tag=1.0.0 `
  --set faultInjection.enabled=true
```

With the port-forward still running, request `http://localhost:8080/debug/fail` repeatedly to generate controlled HTTP 500 responses. This returns an error without terminating the process; the Prometheus rule should alert after the configured error rate is sustained. Disable the flag again after the test:

```powershell
helm upgrade --install payment-ledger deploy/helm/payment-ledger `
  --namespace monitoring `
  --set image.repository=payment-ledger `
  --set image.tag=1.0.0 `
  --set faultInjection.enabled=false
```

Memory and storage alert rules can be tested without allocating memory or filling a real disk:

```powershell
promtool test rules monitoring/ledger-alerts.test.yaml
```

The fixture supplies synthetic measurements above 90% and verifies that the alerts fire. Do not deliberately fill a node filesystem or consume most of the cluster's memory: that can affect unrelated workloads. These tests validate alerting behavior, not a real node-exhaustion crash.

## Architecture and incident flow

```mermaid
flowchart LR
  subgraph Cluster["K3s cluster"]
    Ledger["payment-ledger pod<br/>HTTP API + SQLite PVC"]
    Prometheus["Prometheus<br/>scrapes metrics + stores history"]
    Predictor["Trend predictor<br/>queries history + calculates forecasts"]
    Rules["Prometheus rules<br/>forecast + hard thresholds"]
    Alertmanager["Alertmanager"]
    Receiver["incident-monitor pod<br/>webhook + dashboard + optional triage"]
    Browser["Browser"]
    KeySecret["Optional Kubernetes Secret<br/>provider API key"]

    Ledger -->|"application metrics"| Prometheus
    Prometheus -->|"historical range queries"| Predictor
    Predictor -->|"ai_resource_* forecast metrics"| Prometheus
    Prometheus -->|"evaluates rules"| Rules
    Rules -->|"firing/resolved alerts"| Alertmanager
    Alertmanager -->|"webhook"| Receiver
    Browser <-->|"localhost:8090 port-forward"| Receiver
    KeySecret -. "optional provider credential" .-> Receiver
  end

  subgraph Host["Windows host and WSL share physical resources"]
    Relay["Temporary host relay<br/>host-reachable:11435 -> 127.0.0.1:11434"]
    Ollama["Ollama on host<br/>127.0.0.1:11434"]
    Model["lfm3-omni:latest<br/>about 2 GiB on disk"]
    Relay -->|"forwards to loopback"| Ollama
    Ollama -->|"loads for inference"| Model
  end

  HostedLLM["Optional hosted LLM API<br/>OpenAI / Gemini / compatible"]
  Receiver -. "optional triage on alert" .-> Relay
  Receiver -. "optional HTTPS request" .-> HostedLLM
```

Prometheus supplies the history used by the trend predictor; the predictor exports forecasts, and Prometheus evaluates both forecast and direct-threshold rules. Alertmanager sends alert events to the receiver, which serves the dashboard and may ask the configured LLM to summarize an alert. The LLM is not in the metrics or prediction loop. The dashboard is ClusterIP-only and is accessed locally with `kubectl port-forward`.

When Ollama listens only on `127.0.0.1`, that address inside a pod refers to the pod, not the Windows host. A pod therefore needs a reachable host endpoint. For the temporary connectivity test on this machine, a host relay forwarded a dedicated port to Ollama's loopback listener; a Windows Firewall rule restricted access to the cluster's pod CIDR and node address. Both were removed after the test. Keep Ollama loopback-only, restrict any relay to trusted cluster sources, and never expose it to the public internet. The chart remains configured with `llm.provider=none` by default.

The model's disk size is not its RAM requirement: Ollama loads model data into memory and uses CPU during inference. The relay itself adds little overhead; the model is the resource-intensive part. Check available host/WSL memory before enabling inference on a small machine. The dashboard is an aid, not automated remediation. Review the alert and pod logs before taking action. Cost optimization, automated scaling, and natural-language cluster operations remain future extensions; the current predictor only surfaces resource trends and leaves changes to the engineer.
