# Retrieval and abstention evaluation

| Run | |
|---|---|
| Date (UTC) | 2027-01-01T19:05:17Z |
| Embedding model | text-embedding-3-small (1536 dimensions) |
| Chunker version | 5 |
| Chunking, as stored | `chunker=5;target=800;overlap=0.15;merge=100;code=1500;tokens=estimate;prefix=off` |
| Chunks read | 1,656 |
| Heading prefix | not embedded; full text still indexes the headings |
| Corpus generation | 69709 |
| Source `kubernetes-debugging` | commit `1f2ee10414166b51c494e4a6fb90a74056c2b455` |
| Source `openshift-runbooks` | commit `dbe71e8ede3341f9db8714a91b4e6a04d587b527` |
| Source `prometheus-operator-runbooks` | commit `a685d14cf5128bb30e2bf935c3983decd772d885` |
| Retrieval settings | `top_k=8 k_candidates=50 rrf_k=60 weight_vector=1.0 weight_text=1.0 min_relevance={'text-embedding-3-small': 0.5} min_sources=1` |
| Asked as | viewer, under row-level security, with no cache |

## Question sets

- **Retrieval:** 60 questions over the three real sources, 20 each (10 asked by name, 10 by symptom). Each names the document that answers it and quotes the answering sentences. Written by a model, reviewed by a person.
- **Abstention:** 24 operations questions on tools and services outside the corpus (message brokers, databases, cloud services, CI, service meshes), none answered by its documents. Written by a model, reviewed by a person.

## Retrieval

A question's rank is where the first chunk holding its anchored answer appears. Hit@k is the share ranked within k; MRR the mean of 1/rank; nDCG@8 binary.

| Mode | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|
| hybrid | 60 | 0.383 | 0.600 | 0.750 | 0.833 | 0.523 | 0.598 |
| vector | 60 | 0.433 | 0.717 | 0.800 | 0.833 | 0.583 | 0.645 |
| text | 60 | 0.150 | 0.250 | 0.300 | 0.450 | 0.229 | 0.281 |

### By source

| Mode | Source | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|---|
| hybrid | kubernetes-debugging | 20 | 0.450 | 0.550 | 0.800 | 0.800 | 0.543 | 0.605 |
| hybrid | openshift-runbooks | 20 | 0.450 | 0.700 | 0.800 | 0.900 | 0.590 | 0.666 |
| hybrid | prometheus-operator-runbooks | 20 | 0.250 | 0.550 | 0.650 | 0.800 | 0.436 | 0.524 |
| vector | kubernetes-debugging | 20 | 0.450 | 0.600 | 0.650 | 0.700 | 0.541 | 0.580 |
| vector | openshift-runbooks | 20 | 0.500 | 0.750 | 0.800 | 0.850 | 0.627 | 0.682 |
| vector | prometheus-operator-runbooks | 20 | 0.350 | 0.800 | 0.950 | 0.950 | 0.580 | 0.672 |
| text | kubernetes-debugging | 20 | 0.250 | 0.350 | 0.450 | 0.750 | 0.371 | 0.459 |
| text | openshift-runbooks | 20 | 0.150 | 0.300 | 0.350 | 0.400 | 0.236 | 0.276 |
| text | prometheus-operator-runbooks | 20 | 0.050 | 0.100 | 0.100 | 0.200 | 0.080 | 0.107 |

### By style

| Mode | Style | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|---|
| hybrid | name | 30 | 0.600 | 0.667 | 0.767 | 0.867 | 0.662 | 0.710 |
| hybrid | symptom | 30 | 0.167 | 0.533 | 0.733 | 0.800 | 0.385 | 0.487 |
| vector | name | 30 | 0.500 | 0.867 | 0.933 | 0.933 | 0.686 | 0.748 |
| vector | symptom | 30 | 0.367 | 0.567 | 0.667 | 0.733 | 0.480 | 0.541 |
| text | name | 30 | 0.267 | 0.433 | 0.467 | 0.533 | 0.357 | 0.400 |
| text | symptom | 30 | 0.033 | 0.067 | 0.133 | 0.367 | 0.101 | 0.162 |

## Abstention

The evidence gate (S2-9) at the settings' threshold decides each question.

| Measure | Value |
|---|---|
| Should be refused | 24 |
| Refused | 26 |
| Refused correctly | 22 |
| Precision | 0.846 |
| Recall | 0.917 |
| Answerable answered | 56 of 60 |

## Mistakes

### Not found within the top 8

