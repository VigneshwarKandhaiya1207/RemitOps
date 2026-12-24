---
reviewers:
- reviewer-one
- reviewer-two
title: Debug Running Pods
content_type: task
weight: 40
---

<!-- overview -->

This page explains how to debug Pods that are running, or crashing, on a node.

{{< note >}}
Some of these steps need a recent version of the command-line tool.
{{< /note >}}

## Examining pod logs

First, look at the logs of the affected container:

```shell
kubectl logs ${POD_NAME} ${CONTAINER_NAME}
```

If the container has crashed before, read the previous container's logs:

```shell
kubectl logs --previous ${POD_NAME} ${CONTAINER_NAME}
```

## Debugging with an ephemeral container

Ephemeral containers are useful when the container has crashed or its image has no debugging
tools.

### Example

1. Create a pod for the example:

   ```shell
   kubectl run ephemeral-demo --image=registry.k8s.io/pause:3.1 --restart=Never
   ```

2. Add a debugging container and attach to it:

   ```shell
   kubectl debug -it ephemeral-demo --image=busybox:1.28 --target=ephemeral-demo
   ```

3. Delete the pod when you are done.
