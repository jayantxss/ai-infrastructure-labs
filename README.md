# AI infrastructure labs: payment ledger and incident triage

A deliberately small Kubernetes demo for practicing application delivery, predictive resource monitoring, Helm, and on-demand AI incident support.

> **Demo only:** This is not a bank or a payment processor. It has no authentication and must not be exposed to the public internet or used for real money or personal data.

## What it includes

- A Python standard-library HTTP API backed by SQLite, with atomic transfers and idempotency keys.
- A Helm chart with a persistent volume, health probes, non-root security settings, and low default resource requests.
- A Prometheus-backed trend predictor that projects node memory, ledger memory, and ledger storage usage toward a configurable threshold.
- Alert rules for application failures and hard resource thresholds, alongside alerts for forecast threshold crossings.
- A read-only web dashboard for recent Alertmanager events, an optional on-demand Kubernetes/Prometheus chatbot, and an optional ntfy notification channel.
- Safe tests for ledger behavior, provider configuration, trend prediction, and simulated Prometheus threshold metrics.

The predictor polls Prometheus history; it does not call an LLM for every sample. A small, conservative trend calculation can warn about a projected threshold crossing before the existing hard-threshold rule fires. Prometheus still needs to scrape and store the measurements first, so this is forecasting before the alert threshold, not before Prometheus observes the pattern. Hard-threshold rules remain as a fallback.

Alertmanager calls the receiver when an alert fires or resolves. The receiver displays the event in a local web dashboard; notifications and alert LLM summaries are disabled by default. The chatbot is a separate, user-initiated feature. When enabled, it reads bounded Prometheus and Kubernetes context and sends it to the configured Ollama endpoint only when someone submits a question. Its Kubernetes identity is read-only and cannot change cluster state. Metrics availability varies by cluster; missing telemetry or application-specific evidence may still require an engineer to investigate.

## Layout

| Path | Purpose |
| --- | --- |
| `ledger/` | HTTP API, SQLite ledger, and Prometheus metrics |
| `monitor/` | Alert dashboard/receiver, provider clients, trend predictor/exporter, and optional ntfy push |
| `deploy/helm/payment-ledger/` | Ledger API chart |
| `deploy/helm/incident-monitor/` | Alert receiver, chatbot configuration, prediction exporter, and notification chart |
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

Prometheus keeps 24 hours of data on a 2 GiB PVC. Grafana is disabled by default; enable it if you want dashboards and have the resources. The Kubernetes monitoring chart also runs supporting components, so check the combined usage against your cluster before installing. No Ollama server or model is deployed by these charts. Chat is disabled by default and calls the separately hosted Ollama endpoint only for a user-submitted question; the model still uses the host's RAM, CPU, and disk, and may incur costs if hosted on a paid cloud service. WSL/K3s and Windows share physical resources, so do not treat their free-memory readings as separate pools.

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

The included PromQL assumes the ledger container is named `payment-ledger` and its PVC is named `payment-ledger-data`; change those queries in `monitor/predictor.py` if you use different chart names. Prediction is a recommendation/alert only: it does not scale workloads, change resource limits, or mutate the cluster. Prometheus remains the telemetry source.

Alert summaries support these LLM settings through Helm values. The default is `none`, so alerts appear in the dashboard without an LLM endpoint or API key. Ollama is deliberately not an alert-summary provider; automatic alerts do not trigger local model inference.

| Provider | Required values |
| --- | --- |
| None (default) | No LLM call; alerts still appear in the dashboard |
| OpenAI | `llm.provider=openai`, account-supported `llm.model`, and `LLM_API_KEY` from a Kubernetes Secret |
| Gemini | `llm.provider=gemini`, account-supported `llm.model`, and `LLM_API_KEY` from a Kubernetes Secret |
| OpenAI-compatible local endpoint | `llm.provider=openai-compatible`, `llm.baseUrl`, `llm.model`, and optionally `LLM_API_KEY` |

For OpenAI or Gemini, create the Secret without putting the key in `values.yaml` or source control. Use your organization’s secret manager where available; for a personal demo, for example:

```powershell
kubectl create secret generic llm-api-key --namespace monitoring `
  --from-literal=api-key="REPLACE_WITH_YOUR_KEY"
