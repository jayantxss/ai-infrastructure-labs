# AI infrastructure labs

A small Kubernetes demo combining a payment ledger with Prometheus-based resource forecasting and AI-assisted incident triage.

> **Demo only:** The ledger and dashboard have no authentication. Do not expose them publicly or use real payments, credentials, or personal data.

## What it does

- **Forecasts resource pressure:** A lightweight predictor uses Prometheus history to estimate threshold crossings for node memory/storage and ledger memory/storage. Prometheus alerts on forecasts and retains direct threshold alerts as a fallback. Forecasting is metric-based; it does not call an LLM.
- **Summarizes alerts (optional):** Alert summaries can use OpenAI, Gemini, or an OpenAI-compatible endpoint. The default provider is `none`.
- **Answers incident questions (optional):** A dashboard chatbot sends a user-submitted question and bounded Prometheus/Kubernetes context to a separately hosted Ollama endpoint. Chat is disabled by default; it does not run on alert delivery and cannot change cluster state.
- **Runs a demo ledger:** A Python HTTP API stores simulated accounts and transfers in SQLite.

Chat's optional Kubernetes integration has read-only, cluster-wide access to workload status, events, and bounded pod logs. Those logs may contain sensitive data; only enable chat with a trusted, private Ollama endpoint and restrict access to the unauthenticated dashboard. AI output is advisory and must be verified by an engineer.

## Quick start

Requires a Kubernetes cluster, `kubectl`, Helm, and Python 3.12+ for tests. The demo mode below mounts source code from ConfigMaps and pulls the upstream Python image; for other deployments, build and publish the images with the Dockerfiles and leave `source.enabled` off.

Install Prometheus, the ledger, and the incident monitor in the `monitoring` namespace:

```powershell
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack `
  --namespace monitoring `
  --values monitoring/kube-prometheus-stack-values.yaml

kubectl create configmap payment-ledger-code --namespace monitoring `
  --from-file=ledger --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install payment-ledger deploy/helm/payment-ledger `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true
kubectl apply --namespace monitoring --filename monitoring/ledger-alerts.yaml

kubectl create configmap incident-monitor-code --namespace monitoring `
  --from-file=monitor --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install incident-monitor deploy/helm/incident-monitor `
  --namespace monitoring `
  --set image.repository=python `
  --set image.tag=3.12-alpine `
  --set source.enabled=true
kubectl port-forward --namespace monitoring service/incident-monitor 8090:8090
```

Open [http://localhost:8090](http://localhost:8090). The dashboard and predictor work without an AI provider. Prometheus needs several minutes of samples before forecasts are available.

## Optional AI features

### Alert summaries

Choose `openai`, `gemini`, or `openai-compatible` with `llm.provider`. Set `llm.model`; for an OpenAI-compatible endpoint, also set `llm.baseUrl`. Store provider credentials in a Kubernetes Secret, not Helm values or source control:

```powershell
kubectl create secret generic llm-api-key --namespace monitoring `
  --from-literal=api-key="REPLACE_WITH_YOUR_KEY"
```

The chart uses the `llm-api-key` Secret by default. Ollama is not used for automatic alert summaries.

### Incident chatbot

Run Ollama at a private URL reachable from the receiver pod, then enable chat:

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

The chart grants the chatbot read-only Kubernetes access by default when enabled; disable it with `--set chat.kubernetesAccess.enabled=false` if only Prometheus context is wanted. The Ollama model is not deployed by this chart. In Kubernetes, `localhost` refers to the receiver pod, not the host.

## Development

```powershell
python -m unittest discover -s tests -v
promtool test rules monitoring/ledger-alerts.test.yaml
```

Key directories: `ledger/` (API), `monitor/` (predictor, receiver, dashboard, and AI integrations), `deploy/helm/` (charts), and `monitoring/` (Prometheus configuration and rules).
