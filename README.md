# Hollow Agents — POC multi-agents sur Kubernetes

Des agents LLM autonomes qui tournent dans des pods et avancent sur des tâches, plus un
dashboard avec un kanban et une caverne où l'on voit les agents travailler.
Aucune CRD, aucun opérateur, aucune base de données : seulement des objets natifs.

| Concept           | Objet Kubernetes                   | Pourquoi |
|-------------------|------------------------------------|----------|
| Tâche             | `ConfigMap` (labels `kanban/*`)    | statut, rôle et assignee sont des **labels** → filtrables par label selector |
| Verrou de tâche   | `resourceVersion` de la ConfigMap  | concurrence optimiste : deux agents se disputent une tâche → l'un reçoit 409 |
| Agent vivant      | `Lease` (coordination.k8s.io)      | heartbeat toutes les 10 s, annotations = état (thinking/working/sleeping…), ownerReference vers le pod |
| Rôle / pool       | `Deployment` par rôle              | `replicas` = nombre d'agents, réglé dans `k8s/agents.yaml` ou par `kubectl scale` |
| Config LLM        | `ConfigMap` + `Secret`             | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, modèle, nb max d'étapes |

```
 humain ──► dashboard ──► ConfigMap task-xxxx (status=todo, role=planner)
                               │
     agent-planner  ── claim ──┘  découpe → crée N tâches role=worker
     agent-worker ×3 ─ claim ──►  outils (shell, fichiers) → status=review
     agent-reviewer ─ claim ──►   done  ou  renvoi en todo avec commentaire
                               │
             Lease agent-<pod> ◄── heartbeat + état ──► caverne animée
```

## Les rôles

- **planner** prend les tâches `todo` de rôle `planner`, les découpe en sous-tâches `worker`, puis passe en `done`.
- **worker** prend les tâches `todo` de rôle `worker`, travaille avec les outils, puis passe la tâche en `review` (ou `blocked`).
- **reviewer** prend les tâches en `review` sans assignee : il valide (`done`) ou renvoie en `todo`.

Tous les agents peuvent créer des tâches (`create_task`). C'est ce qui fait le multi-agent :
ils se coordonnent uniquement par le board, comme une équipe humaine.

Outils disponibles pour le LLM : `run_shell`, `write_file`, `read_file`, `list_tasks`,
`create_task`, `comment`, `finish`. Le mode est **auto** : aucune validation humaine.

Robustesse : si un pod meurt, son Lease expire. Un autre agent remet sa tâche en `todo`
dans les 30 s qui suivent (`requeue_orphans`). Sur SIGTERM, l'agent rend sa tâche proprement.

## Démarrage

Prérequis : un cluster (kind, k3d, k3s, minikube…) et un endpoint **compatible OpenAI avec tool
calling**. Les agents n'utilisent que deux variables, lues directement par le SDK `openai` :

- `OPENAI_BASE_URL` (ConfigMap `llm-config`), par exemple `http://vllm.inference.svc:8000/v1`
- `OPENAI_API_KEY` (Secret `llm-secret`)

Le modèle se choisit avec `LLM_MODEL`, dans la même ConfigMap.

```bash
# 1. image
docker build -t hollow-agents:dev .
kind load docker-image hollow-agents:dev            # ou: k3d image import / minikube image load

# 2. renseigner OPENAI_BASE_URL et LLM_MODEL (k8s/base.yaml, ConfigMap llm-config)
#    et la clé dans le Secret llm-secret, ou directement :
#    kubectl -n hollow-agents create secret generic llm-secret \
#      --from-literal=OPENAI_API_KEY=... --dry-run=client -o yaml | kubectl apply -f -

# 3. déployer
kubectl apply -k k8s/
kubectl -n hollow-agents port-forward svc/dashboard 8080:80
open http://localhost:8080
```

