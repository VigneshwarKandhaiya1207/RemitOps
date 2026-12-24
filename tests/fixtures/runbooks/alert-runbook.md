# KubeNodeUnreachable

## Meaning

A node has not reported its status to the control plane for more than five minutes. The node
controller marks it unreachable and, after the eviction timeout, starts moving its workloads.

## Impact

Workloads on the node may be unavailable.

## Diagnosis

Check the node's conditions and the last time it reported:

```shell
# the Ready condition and its last heartbeat
oc get node "$NODE" -o jsonpath='{.status.conditions[?(@.type=="Ready")]}'
```

If the node is a virtual machine, check it in the provider's console before touching the
cluster. A node that is powered off cannot be fixed from the cluster side.

1. Confirm the node is unreachable and not just slow: run `oc get nodes` twice, a minute apart.
2. Check whether other nodes in the same zone are affected. A whole zone going unreachable points
   to the network or the provider, not the node.
3. Look for a recent change: a machine config rollout, a kernel update, or a certificate
   rotation. Each of these restarts the kubelet, and a kubelet that fails to come back leaves the
   node unreachable. Compare the time the node stopped reporting with the time of the last
   rollout, and read the kubelet journal on the node if you can still reach it through the
   provider's serial console, because the journal records why the kubelet failed to start, which
   is usually a certificate that has not been approved yet or a configuration file that the
   rollout left half written. If the certificate is pending, approve it and wait two minutes for
   the kubelet to report again.

### Kubelet logs

```shell
oc adm node-logs "$NODE" -u kubelet --tail=200
```

#### Older clusters

On clusters older than 4.10, read the journal through a debug pod instead.

## Mitigation

| Cause | Action |
| --- | --- |
| Pending kubelet certificate | Approve it with `oc adm certificate approve` |
| Powered-off machine | Start it from the provider's console |
| Failed rollout | Pause the machine config pool and roll back |
| Zone outage | Wait for the provider; do not drain the zone |
