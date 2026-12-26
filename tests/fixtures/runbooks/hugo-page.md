---
title: Debug a Pending Pod
content_type: task
weight: 10
---

<!-- overview -->

A {{< glossary_tooltip text="Pod" term_id="pod" >}} stays `Pending` when the
{{< glossary_tooltip text="scheduler" term_id="kube-scheduler" >}} cannot place it on a node.

{{< feature-state for_k8s_version="v1.11" state="stable" >}}

## {{% heading "prerequisites" %}}

{{< include "task-tutorial-prereqs.md" >}} {{< version-check >}}

## Find out why

{{< note >}}
Events are kept for one hour by default.
{{< /note >}}

Describe the Pod and read its events:

{{< tabs name="describe" >}}
{{% tab name="kubectl" %}}
```shell
kubectl describe pod my-pod
```
{{% /tab %}}
{{% tab name="JSON" %}}
```shell
kubectl get events --field-selector involvedObject.name=my-pod -o json
```
{{% /tab %}}
{{< /tabs >}}

Read [Assign Pods to Nodes]({{< ref "./assign-pods-nodes.md" >}}) for the scheduling rules,
and use this manifest as a starting point:

{{% code_sample file="pods/pod-nginx.yaml" %}}

To write about a note in a page, use `{{</* note */>}}`.

## {{% heading "whatsnext" %}}

Read about the {{< glossary_tooltip text="kubelet" term_id="kubelet" >}} next.
