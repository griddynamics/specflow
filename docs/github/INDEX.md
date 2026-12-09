# INDEX.md: table of contents of the GitHub integration specification

Each Specflow user connects their own GitHub account through the deployment's GitHub App. A project member connects
the project to GitHub as themselves (`PUT /projects/{pid}/integrations/github`,
[integrations-api.md](../mission-control/integrations-api.md)); any member then adds repositories that this account can
read to the project (Settings, tab GitHub), and every clone uses that member's account. The api clones each
repository once to check it (a task inside the api process) and keeps no copy of it, only the facts it read: branch,
head commit, file count, size. A later feature reads the repositories (knowledge build, agent tools); this one stops at
"the repository is clonable".

# oauth.md: the GitHub App, settings, connect and install flows, user access tokens, codes, log events
- [oauth.md](oauth.md)

# data-model.md: the tables github_connections and project_repositories, the migration (0007), row-level security
- [data-model.md](data-model.md)

# api.md: the connection routes, the project repository routes, shapes and error codes
- [api.md](api.md)

# clone.md: the clone check inside the api, the facts it records, retries and recovery
- [clone.md](clone.md)

# projects.md: the GitHub Projects plan destination: target, mapping, rules of a pass, permissions, codes
- [projects.md](projects.md)
