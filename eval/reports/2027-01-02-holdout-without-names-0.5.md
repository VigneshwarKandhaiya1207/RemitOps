# Retrieval and abstention evaluation

| Run | |
|---|---|
| Date (UTC) | 2027-01-02T09:13:10Z |
| Embedding model | text-embedding-3-small (1536 dimensions) |
| Chunker version | 5 |
| Chunking, as stored | `chunker=5;target=500;overlap=0.15;merge=100;code=1500;tokens=estimate` |
| Corpus generation | 12 |
| Source `kubernetes-debugging` | commit `1f2ee10414166b51c494e4a6fb90a74056c2b455` |
| Source `openshift-runbooks` | commit `dbe71e8ede3341f9db8714a91b4e6a04d587b527` |
| Source `prometheus-operator-runbooks` | commit `a685d14cf5128bb30e2bf935c3983decd772d885` |
| Retrieval settings | `top_k=8 k_candidates=50 rrf_k=60 weight_vector=1.0 weight_text=0.5 weight_text_without_names=0.5 min_relevance={'text-embedding-3-small': 0.5} min_sources=1` |
| Asked as | viewer, under row-level security, with no cache |

## Question sets

- **Retrieval:** 40 held-out questions over the three real sources (30 asked by symptom, 10 by name), used only to confirm a change chosen on the main set. Each names the document that answers it and quotes the answering sentences. Written by a model, reviewed by a person.
- **Abstention:** 24 operations questions on tools and services outside the corpus (message brokers, databases, cloud services, CI, service meshes), none answered by its documents. Written by a model, reviewed by a person.

## Retrieval

A question's rank is where the first chunk holding its anchored answer appears. Hit@k is the share ranked within k; MRR the mean of 1/rank; nDCG@8 binary.

| Mode | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|
| hybrid | 40 | 0.375 | 0.550 | 0.625 | 0.675 | 0.469 | 0.519 |
| vector | 40 | 0.525 | 0.625 | 0.625 | 0.700 | 0.582 | 0.610 |
| text | 40 | 0.175 | 0.225 | 0.225 | 0.325 | 0.215 | 0.240 |

### By source

| Mode | Source | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|---|
| hybrid | kubernetes-debugging | 13 | 0.308 | 0.538 | 0.692 | 0.692 | 0.428 | 0.493 |
| hybrid | openshift-runbooks | 14 | 0.286 | 0.500 | 0.571 | 0.571 | 0.399 | 0.442 |
| hybrid | prometheus-operator-runbooks | 13 | 0.538 | 0.615 | 0.615 | 0.769 | 0.585 | 0.627 |
| vector | kubernetes-debugging | 13 | 0.538 | 0.692 | 0.692 | 0.769 | 0.614 | 0.651 |
| vector | openshift-runbooks | 14 | 0.429 | 0.500 | 0.500 | 0.500 | 0.464 | 0.474 |
| vector | prometheus-operator-runbooks | 13 | 0.615 | 0.692 | 0.692 | 0.846 | 0.678 | 0.717 |
| text | kubernetes-debugging | 13 | 0.154 | 0.154 | 0.154 | 0.462 | 0.199 | 0.257 |
| text | openshift-runbooks | 14 | 0.143 | 0.286 | 0.286 | 0.286 | 0.214 | 0.233 |
| text | prometheus-operator-runbooks | 13 | 0.231 | 0.231 | 0.231 | 0.231 | 0.231 | 0.231 |

### By style

| Mode | Style | Questions | Hit@1 | Hit@3 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|---|
| hybrid | name | 10 | 0.800 | 1.000 | 1.000 | 1.000 | 0.883 | 0.913 |
| hybrid | symptom | 30 | 0.233 | 0.400 | 0.500 | 0.567 | 0.331 | 0.387 |
| vector | name | 10 | 0.900 | 1.000 | 1.000 | 1.000 | 0.950 | 0.963 |
| vector | symptom | 30 | 0.400 | 0.500 | 0.500 | 0.600 | 0.460 | 0.493 |
| text | name | 10 | 0.700 | 0.900 | 0.900 | 1.000 | 0.812 | 0.858 |
| text | symptom | 30 | 0.000 | 0.000 | 0.000 | 0.100 | 0.015 | 0.034 |

## Abstention

The evidence gate (S2-9) at the settings' threshold decides each question.

| Measure | Value |
|---|---|
| Should be refused | 24 |
| Refused | 31 |
| Refused correctly | 23 |
| Precision | 0.742 |
| Recall | 0.958 |
| Answerable answered | 32 of 40 |

## Mistakes

### Not found within the top 8

