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

; a gemeente run by someone else: point the name at their server
vught.noord-brabant.geofed.nl.     CNAME  zoeken.vught.nl.
; or, if they give you an IP address:
; vught.noord-brabant.geofed.nl.   A      198.51.100.7
```

- Use a CNAME when the operator has their own hostname. They can then move servers without asking you.
- The apex (`geofed.nl`) cannot be a CNAME. Use A/AAAA there.
- Some DNS providers allow at most one level in a single record name. Nested names like `vught.noord-brabant` are normal DNS; type the full name.
- Optionally, you can delegate a whole province with an `NS` record (`noord-brabant.geofed.nl. NS ns1.provincie…`). The province then hands out the gemeente names itself. Only do this for an operator you trust with every name below theirs.

Tell the operator three things: their node id (`vught`), their full name (`vught.noord-brabant.geofed.nl`), and the domain (`geofed.nl`).

## 2. Run a node (each operator)

The operator needs:

- a server with Docker;
- ports 80 and 443 open to the internet;
- a GeoJSON file with the outline of their region, for example from PDOK (see the README).

Put three files in a folder:

**`Caddyfile`**. Caddy requests the Let's Encrypt certificate and renews it automatically:

```
vught.noord-brabant.geofed.nl {
    reverse_proxy geofed:8000
}
```

**`docker-compose.yml`**:

```yaml
services:
  geofed:
    build: https://github.com/<you>/geofed.git   # or: image: <your registry>/geofed
    restart: unless-stopped
    environment:
      GEOFED_DOMAIN: geofed.nl
      GEOFED_NODE_ID: vught
      GEOFED_URL: https://vught.noord-brabant.geofed.nl
      GEOFED_REGION: /region/vught.geojson
      GEOFED_SEEDS: https://geofed.nl,https://noord-brabant.geofed.nl
      # an aggregator lists the regions directly below it instead:
      # GEOFED_CHILDREN: s-hertogenbosch,vught,boxtel
    volumes:
      - data:/data
      - ./vught.geojson:/region/vught.geojson:ro
  caddy:
    image: caddy:2
    restart: unless-stopped
    ports: ["80:80", "443:443", "443:443/udp"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy-data:/data
volumes: { data: {}, caddy-data: {} }
```

**`vught.geojson`**: the region's outline.

Then start it and set the password:

```bash
docker compose up -d
docker compose exec geofed python -m geofed.admin set-password --data /data
```

Open `https://vught.noord-brabant.geofed.nl`, click **Inloggen**, and fill in **Instellingen**:

- the name;
- the contact details (they also go into the crawler's User-Agent);
- the outline, if it needs changing.

Then add websites under **Index**.

Without Docker, it's the same with `uvicorn geofed.server:app --host 127.0.0.1 --port 8000`, the same environment variables, and any reverse proxy that does HTTPS.

### The parent's side

The aggregator above the new node (`noord-brabant`) adds `vught` to its children:

1. Log in on its status page.
2. Under **Regio toevoegen**, enter the id `vught`. There is no address field: with a domain, the address follows from the id and the form shows it.

Or add the id to `GEOFED_CHILDREN` before the aggregator's first start.

The new node is searched from the root as soon as its name resolves and it answers over HTTPS.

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

## Checklist for a new gemeente

1. You: add `vught.noord-brabant.geofed.nl` (CNAME or A) and send the operator the id, name and domain.
2. Operator: create the three files, run `docker compose up -d`, and set the password.
3. Operator: check that `https://vught.noord-brabant.geofed.nl/federation/peers` works.
4. Parent: add `vught` as a child.
5. Operator: fill in the contact details and add websites.

## Limits

- **Let's Encrypt** issues at most 50 new certificates per registered domain per week. That counts all names under `geofed.nl`, so bring a few hundred gemeenten online over several weeks. Renewals don't count.
- **A child's name sits directly under its parent's name.** To move a gemeente to another parent, give it a new name under that parent.
- **Node-to-node search calls aren't authenticated.** HTTPS and the DNS names make sure a parent talks to the right child. The data they exchange is public anyway.