```

The chart reads this Secret only in the incident receiver. Do not send sensitive alert annotations to external providers.

### On-demand cluster chatbot

The dashboard chatbot is disabled by default and makes no model calls until chat is enabled and a user submits a question. It queries a fixed set of Prometheus signals (firing alerts, scrape target health, pod waiting reasons, OOM kills, failed jobs, unavailable deployments, and recent container restarts). With Kubernetes access enabled (the chart default when chat is enabled), it also reads up to 30 each of pods, deployments, ReplicaSets, StatefulSets, Jobs, CronJobs, events, and nodes across all namespaces. For at most five suspect pods, it fetches up to two containers' recent logs (40 lines / 8 KiB per container). It then sends this bounded context and the question to the configured Ollama chat API. User input cannot supply arbitrary PromQL or Kubernetes API paths. The chatbot cannot change cluster state; its answers are hypotheses for an engineer to verify, not automated remediation.

The Helm chart creates a dedicated ServiceAccount and a ClusterRole/ClusterRoleBinding only when both `chat.enabled` and `chat.kubernetesAccess.enabled` are true. Permissions are limited to `list` on pods, events, nodes, deployments, ReplicaSets, StatefulSets, Jobs, and CronJobs, plus `get` on the `pods/log` subresource. No writes, secrets, exec, or port-forward permissions are granted. This all-namespace view is useful for cross-namespace diagnosis but is broader than namespace-scoped access; set `chat.kubernetesAccess.enabled=false` to turn Kubernetes API access off. When chat and Kubernetes access are both off, the deployment does not mount a Kubernetes service-account token.

**Privacy:** Container logs and event messages can contain credentials, personal data, or other sensitive values. Chat context is sent to the configured Ollama endpoint, which may be outside the cluster. Use a trusted private endpoint, restrict dashboard access (the demo dashboard has no authentication), and review your data-handling requirements before enabling chat. API results and logs are bounded, but the assistant is not a data-loss-prevention filter.

To enable it, first run Ollama and pull a model on a machine/network endpoint reachable from the receiver pod. For example, on a machine with Ollama installed:

```powershell
ollama pull deepseek-r1:1.5b
```

Configure Helm with a private, receiver-reachable Ollama URL and enable chat:

```powershell
helm upgrade --install incident-monitor deploy/helm/incident-monitor `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true `
  --set chat.enabled=true `
  --set chat.ollamaBaseUrl="http://OLLAMA_HOST:11434" `
  --set chat.ollamaModel="deepseek-r1:1.5b"
```

This Helm install creates the dedicated read-only ServiceAccount and cluster-wide RBAC listed above; Kubernetes permissions require authorization from your cluster administrator. `chat.prometheusUrl` defaults to the predictor's Prometheus URL. Set it explicitly if Prometheus is elsewhere. The receiver's `localhost` is the pod itself, not Windows/WSL; a host-only Ollama listener is not automatically reachable from Kubernetes. Keep Ollama private and use network controls rather than exposing it publicly. This chart does not create an Ollama deployment, model download, or GCP resource. Hosting the model on a paid service or VM can still cost money.

## Deploy and open the alert dashboard

The dashboard and alert receiver work without an email address, mail password, ntfy topic, LLM provider, or Ollama endpoint. Install the receiver and predictor after Prometheus Operator is ready:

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

To enable alert summaries, choose a supported provider from the table above. To enable the chatbot, follow the separate Ollama setup and set `chat.enabled=true`; the chart grants its read-only cluster permissions by default. The chatbot uses both Kubernetes API state and Prometheus metrics; if a Prometheus metric isn't scraped, the Kubernetes API may still show workload status, but it cannot supply missing application telemetry or logs from other systems.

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
    Receiver["incident-monitor pod<br/>webhook + dashboard + on-demand chat"]
    Browser["Browser"]
    KeySecret["Optional Kubernetes Secret<br/>provider API key"]

    Ledger -->|"application metrics"| Prometheus
    Prometheus -->|"historical range queries"| Predictor
    Predictor -->|"ai_resource_* forecast metrics"| Prometheus
    Prometheus -->|"evaluates rules"| Rules
    Rules -->|"firing/resolved alerts"| Alertmanager
    Alertmanager -->|"webhook"| Receiver
    Browser <-->|"localhost:8090 port-forward"| Receiver
    Receiver -->|"fixed instant queries for user chat"| Prometheus
    KeySecret -. "optional provider credential" .-> Receiver
  end

  Ollama["Optional separately hosted Ollama endpoint<br/>chat only"]
  Model["Configured Ollama model"]
  Ollama -->|"loads for inference"| Model
  Receiver -. "only after a chat question" .-> Ollama

  HostedLLM["Optional hosted LLM API<br/>OpenAI / Gemini / compatible"]
  Receiver -. "optional alert summary" .-> HostedLLM
```

Prometheus supplies the history used by the trend predictor; the predictor exports forecasts, and Prometheus evaluates both forecast and direct-threshold rules. Alertmanager sends alert events to the receiver. Chat requests separately query fixed Prometheus signals and read-only Kubernetes API state (including bounded logs for suspect pods), then send that context to Ollama; there is no chatbot model call on alert delivery. The dashboard is ClusterIP-only and is accessed locally with `kubectl port-forward`.

The dashboard is unauthenticated and must not be exposed publicly. The chatbot's RBAC is read-only but cluster-wide, including container-log access; the model sees the bounded context for each question. Ollama must be reachable privately from the receiver; a loopback-only service on the host is not reachable as `localhost` from a pod. Model inference consumes host resources and can incur cloud charges if hosted on paid infrastructure. The assistant is an aid, not automated remediation: independently verify diagnoses and review sensitive data handling before enabling it.
