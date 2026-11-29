# Farna Control SLO alerting (Farnalabs-operated only)

`farnalabs-slo-alerts.yml` provisions Grafana **unified alerting** rules for the
two SLOs defined in [`docs/observability.md`](../../docs/observability.md):

| SLO | Target | Error budget | Fast window | Slow window |
|---|---|---|---|---|
| Run success rate | 99.0% of runs succeed | 1.0% | 1h/5m at 14.4x (critical) | 6h/30m at 6.0x (warning) |
| Run queue wait | 95.0% of runs start within 50s | 5.0% | 1h/5m at 14.4x (critical) | 6h/30m at 6.0x (warning) |

Every rule carries `scope: farnalabs-operated`. These rules are for
`staging-control.farna.dev` and `control.farna.dev`; the product is self-hosted
and air-gap capable, and nothing here is required to run Modulo.

## Provisioning

Grafana reads alert rules from `/etc/grafana/provisioning/alerting`. Mount this
directory there (the bundled local stack mounts datasources and dashboards only,
so this is an operator step):

```yaml
# docker-compose.local.yml -> services.grafana.volumes
- ./configs/grafana/alerting:/etc/grafana/provisioning/alerting
```

The rules expect a Prometheus datasource with UID `prometheus`, matching
`configs/grafana/datasources/prometheus.yml`.

The exact PromQL is in the file, one `expr` per rule, and the metric names are
declared in `farna.otel_bridge.export.INSTRUMENT_REGISTRY`.
`backend/tests/architecture/test_dashboard_instruments.py` fails if a rule
queries an undeclared metric.