Créer une tâche sans dashboard (c'est juste une ConfigMap) :

```bash
kubectl -n hollow-agents create configmap task-hello \
  --from-literal=title="Écrire un script qui compte les pods par namespace" \
  --from-literal=description="Livrable : le script bash dans le result" \
  --from-literal=created_by=human --from-literal=log='[]'
kubectl -n hollow-agents label configmap task-hello \
  app.kubernetes.io/part-of=hollow-agents kanban/type=task kanban/status=todo kanban/role=worker
```

Observer le système avec kubectl :

```bash
kubectl -n hollow-agents get cm -l kanban/type=task -L kanban/status,kanban/role,kanban/assignee
kubectl -n hollow-agents get lease -l kanban/type=agent -o custom-columns=\
AGENT:.spec.holderIdentity,STATE:.metadata.annotations.kanban/state,TASK:.metadata.annotations.kanban/task
kubectl -n hollow-agents logs -l app=agent -f --prefix
```

## Plages horaires de travail

Les agents ne prennent de nouvelles tâches que pendant leurs plages de travail, définies dans
la ConfigMap `work-schedule`. Ils la relisent toutes les 30 s, donc un `kubectl edit` suffit,
sans redémarrage.

```yaml
data:
  timezone: "Europe/Paris"
  default: "mon-fri 09:00-12:30,13:30-18:30"     # tous les rôles…
  reviewer: "mon-fri 10:00-17:00"                # …sauf ceux qui ont leur propre clé
  planner: "*"                                   # toujours disponible
```

- **Jours :** `mon`…`sun` ou `lun`…`dim`, sous forme de liste (`sat,sun`), d'intervalle (`mon-fri`, `ven-lun`) ou `*`.
- **Plages :** `HH:MM-HH:MM`, plusieurs séparées par des virgules. Une plage qui passe minuit
  (`22:00-06:00`) compte pour le jour où elle commence. `24:00` est accepté en fin de plage.
- **Plusieurs règles** se séparent par `;`, par exemple `mon-fri 09:00-18:00; sat 10:00-12:00`.
- **Valeurs spéciales :** vide ou `*` = 24/7, `off` = jamais.
- **Ordre de priorité :** clé du rôle, puis `default`, puis la variable d'env `WORK_HOURS`
  (fuseau `WORK_TZ`). Si rien n'est défini, l'agent travaille 24/7.
- **Config invalide :** l'agent l'écrit dans ses logs et garde la config précédente.

Hors plage, l'agent passe à l'état `offduty`. Dans la caverne, il dort près du feu, et sa bulle
indique l'heure de reprise. **Une tâche commencée est toujours terminée**, même si la plage se ferme
pendant le travail : on n'interrompt pas un agent au milieu d'une modification.

Les pods restent démarrés hors horaires (ils ne consomment presque rien en attente). Pour
libérer vraiment les ressources, il faudra un scale à 0 planifié, par exemple avec un CronJob ou KEDA (cron scaler).

## Dashboard

- Kanban à 5 colonnes, glisser-déposer, création de tâches, détail avec historique et résultat.
- Caverne : chaque agent est un petit scarabée mineur, avec une couleur par rôle.
  - au repos, il flâne autour du feu ; au bout d'une minute sans travail, il s'endort (zZ)
  - en réflexion ou au travail, il va à son poste : table des cartes (planner), forge (worker), observatoire (reviewer)
  - une bulle affiche sa dernière phrase ; au survol, on voit l'outil en cours ; au clic, on ouvre sa tâche
- Compteur d'agents vivants par rôle (lecture seule : le dashboard ne touche pas aux Deployments).
- `index.html?demo` (ou API injoignable) lance une **simulation locale**, pratique pour itérer sur le visuel.

Dev local du dashboard sur un cluster existant (utilise ton kubeconfig) :
```bash
pip install -r requirements.txt
cd app && NAMESPACE=hollow-agents uvicorn dashboard:app --reload --port 8080
```

## Limites du POC et pistes

- **Sécurité** : les agents exécutent du shell sans validation. Le pod est non-root, sans
  capabilities, et le RBAC est limité au namespace (ConfigMaps + Leases). Pour aller plus loin :
  une `NetworkPolicy` qui n'autorise que le LLM et l'API server, `automountServiceAccountToken`
  + un sidecar qui seul parle à l'API, et un runtime gVisor/Kata via une `RuntimeClass`.
- **Fichiers partagés** : chaque pod a son `emptyDir`. Pour qu'un reviewer voie les fichiers d'un
  worker, monte un PVC `ReadWriteMany` (NFS, CephFS, Longhorn RWX). Sur un cluster mono-nœud,
  un PVC `ReadWriteOnce` en local-path suffit. Ou fais travailler les agents dans un dépôt git
  (clone, branche par tâche, push) : c'est le plus propre pour du code.
- **Taille** : une ConfigMap fait 1 Mio maximum, et l'historique est tronqué à 60 entrées.
- **Polling** : les agents interrogent le board toutes les 5 s et le dashboard toutes les 2 s.
  L'étape suivante naturelle est un `watch` (informer) pour réagir instantanément.
- **Scale-to-zero** : un `CronJob`, ou KEDA avec un scaler `kubernetes-workload`, peut adapter
  le nombre de workers au nombre de ConfigMaps `kanban/status=todo`.
- **Passage à une CRD** : quand le POC sera validé, `Task` et `Agent` en CRD + un contrôleur
  donneront de la validation de schéma, des sous-ressources status et des `kubectl get tasks` lisibles.