| Mode | Source | Style | Question |
|---|---|---|---|
| hybrid | prometheus-operator-runbooks | name | What is the Watchdog alert for? |
| hybrid | prometheus-operator-runbooks | name | How do I mitigate KubeQuotaExceeded? |
| hybrid | prometheus-operator-runbooks | name | What is the impact of KubeClientCertificateExpiration? |
| hybrid | prometheus-operator-runbooks | symptom | Our app stopped scaling out even though the load keeps rising |
| hybrid | kubernetes-debugging | symptom | I created a Service for my running pods but requests to it get no response |
| hybrid | kubernetes-debugging | symptom | My pod stays Pending because no node has room for it |
| hybrid | kubernetes-debugging | symptom | A pod that asks for dedicated CPUs and memory is rejected by the node it was placed on |
| hybrid | kubernetes-debugging | symptom | I want to run one service on my laptop while it talks to the rest of the remote cluster |
| hybrid | openshift-runbooks | name | What happens when CephClusterNearFull fires? |
| hybrid | openshift-runbooks | symptom | A node does not finish rebooting after a machine configuration change |
| vector | prometheus-operator-runbooks | name | What is the Watchdog alert for? |
| vector | kubernetes-debugging | symptom | My Service exists but has no pods behind it |
| vector | kubernetes-debugging | symptom | A pod cannot reach itself through its own Service IP |
| vector | kubernetes-debugging | symptom | My pod stays Pending because no node has room for it |
| vector | kubernetes-debugging | symptom | A pod was scheduled to a worker but never starts running there |
| vector | kubernetes-debugging | symptom | A pod that asks for dedicated CPUs and memory is rejected by the node it was placed on |
| vector | kubernetes-debugging | symptom | I want to run one service on my laptop while it talks to the rest of the remote cluster |
| vector | openshift-runbooks | name | What happens when CephClusterNearFull fires? |
| vector | openshift-runbooks | symptom | Red Hat support can no longer see our cluster's health data |
| vector | openshift-runbooks | symptom | The component that orchestrates cluster updates has stopped reporting metrics |
| text | prometheus-operator-runbooks | name | What does the KubePodCrashLooping alert mean? |
| text | prometheus-operator-runbooks | name | What is the InfoInhibitor alert used for? |
| text | prometheus-operator-runbooks | name | What triggers KubeHpaMaxedOut? |
| text | prometheus-operator-runbooks | name | When does KubeletTooManyPods fire? |
| text | prometheus-operator-runbooks | name | How do I mitigate KubeQuotaExceeded? |
| text | prometheus-operator-runbooks | name | What is the impact of KubeClientCertificateExpiration? |
| text | prometheus-operator-runbooks | name | What usually causes ConfigReloaderSidecarErrors? |
| text | prometheus-operator-runbooks | name | What does KubeDaemonSetRolloutStuck mean? |
| text | prometheus-operator-runbooks | symptom | Connections on one node are being dropped and its connection tracking table is nearly full |
| text | prometheus-operator-runbooks | symptom | TLS handshakes fail on one node because its time is wrong |
| text | prometheus-operator-runbooks | symptom | Applications on one node cannot reach other services and its network card reports errors on incoming traffic |
| text | prometheus-operator-runbooks | symptom | Prometheus cannot compact its data blocks |
| text | prometheus-operator-runbooks | symptom | A container sits in the Waiting state for a long time and never starts |
| text | prometheus-operator-runbooks | symptom | We changed our StatefulSet but its pods still run the old version |
| text | prometheus-operator-runbooks | symptom | A node runs so many pods that it is getting slow |
| text | prometheus-operator-runbooks | symptom | Our app stopped scaling out even though the load keeps rising |
| text | kubernetes-debugging | name | How do I pick a container with kubectl exec when the pod has several? |
| text | kubernetes-debugging | name | What are ephemeral containers useful for? |
| text | kubernetes-debugging | symptom | I created a Service for my running pods but requests to it get no response |
| text | kubernetes-debugging | symptom | A pod that asks for dedicated CPUs and memory is rejected by the node it was placed on |
| text | kubernetes-debugging | symptom | I want to run one service on my laptop while it talks to the rest of the remote cluster |
| text | openshift-runbooks | name | What does CoreDNSErrorsHigh mean? |
| text | openshift-runbooks | name | What is the impact of ImageRegistryStorageFull? |
| text | openshift-runbooks | name | What is the NodeWithoutOVNKubeNodePodRunning alert? |
| text | openshift-runbooks | name | What happens when CephClusterNearFull fires? |
| text | openshift-runbooks | symptom | A node does not finish rebooting after a machine configuration change |
| text | openshift-runbooks | symptom | The cluster upgrade is stuck because a node cannot be drained |
| text | openshift-runbooks | symptom | One storage disk on a host has stopped responding |
| text | openshift-runbooks | symptom | Only one storage monitor pod is still running |
| text | openshift-runbooks | symptom | Red Hat support can no longer see our cluster's health data |
| text | openshift-runbooks | symptom | System services on a node use more memory than the kubelet set aside for them |
| text | openshift-runbooks | symptom | The component that orchestrates cluster updates has stopped reporting metrics |
| text | openshift-runbooks | symptom | A persistent volume in a system namespace is running out of inodes |

### Abstention decisions not as expected

| Question | Expected | Decided | Best similarity |
|---|---|---|---|
| What is the Watchdog alert for? | answer | refuse | 0.453 |
| A pod was scheduled to a worker but never starts running there | answer | refuse | 0.437 |
| I want to run one service on my laptop while it talks to the rest of the remote cluster | answer | refuse | 0.494 |
| When is AuditLogError triggered? | answer | refuse | 0.494 |
| Why does Cassandra warn about too many tombstones? | refuse | answer | 0.525 |
| How do I increase the upload size limit of the NGINX Ingress Controller? | refuse | answer | 0.511 |