| Mode | Source | Style | Question |
|---|---|---|---|
| hybrid | kubernetes-debugging | symptom | kubectl cannot talk to the cluster at all and the control plane endpoint does not respond |
| hybrid | kubernetes-debugging | symptom | One worker shows as not ready and the pods that ran on it are gone |
| hybrid | kubernetes-debugging | symptom | The node agent keeps crashing on one machine; what happens to the pods there? |
| hybrid | kubernetes-debugging | symptom | Pods of my ordered, stateful workload have been in an unknown state for a long time |
| hybrid | prometheus-operator-runbooks | symptom | A node will soon be unusable because the credentials its agent uses to reach the control plane run out |
| hybrid | prometheus-operator-runbooks | symptom | Some nodes are missing the pod that should run on every node |
| hybrid | prometheus-operator-runbooks | symptom | Alerts reach the wrong receiver because our alert routers are not configured the same |
| hybrid | openshift-runbooks | symptom | A node went not ready and the health check of its node agent keeps failing |
| hybrid | openshift-runbooks | symptom | Many name lookups from our workloads fail because the names do not exist |
| hybrid | openshift-runbooks | symptom | Many requests coming in through the router return server errors |
| hybrid | openshift-runbooks | symptom | We can no longer see metrics from one of the log collector pods |
| hybrid | openshift-runbooks | symptom | Pods keep running an old image after an upgrade because new tags never arrive |
| hybrid | openshift-runbooks | symptom | Packets vanish inside the operating system's network stack on some nodes |
| vector | kubernetes-debugging | symptom | kubectl cannot talk to the cluster at all and the control plane endpoint does not respond |
| vector | kubernetes-debugging | symptom | One worker shows as not ready and the pods that ran on it are gone |
| vector | kubernetes-debugging | symptom | Pods of my ordered, stateful workload have been in an unknown state for a long time |
| vector | prometheus-operator-runbooks | symptom | A node will soon be unusable because the credentials its agent uses to reach the control plane run out |
| vector | prometheus-operator-runbooks | symptom | Some nodes are missing the pod that should run on every node |
| vector | openshift-runbooks | symptom | A node went not ready and the health check of its node agent keeps failing |
| vector | openshift-runbooks | symptom | Many name lookups from our workloads fail because the names do not exist |
| vector | openshift-runbooks | symptom | Many requests coming in through the router return server errors |
| vector | openshift-runbooks | symptom | We can no longer see metrics from one of the log collector pods |
| vector | openshift-runbooks | symptom | A large share of traffic between workloads is being refused by network rules |
| vector | openshift-runbooks | symptom | Packets vanish inside the operating system's network stack on some nodes |
| vector | openshift-runbooks | symptom | Network configuration changes are not applied because the cluster network controllers have no leader |
| text | kubernetes-debugging | symptom | kubectl cannot talk to the cluster at all and the control plane endpoint does not respond |
| text | kubernetes-debugging | symptom | One worker shows as not ready and the pods that ran on it are gone |
| text | kubernetes-debugging | symptom | The machine running the API server went down; do my running apps keep working? |
| text | kubernetes-debugging | symptom | The node agent keeps crashing on one machine; what happens to the pods there? |
| text | kubernetes-debugging | symptom | My service name resolves but connecting to its address gets nothing back |
| text | kubernetes-debugging | symptom | Traffic to my pods is being blocked by a rule inside the cluster |
| text | kubernetes-debugging | symptom | Pods of my ordered, stateful workload have been in an unknown state for a long time |
| text | prometheus-operator-runbooks | symptom | Metrics that our own scripts write on the nodes stopped showing up |
| text | prometheus-operator-runbooks | symptom | New pods take a very long time to start on one node |
| text | prometheus-operator-runbooks | symptom | Our monitoring may soon stop sending notifications because too many are waiting to go out |
| text | prometheus-operator-runbooks | symptom | Nobody can deploy new applications into one namespace any more |
| text | prometheus-operator-runbooks | symptom | Some scrape targets were silently dropped and their metrics are missing |
| text | prometheus-operator-runbooks | symptom | A node keeps switching between ready and not ready |
| text | prometheus-operator-runbooks | symptom | A node will soon be unusable because the credentials its agent uses to reach the control plane run out |
| text | prometheus-operator-runbooks | symptom | Monitoring cannot reach any of the network proxies that implement services on the nodes |
| text | prometheus-operator-runbooks | symptom | Some nodes are missing the pod that should run on every node |
| text | prometheus-operator-runbooks | symptom | Alerts reach the wrong receiver because our alert routers are not configured the same |
| text | openshift-runbooks | symptom | A node went not ready and the health check of its node agent keeps failing |
| text | openshift-runbooks | symptom | Memory use across all the control plane machines has stayed high for an hour |
| text | openshift-runbooks | symptom | Many name lookups from our workloads fail because the names do not exist |
| text | openshift-runbooks | symptom | Many requests coming in through the router return server errors |
| text | openshift-runbooks | symptom | We can no longer see metrics from one of the log collector pods |
| text | openshift-runbooks | symptom | A large share of traffic between workloads is being refused by network rules |
| text | openshift-runbooks | symptom | Pods keep running an old image after an upgrade because new tags never arrive |
| text | openshift-runbooks | symptom | One control plane machine has been near full CPU for over an hour and API calls are slow |
| text | openshift-runbooks | symptom | Packets vanish inside the operating system's network stack on some nodes |
| text | openshift-runbooks | symptom | Network configuration changes are not applied because the cluster network controllers have no leader |

### Abstention decisions not as expected

| Question | Expected | Decided | Best similarity |
|---|---|---|---|
| kubectl rejects my login token | answer | refuse | 0.479 |
| The machine running the API server went down; do my running apps keep working? | answer | refuse | 0.494 |
| Our monitoring may soon stop sending notifications because too many are waiting to go out | answer | refuse | 0.471 |
| Nobody can deploy new applications into one namespace any more | answer | refuse | 0.444 |
| Many name lookups from our workloads fail because the names do not exist | answer | refuse | 0.426 |
| Many requests coming in through the router return server errors | answer | refuse | 0.457 |
| A large share of traffic between workloads is being refused by network rules | answer | refuse | 0.458 |
| Pods keep running an old image after an upgrade because new tags never arrive | answer | refuse | 0.463 |
| Why does Cassandra warn about too many tombstones? | refuse | answer | 0.530 |
