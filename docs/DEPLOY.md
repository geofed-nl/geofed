# Running geofed under one domain

This guide puts the whole federation under one domain, for example `geofed.nl`. Each node's name follows the tree:

| Name | Node | Run by |
|---|---|---|
| `geofed.nl` | `nederland`, the root | you |
| `noord-brabant.geofed.nl` | `noord-brabant` | you, or a province you trust |
| `vught.noord-brabant.geofed.nl` | `vught` | Gemeente Vught, or whoever runs it for them |

You keep the DNS for the domain. To hand a name to another operator, you add one DNS record. That operator runs the node on their own server, and their node gets its own HTTPS certificate.

## Why the domain is the anchor of trust

When `GEOFED_DOMAIN` is set:

- **A parent finds each child by name.** It calls `vught` at `vught.<its own name>`. It never uses an address that gossip or a form supplies. Anyone can start a node and call it `vught`, but only the server that `vught.noord-brabant.geofed.nl` points to gets asked. You control where that name points.
- **Gossip is checked.** Gossip about a node is believed only if its address lies under the domain and starts with the node's id: `https://vught.noord-brabant.geofed.nl` for `vught`. Other gossip is ignored.
- **A node must live at its name.** A node refuses to start if its `GEOFED_URL` doesn't fit, so a configuration mistake shows up at once.
- **Every node needs a password to make changes.** See [Passwords](#passwords). Without one, a node refuses every change. Searching and reading stay public.

To take a name back from an operator, delete or change the DNS record.

## 1. DNS: one record per node (you)

Add the records in your DNS provider for `geofed.nl`:

```
; the root, on your own server
geofed.nl.                         A      203.0.113.10
geofed.nl.                         AAAA   2001:db8::10

; a province you run yourself, on the same server
noord-brabant.geofed.nl.           CNAME  geofed.nl.

; a crawl node run by someone else: point the name at their server
vught.noord-brabant.geofed.nl.     CNAME  zoeken.vught.nl.
; or, if they give you an IP address:
; vught.noord-brabant.geofed.nl.   A      198.51.100.7
```

- Use a CNAME when the operator has their own hostname. They can then move servers without asking you.
- The apex (`geofed.nl`) cannot be a CNAME. Use A/AAAA there.
- Some DNS providers allow at most one level in a single record name. Nested names like `vught.noord-brabant` are normal DNS; type the full name.
- Optionally, you can delegate a whole province with an `NS` record (`noord-brabant.geofed.nl. NS ns1.provincie…`). The province then hands out the names of its crawl nodes itself. Only do this for an operator you trust with every name below theirs.

Tell the operator three things: their node id (`vught`), their full name (`vught.noord-brabant.geofed.nl`), and the domain (`geofed.nl`).

## 2. Run a node (each operator)

There is a ready-made repository for each node type. The operator picks the one that fits:

| Repository | Node type | Under it |
|---|---|---|
| [geofed-nl/crawl-node](https://github.com/geofed-nl/crawl-node) | crawl node: indexes the websites of one area (a gemeente) | nothing: the lowest level |
| [geofed-nl/aggregate-node](https://github.com/geofed-nl/aggregate-node) | aggregate node: no index, asks the nodes below it (a province, the country) | crawl nodes and other aggregate nodes |

Both run the same image, `ghcr.io/geofed-nl/geofed`, behind Caddy, which requests the Let's Encrypt certificate and renews it automatically.

The operator needs a server with Docker and ports 80 and 443 open to the internet. No region file is needed: the node starts empty.

```bash
git clone https://github.com/geofed-nl/crawl-node.git && cd crawl-node
cp .env.example .env
```

In `.env`, set:

```
GEOFED_HOST=vught.noord-brabant.geofed.nl
GEOFED_DOMAIN=geofed.nl
GEOFED_ADMIN_PASSWORD=<at least 10 characters>
```

Under a domain, the node id (`vught`) and the parent (`noord-brabant.geofed.nl`) follow from `GEOFED_HOST`. Then:

```bash
docker compose up -d
```

## 3. Set it up and join (each operator)

Open `https://vught.noord-brabant.geofed.nl`, click **Inloggen**, and go to **Instellingen**:

1. **Gebied:** upload the outline as GeoJSON (for example from PDOK), or draw it on the map. Until this is done, the node stays out of the federation and refuses documents and crawls. A banner says so.
2. **Naam** and **Beheerder:** the node's name and who runs it. The contact details also go into the crawler's User-Agent.
3. **Federatie:** shows the node type and its parent.

Once the outline is saved, the node gossips with its parent and asks to join:

- **Under a domain,** the parent adds it by itself. The DNS record you made is the permission.
- **Without a domain,** the operator enters the parent's address under **Federatie**. The parent's operator sees the request on its status page under **Aanmeldingen** and clicks **Toevoegen** or **Weigeren**.

Only an aggregate node can be a parent. A crawl node refuses children, and a node can't choose a crawl node as its parent.

A removed or declined node doesn't come back by itself. To include it later, add its id under **Regio toevoegen** on the status page.

Then add websites under **Index**.

Without Docker, it's the same with `uvicorn geofed.server:app --host 127.0.0.1 --port 8000`, the same environment variables (`GEOFED_ROLE=crawl` or `aggregator`), and any reverse proxy that does HTTPS.

## Passwords

Each node has its own password. Only its operator knows it.

- **Set or change it** with `python -m geofed.admin set-password --data <data dir>`. A running node picks up the change without a restart, and every logged-in session ends.
- **Or set it from the environment** with `GEOFED_ADMIN_PASSWORD`. That wins over the file and suits secrets managers. Use at least 10 characters.
- **The password is stored** as a salted PBKDF2 hash in `admin.json` in the data dir, readable only by its owner.

How a login works:

- **In the browser:** **Inloggen** sets a session cookie for 12 hours. It is HTTP-only, SameSite=Strict, and Secure on https.
- **Scripts and the command-line crawler** send the password as a bearer token. For the crawler, set `GEOFED_NODE_PASSWORD`:

```bash
GEOFED_NODE_PASSWORD='…' python -m geofed.crawler crawl crawl/vught.json --node https://vught.noord-brabant.geofed.nl
```

**Public:** searching, the map, the status page, the contact page, and reading the crawl list and settings.

**Needs a login:**

- changing the crawl list, the settings, the region or the child regions;
- adding or removing documents;
- the address lookups (`/geo/…`), because they use the node's Nominatim quota.

## Checklist for a new crawl node

1. You: add `vught.noord-brabant.geofed.nl` (CNAME or A) and send the operator the name and domain.
2. Operator: copy [geofed-nl/crawl-node](https://github.com/geofed-nl/crawl-node), fill in `.env`, and run `docker compose up -d`.
3. Operator: log in, set the outline, the name and the contact details.
4. The node joins `noord-brabant` by itself. Check it on the status page of `https://noord-brabant.geofed.nl`.
5. Operator: add websites under **Index**.

## Limits

- **Let's Encrypt** issues at most 50 new certificates per registered domain per week. That counts all names under `geofed.nl`, so bring a few hundred crawl nodes online over several weeks. Renewals don't count.
- **A child's name sits directly under its parent's name.** To move a crawl node to another parent, give it a new name under that parent.
- **Node-to-node search calls aren't authenticated.** HTTPS and the DNS names make sure a parent talks to the right child. The data they exchange is public anyway.

## Several nodes on one server (Docker Swarm, Portainer, Nginx Proxy Manager)

[deploy/portainer-stack.yml](../deploy/portainer-stack.yml) runs Nederland, Noord-Brabant and Vught as one Docker Swarm stack, deployed with Portainer, behind an existing Nginx Proxy Manager. The comments at the top of the file list the environment variables and the three proxy hosts to add. Each node keeps its own volume and password. The nodes find each other through their names, just as they would on separate servers.
