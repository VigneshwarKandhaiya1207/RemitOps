---
title: Example Operator Workloads On Workers
---

# ExampleOperatorWorkloadsOnWorkers

## Meaning

The operator's own pods run on worker nodes, where they compete with applications for CPU and
memory. They are meant to run on the infrastructure nodes.

## Diagnosis

Find the nodes the operator's pods run on:

```shell
kubectl get pods -n example-operator -o wide
```

The output is similar to this:

```
NAME                          READY   STATUS    NODE
example-operator-abcde        1/1     Running   worker-a
example-webhook-fghij         1/1     Running   worker-b
```

## Mitigation

1. Label the infrastructure nodes:

   ```shell
   kubectl label node infra-a node-role.kubernetes.io/infra=""
   ```

2. Check that every infrastructure node carries the label before going on.
3. Set the node placement on the operator's resource, so that its own pods are scheduled on the
   infrastructure nodes and the workloads it manages stay on the workers:

   ```yaml
   apiVersion: example.io/v1
   kind: ExampleOperator
   metadata:
     name: example
     namespace: example-operator
     labels:
       app.kubernetes.io/name: example-operator
       app.kubernetes.io/part-of: example-platform
   spec:
     infra:
       nodePlacement:
         nodeSelector:
           node-role.kubernetes.io/infra: ""
         tolerations:
         - key: node-role.kubernetes.io/infra
           operator: Exists
           effect: NoSchedule
         - key: node-role.kubernetes.io/infra
           operator: Exists
           effect: NoExecute
         affinity:
           podAntiAffinity:
             preferredDuringSchedulingIgnoredDuringExecution:
             - weight: 100
               podAffinityTerm:
                 topologyKey: kubernetes.io/hostname
                 labelSelector:
                   matchLabels:
                     app.kubernetes.io/name: example-operator
     workloads:
       nodePlacement:
         nodeSelector:
           node-role.kubernetes.io/worker: ""
     resources:
       requests:
         cpu: 200m
         memory: 256Mi
       limits:
         cpu: "1"
         memory: 1Gi
     logLevel: info
   ```

   Then apply it:

   - On the command line:

     ```shell
     kubectl apply -f example-operator.yaml
     ```

   - In the console, open the resource, paste it into the YAML view and save it. The console
     checks the resource against its schema before saving, and shows any field it refuses.

4. Wait until every pod of the operator runs on an infrastructure node:

   ```shell
   kubectl get pods -n example-operator -o wide --watch
   ```
