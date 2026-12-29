---
title: Example Web Rollout Stuck
---

# ExampleWebRolloutStuck

## Meaning

A new version of the example web application has not become available within the expected
time after a rollout started.

## Mitigation

1. Check the rollout and the pods it created:

   ```console
   $ kubectl rollout status deployment/example-web -n example-web --timeout=60s
   Waiting for deployment "example-web" rollout to finish: 1 of 3 updated replicas are available...
   error: timed out waiting for the condition
   $ kubectl get pods -n example-web -l app.kubernetes.io/name=example-web
   NAME                           READY   STATUS             RESTARTS
   example-web-6c9f8d7b5d-abcde   0/1     CrashLoopBackOff   4
   example-web-7f6d5c4b3a-fghij   1/1     Running            0
   ```

2. Write the settings the new version expects, then restart it:

   ```bash
   kubectl create configmap example-web-settings \
     --namespace example-web \
     --from-literal=LOG_LEVEL=info \
     --dry-run=client -o yaml | kubectl apply -f -
   cat <<'EOF' > example-web-patch.yaml
   spec:
     template:
       metadata:
         annotations:
           example.io/restarted-by: runbook
   EOF
   kubectl patch deployment example-web -n example-web --patch-file example-web-patch.yaml
   ```

3. If the pods still fail, apply the full set of resources the application needs. Each document
   below is one resource:

   ```yaml
   apiVersion: v1
   kind: Namespace
   metadata:
     name: example-web
     labels:
       app.kubernetes.io/part-of: example-platform
   ---
   apiVersion: v1
   kind: ConfigMap
   metadata:
     name: example-web-scripts
     namespace: example-web
   data:
     # Run by the readiness probe; it must stay a single script.
     ready.sh: |
       #!/bin/sh
       set -eu
       test -f /var/run/example-web/started
       wget -q -O /dev/null http://localhost:8080/healthz
       wget -q -O /dev/null http://localhost:8080/ready
     drain.sh: |
       #!/bin/sh
       set -eu
       touch /var/run/example-web/draining
       sleep 15
   ---
   apiVersion: apps/v1
   kind: Deployment
   metadata:
     name: example-web
     namespace: example-web
     labels:
       app.kubernetes.io/name: example-web
       app.kubernetes.io/part-of: example-platform
   spec:
     replicas: 3
     revisionHistoryLimit: 5
     strategy:
       type: RollingUpdate
       rollingUpdate:
         maxSurge: 1
         maxUnavailable: 0
     selector:
       matchLabels:
         app.kubernetes.io/name: example-web
     template:
       metadata:
         labels:
           app.kubernetes.io/name: example-web
           app.kubernetes.io/part-of: example-platform
       spec:
         serviceAccountName: example-web
         terminationGracePeriodSeconds: 30
         securityContext:
           runAsNonRoot: true
           seccompProfile:
             type: RuntimeDefault
         containers:
         - name: web
           image: registry.example.io/example/web:2.4.1
           imagePullPolicy: IfNotPresent
           ports:
           - name: http
             containerPort: 8080
           - name: metrics
             containerPort: 9090
           envFrom:
           - configMapRef:
               name: example-web-settings
           resources:
             requests:
               cpu: 250m
               memory: 256Mi
             limits:
               cpu: "1"
               memory: 512Mi
           readinessProbe:
             exec:
               command: ["/bin/sh", "/scripts/ready.sh"]
             initialDelaySeconds: 5
             periodSeconds: 10
           livenessProbe:
             httpGet:
               path: /healthz
               port: http
             initialDelaySeconds: 15
             periodSeconds: 20
           lifecycle:
             preStop:
               exec:
                 command: ["/bin/sh", "/scripts/drain.sh"]
           volumeMounts:
           - name: scripts
             mountPath: /scripts
             readOnly: true
           - name: run
             mountPath: /var/run/example-web
         volumes:
         - name: scripts
           configMap:
             name: example-web-scripts
             defaultMode: 365
         - name: run
           emptyDir: {}
         affinity:
           podAntiAffinity:
             preferredDuringSchedulingIgnoredDuringExecution:
             - weight: 100
               podAffinityTerm:
                 topologyKey: kubernetes.io/hostname
                 labelSelector:
                   matchLabels:
                     app.kubernetes.io/name: example-web
         topologySpreadConstraints:
         - maxSkew: 1
           topologyKey: topology.kubernetes.io/zone
           whenUnsatisfiable: ScheduleAnyway
           labelSelector:
             matchLabels:
               app.kubernetes.io/name: example-web
   ---
   apiVersion: v1
   kind: Service
   metadata:
     name: example-web
     namespace: example-web
   spec:
     selector:
       app.kubernetes.io/name: example-web
     ports:
     - name: http
       port: 80
       targetPort: http
     - name: metrics
       port: 9090
       targetPort: metrics
   ---
   apiVersion: policy/v1
   kind: PodDisruptionBudget
   metadata:
     name: example-web
     namespace: example-web
   spec:
     minAvailable: 2
     selector:
       matchLabels:
         app.kubernetes.io/name: example-web
   ---
   apiVersion: autoscaling/v2
   kind: HorizontalPodAutoscaler
   metadata:
     name: example-web
     namespace: example-web
   spec:
     scaleTargetRef:
       apiVersion: apps/v1
       kind: Deployment
       name: example-web
     minReplicas: 3
     maxReplicas: 12
     metrics:
     - type: Resource
       resource:
         name: cpu
         target:
           type: Utilization
           averageUtilization: 70
     - type: Resource
       resource:
         name: memory
         target:
           type: Utilization
           averageUtilization: 80
     behavior:
       scaleDown:
         stabilizationWindowSeconds: 300
         policies:
         - type: Pods
           value: 1
           periodSeconds: 60
       scaleUp:
         stabilizationWindowSeconds: 0
         policies:
         - type: Percent
           value: 100
           periodSeconds: 30
   ```

4. Watch the rollout finish:

   ```shell
   kubectl rollout status deployment/example-web -n example-web --watch
   ```
