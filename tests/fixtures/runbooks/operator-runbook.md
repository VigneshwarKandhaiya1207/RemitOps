---
title: Target Down
weight: 20
---

# TargetDown

## Meaning

One or more scrape targets have been unreachable for longer than the alert's `for` duration.

## Impact

Metrics from the target are missing, so alerts based on them cannot fire. This is a blind spot,
not an outage in itself.

## Diagnosis

Open the Targets page in the Prometheus UI and find the target's last error.

> A target that is down because its pod was deliberately scaled to zero is not a problem. Silence
> the alert for that job instead of fixing the target.

Common errors and what they mean:

- `connection refused`: the process is not listening on the scraped port.
- `context deadline exceeded`: the target answered too slowly; check its load.
- `server returned HTTP status 403 Forbidden`: the scrape lacks the token or the role it needs.

## Mitigation

Fix the target, then confirm the alert resolves on the next evaluation.
