# geofed: a geographically federated search engine

Search is organised like the country itself. **Crawl nodes** each hold the index of one municipality. **Aggregator nodes** (a province, the country) hold no documents: each lists the regions directly below it, and a search there asks all of them, live, every time. Nothing is cached or copied upwards. There is no central master. Nodes find each other through gossip.

```
  client ──► nederland (:8001)                aggregator: asks its children
                 │
                 ▼
             noord-brabant (:8002)            aggregator: asks its children
              ┌──┴───────────────┐
              ▼                  ▼
     s-hertogenbosch (:8003)   vught (:8004)  crawl node: inverted index + spatial grid
              └── phase 1: term stats, summed up the tree (global BM25)
                  phase 2: top-k per crawl node, merged at every level ──► ranked hits
```

## How it works

| Concern | Approach |
|---|---|
| **Node types** | A node with `GEOFED_CHILDREN` is an aggregator: it stores nothing and forwards searches to those child regions, which may be aggregators themselves (Nederland → Noord-Brabant → Vught). A node without children is a crawl node and keeps an index. |
| **Membership** | Gossip with heartbeat counters. Each round, a node pushes its view (including its children) to 3 random peers. A peer is *down* once its heartbeat stops rising (`GEOFED_FAIL_AFTER`). New nodes join through any seed. |
| **Writes** | Only a crawl node accepts documents, and only those located in its own municipality (or without a location). It does not pass documents on to other nodes, and aggregators refuse writes (`403`). So a crawl node's content is always crawled on that node: a province cannot crawl on its behalf. |
| **Search** | A crawl node searches only its own index; it never asks a higher level. An aggregator asks every child whose outline touches the query area (`bbox` or radius), each child does the same, and every level merges the top k of its children. |
| **Result cache** | Every crawl node has an index version (its start time and its number of writes since). It travels with gossip, and after every write the crawl node also pushes it up at once (`POST /federation/changed`, passed on by each aggregator; the write returns once the parents have heard, or after 2 s). A node keeps its answers in memory (LRU, `GEOFED_RESULT_CACHE` entries, at most 5 minutes), keyed by the query, its filters, `k`, `sort`, today's date and the versions of every crawl node it reaches. So a repeated search asks no one while nothing changed below, and asks again right after a write in any crawl node below. An answer with `partial` set is not kept. `/search` sends the key as `ETag`; with a matching `If-None-Match` it answers `304` without searching. |
| **Ranking** | Two-phase *DFS-then-fetch*: document frequencies are summed over every crawl node in the tree first, so each crawl node scores with the same global BM25 statistics and scores compare across municipalities. An optional `near=lat,lon` applies distance decay with a half-life (`half_life_km`). |
| **Word forms** | Words are indexed with their Dutch stem (the Snowball stemmer, until it changes no more, with a final z/v as s/f, so `markten` and `markt`, `fietsen` and `fiets`, `huizen` and `huis` share a stem) and compounds with their parts, split into words that are in at least 2 documents, with the linking s / e / en (`kerstmarkt` → `kerst`, `markt`; `adventszondag` → `advent`, `zondag`; `boekenkast` → `boek`, `kast`; up to three parts). These extra terms do not count in a document's length. A query word also matches its stem (weight 0.9), the compounds it is part of (0.6, so `markt` finds `kerstmarkt` and the middle of `kerstmarktkraam`), the parts of a query compound (0.6) and the compound it makes with the word next to it (0.8: `kerst markt` finds `kerstmarkt`, and `kerstmarkt` finds `kerst markt`). None of these ever gets a higher idf than the query word itself, so the exact word ranks first. Compounds are split with the words known when they are indexed; the memory index splits again with all of them at startup. |
| **Spelling** | A query word also matches indexed words with the same first letter that are one edit away (two from 8 letters; two neighbouring letters swapped count as one edit, `advnet` → `advent`) or sound the same in Dutch (ij/ei/y, au/ou, g/ch, sch/s, s/z, f/v, d/t/dt at the end, doubled letters: `weik` → `wijk`), at weight 0.8, when the word occurs nowhere or the variant is at least 10 times more common: then it is most likely a typo, even one that is on a page itself. A variant must be in at least 2 documents: a word seen once is often a typo too, so it is never offered as a correction (it is still found when typed). The whole tree's counts decide: crawl nodes look a little wider, and the top keeps only what holds for the whole federation. The likely variants go first (noisy channel): how common a variant is, against how likely the mistake is, where a Dutch confusion or a doubled letter costs half an edit and a key next to the right one three quarters; a name in a crawl node's region (its places, streets and the sites in its crawl list) counts as 10 times more common (`helvort` → `Helvoirt`). Compound words (`zondag` → `adventszondag`) are always added, at weight 0.5. |
| **Missed searches** | Every node counts the searches on it that found fewer than 3 results (words, no area), per day and per query, with the search made within a minute after it: the browser sends the missed query along with the next one (`prev`); the node never links searches itself and keeps nothing about who searched (no IP address, no account). Kept 30 days, at most 5000 new queries a day, in the node database. The operator sees them on the **Status** page under **Gemist**: a website to add, a name for **Plaatsen**, or a typo that was not corrected. The `/contact` page says what is counted. `tests/spelling_cases.txt` holds misspelling → intended pairs (add the ones the log shows); `tests/test_spelling_cases.py` searches each on a crawl node and reports precision and recall of the corrections (`pytest -s` shows them). |
| **Failure** | There are no copies: a crawl node that is down or does not answer is missing from the results. The response lists every crawl node that was asked in `nodes` and sets `partial`. |
| **Storage** | Per crawl node, one of two index backends with the same results. **memory** (default): an in-memory index with an append-only JSONL log, replayed and compacted at startup. **sqlite** (`GEOFED_INDEX=sqlite`): the index on disk in SQLite (Python's own, nothing to install), with small memory use and no replay; for large crawl nodes. It is compact: words, documents and buckets by integer id, each posting stored once, documents compressed (about 1.3 KB a document in the benchmark). An index file of an older layout is taken over once. Switching takes the stored documents over once. Both prune: a search walks each word's postings from the highest possible contribution down and stops once no unseen document can still reach the top k, so a word that is in nearly every document costs milliseconds, not a scan of the index (same hits and scores). News by newest and events by soonest are read in date order and stop at the top k. `scripts/bench_index.py` compares them. |

## Run it

One node:

```bash
pip install geofed                             # or: pipx install geofed ; from a checkout: pip install .
geofed serve --data ./data                     # a crawl node on http://127.0.0.1:8000
geofed serve --help                            # every flag; each sets a GEOFED_* variable (see Configuration)
```

`geofed serve` listens on this machine only; `--host 0.0.0.0` opens it to others (the Docker image does that). `--url` (the address other nodes reach it at) follows from `--host` and `--port` unless given. A flag wins over its environment variable. The other commands: `geofed crawl` (the crawler, below), `geofed admin set-password`, `geofed i18n build`, `geofed version`. Without installing, `python -m geofed ...` does the same.

A small federation and the checks:

```bash
pip install -r requirements.txt
python scripts/demo.py --keep --data ./data   # Nederland :8001, Noord-Brabant :8002, 's-Hertogenbosch :8003, Vught :8004
pytest -q tests
pip install "pyright[nodejs]==1.1.414" && pyright   # strict type check, as in CI (pyrightconfig.json)
```

Open any node in the browser: each shows its own region next to the logo and searches its own part of the tree.

Aggregator nodes have a **Status** tab (`/?view=status`): every region below them, checked live when the page loads and every 5 seconds after, with documents and response time per crawl node. There you also add, change and remove child regions. A child that is not running shows as offline; a child with a configured address is asked even before it joins the gossip. In the demo, Noord-Brabant also lists Boxtel, Sint-Michielsgestel, Heusden, Oisterwijk, Tilburg, Eindhoven, Breda, Helmond and Oss, which have no node yet.

Nodes by hand:
```bash
# a crawl node
geofed serve --host 0.0.0.0 --id vught --url http://10.0.0.5:8000 --region regions/vught.geojson \
  --seeds http://10.0.1.5:8000 --data ./data
# a province aggregate node above it
geofed serve --host 0.0.0.0 --id noord-brabant --url http://10.0.1.5:8000 --region regions/noord-brabant.geojson \
  --children vught,s-hertogenbosch
```

The outlines of Nederland, Noord-Brabant and 's-Hertogenbosch in `regions/` come from OpenStreetMap (simplified). An aggregator's outline is used for the map and to skip children outside a searched area.

## Example: the municipality Vught

The `vught` node holds everything located in the municipality of Vught (Vught, Cromvoirt, Helvoirt). To add another municipality, give it a crawl node with its outline and add its id to the province's `GEOFED_CHILDREN`.

### Filling it with every website relevant to Vught

```bash
# 1. replace the approximate outline with the official boundary (OSM, via Nominatim)
python -m geofed.crawler boundary crawl/vught.json

# 2. start the federation (includes the vught node on :8004)
docker compose up --build          # or: python scripts/demo.py --keep

# 3. find the websites located in the municipality, then review crawl/vught.seeds.json
python -m geofed.crawler discover crawl/vught.json

# 4. crawl and index into Vught's own node (the crawler refuses a province node or another crawl node)
python -m geofed.crawler crawl crawl/vught.json --seeds crawl/vught.seeds.json --node http://127.0.0.1:8004
#    dry run without a node:  ... --out vught-docs.jsonl
#    the first run writes crawl/vught.state.sqlite; later runs are incremental (--full ignores it)

# 5. between crawls: only check the RSS/Atom feeds for new articles (cheap, run it often)
python -m geofed.crawler news crawl/vught.json --node http://127.0.0.1:8004
```

Set `crawl.user_agent` in `crawl/vught.json` to include your own contact URL or email before crawling.

**Where the sites come from** (`geofed/crawler/discover.py`):
1. **OpenStreetMap**, via Overpass: every shop, school, club, church, restaurant or other feature *inside the boundary* that has a `website` tag. The feature's coordinates become the site's location.
2. **Wikidata**: items located in Vught (`P131`) that have an official website (`P856`).
3. **Seeds** in `crawl/vught.json`: vught.nl, Nationaal Monument Kamp Vught, Omroep Brabant's local pages for Vught, Helvoirt and Cromvoirt (crawled with a `scope`), and Wikipedia.
4. **Link discovery while crawling.** An unknown site linked from a relevant page is checked. If one of its pages shows a **Vught postcode** (5261–5264, 5266 Cromvoirt, 5268 Helvoirt) or **schema.org coordinates inside the boundary**, it is promoted to a local site and crawled in full. This catches local sites that aren't in OSM.

**What gets indexed:**
- Local sites: every page, up to `max_pages_per_site`.
- General websites (nos.nl, bd.nl): not crawled. Only their articles about the places in the node's region are looked up and kept (see *General websites* below).

**Where each page is placed**, in order of preference:
1. schema.org or `geo.position` coordinates on the page
2. the site's OSM or Wikidata coordinates, or the location found on its homepage
3. postcode, mapped to the centre of the village
4. place-name mention
5. centre of the municipality

The method is recorded as a `geo:*` tag.

**What a page becomes** (`geofed/crawler/extract.py`, `content.py`):
- **Main content only.** Navigation, headers, footers, sidebars, cookie bars and share buttons are stripped, and the block with the most text and the lowest link density is kept (Readability-style). A page that is mostly links (an overview, a homepage) is a **hub**: it is followed but its link lists are not indexed as text.
- **Events, one document each**, from schema.org JSON-LD or microdata, from repeated agenda "cards" on a listing page, or from a single event page. Each event carries its start, end, venue and status, and is placed by its own venue address (postcode, place name, coordinates), so an event in Oisterwijk on a Vught site is dropped. An agenda embedded in an `<iframe>` is crawled as its own site.
- **News**: an article with a publication date, recognised from `Article` JSON-LD, `article:published_time`, WordPress post markup, a date element in the article, a news-like URL, or its entry in the site's RSS/Atom feed.
- **Duplicate text**: lines that recur on many pages of a site (template text) are removed, near-identical pages (SimHash, ≤3 of 64 bits) are indexed once, and an event listed on several pages is indexed once.

**Smart recrawl** (`geofed/crawler/state.py`): the crawl state remembers per URL its ETag/Last-Modified, a content hash, its kind and the documents it produced.
- Conditional requests: unchanged pages answer `304`; pages with unchanged content are not re-indexed.
- Changed pages replace their documents; an event that disappeared from a page, or a page that is gone (404/410), is deleted from the index.
- Revisit policy (`crawl.revisit_hours`, in hours): hubs and feeds every run, news from the last 14 days every 6 h, older news every 90 days, upcoming events daily, past events yearly, other pages weekly.
- When the extractor improves (`EXTRACTOR_VERSION`), pages are reprocessed once.
- A crawl node keeps what it knows in one SQLite file, `node.sqlite` (in the folder of `GEOFED_SITES_FILE`, by default the data dir), with real columns rather than JSON: the websites and the documents each produced, removed websites, suggestions, and per website its pages (validators, hash, kind, dates, and `next_due`, when the revisit policy wants the page again, indexed), which documents each page produced, its feeds, hosts and robots.txt files, the addresses looked up, and the missed searches. It is saved incrementally: only what changed is written, by a writer thread, never on the event loop. The search index stays in its own file. The command line keeps the same tables in `<config>.state.sqlite`. Files from before (`sites.json`, `crawl.sqlite`, `geocache.json`, a `.state.json`) are taken over once; the JSON files are kept as `*.imported`.

**Politeness:**
- robots.txt is respected, including Crawl-delay (also with a fraction, `Crawl-delay: 0.5`). It is kept with the crawl state and used for 24 hours, then asked again with its validators; a refusal (401/403) is not kept.
- When a crawl fetches no page at all, the site list says why, from what went wrong most often: robots.txt forbids it, the site refuses the crawler (HTTP 401/403, on robots.txt or on its pages), Cloudflare's bot protection (403 from `server: cloudflare`), the domain name does not exist, the certificate is for another name or invalid, no answer, a timeout, the server breaking off, an HTTP error, or no HTML. When the start page fails because its certificate is for another name or its name does not exist, the crawler tries the same address with or without `www.` (its own certificate, checked as always, and its own robots.txt); if that works, the site list says which address to use. Nothing is done to get past a site's security.
- HTTP/2 where the server offers it, so requests to one host share a connection (`crawl.http2`, on by default).
- One request at a time per host, with `per_host_delay_s` between requests.
- `noindex` and `nofollow` are respected.
- Size and page limits apply, and social media hosts are skipped.

**The crawl list:** every crawl node holds one list of websites to crawl (in its node database, see above) and crawls them itself, with the `crawl` settings from `GEOFED_CRAWL_CONFIG`. Open the crawl node in the browser (Vught: http://127.0.0.1:8004) and go to the **Sites** tab. **Website toevoegen** and **Bewerken** open the same form, in a modal; only the address can't be changed when editing (remove the entry and add the other address). A node only manages and crawls its own list: an aggregator has none, and links from its status page lead to each crawl node's own Sites page.

Every entry is the same kind of thing, however it got into the list:
- added on the Sites tab;
- copied in **once** from the seeds of `GEOFED_CRAWL_CONFIG` and its `.seeds.json` (when the config's `name` is this node's id). After that the list is leading; the config is not read again;
- created for a website whose documents arrive from the command-line crawler.

**Addresses found while crawling:** a postal address on a website (schema.org `address`, an `<address>` element, or a Dutch address with a full postcode in the text, e.g. *Taalstraat 1, 5261 BD Vught*) is looked up with the node's address search. On a local site's home page or contact page it becomes the site's position (if it lies in the node's region) and its other pages follow; an event's venue street gives that event its spot. PO boxes and addresses outside the region are not used. Command-line crawls with `--node` use the node's lookup too.

**Positions only from clear evidence:** a page gets a point on the map only when something says where it is: its own coordinates, the site's pin, the website's own address, or an event venue. Otherwise it has no point and is about the node's **whole region**: it shows no dot on the map, says *hele gebied* in the results, and passes a `bbox` or radius filter whenever the region's outline meets it. Nothing is put at the region's centre for lack of a position. Data from before this rule was converted once at startup (`area_version` in the node database).

Each entry can be edited (name, page limit, path prefix, lokaal/regionaal, location), crawled, or removed; **Alles crawlen** crawls the whole list, a few sites at a time.
- **Lokale website** (default, `local: true`): the whole website is crawled and every page belongs to this node's region. A page without its own coordinates in the region goes to the site's pin, else to the website's own address (coordinates or postcode on its home page, or the same on several pages).
- **Algemene website** (`local: false`, e.g. nos.nl, bd.nl, Omroep Brabant): see *General websites* below.

**No crawl leaves its website.** Links from local websites to other websites are not followed. They're listed under **Voorgestelde websites** on the Index page, with the sites that link to them, to add or dismiss (`suggestions` in the list; social media and the like are never suggested).

### General websites

A general website writes about the whole country or region. It is not crawled. Its own search is usually closed to robots (NOS, BD and Omroep Brabant all disallow `/zoeken` in robots.txt), so candidates come from what the site publishes for machines ([geofed/crawler/lookup.py](https://github.com/geofed-nl/geofed/blob/main/geofed/crawler/lookup.py)):

1. its **news sitemap**, listed in robots.txt: recent articles (14 days) with title and keywords;
2. its **RSS/Atom feeds**, advertised on the home page;
3. optionally a **section page** for this region (the entry's scope, or the path of its URL, e.g. `omroepbrabant.nl/lokaal/vught`): every article it links to.

An article from the sitemap or a feed is a candidate when a strong place name is in its title, keywords or URL. Only candidates are fetched (at most 60 per lookup), and each is kept only if it is about the region by the place list. General websites are looked up daily, or as their website type says. Everything stays at region level: the articles are about the *hele gebied*, unless they carry their own coordinates or an event venue in the region.

### Place names

Each crawl node has a place list ([geofed/places.py](https://github.com/geofed-nl/geofed/blob/main/geofed/places.py)), edited under **Instellingen → Plaatsen**. For a region that is a municipality in the Netherlands, **Ophalen bij CBS en BAG** fills it from PDOK by `gemeentecode` (found by name, e.g. GM0865 for Vught):

- the gemeente and its BAG **woonplaatsen**: *strong*, unless the woonplaats name also exists elsewhere in the country;
- its CBS **wijken and buurten**: *weak*. CBS wording is cleaned ("Verspr huizen Brokkenbroek en Laar" → Brokkenbroek, Laar), and generic names (Centrum, Villapark) are dropped;
- the municipality's **postcodes** (PC4);
- its **street names** (BAG openbare ruimtes, from PDOK's Locatieserver). They are not used to place articles, but like the place names and the names of the sites in the crawl list, they are the preferred corrections for a misspelt search word.

The operator can change each name's strength (strong, weak, off) and add names of their own (Kasteel Maurick, IJzeren Man).

An article is about the region if any of these holds:
- a strong name is in its title or opening;
- strong names are mentioned at least 4 times, so a passing mention doesn't count;
- it gives a postcode of the region;
- a weak name is in its title or opening and a strong name appears anywhere.

Names match as whole words with Dutch endings ("Vughtse", "Vughtenaren"), but never inside other words: the *Vughterstraat* in Den Bosch is not Vught. Without a fetched list, only the region's own name counts.

A re-crawl removes pages that have disappeared. Removing an entry deletes its pages and **excludes** the site: the node refuses its documents, also from the command-line crawler, until you add it again or click *Weer toestaan*, which puts it back in the list with its earlier settings (crawl it again to fetch its pages). *Definitief verwijderen* forgets a removed site: no longer listed and no longer blocked.

**Name and region:** on the **Instellingen** tab (only for the logged-in operator: visitors don't see it, and its address asks for the password first) the node's name can be changed, and its outline edited on the map (drag a corner, click a midpoint to add one, right-click a corner to remove it) or replaced by uploading a GeoJSON file (Polygon, MultiPolygon, Feature or FeatureCollection; an upload opens in the editor first). The name is stored in the region's GeoJSON (`properties.name`), so gossip carries both to every node: the map, headers and status pages update by themselves. A crawl node then only accepts documents inside the new outline; documents already in its index stay. The change is saved as `region.geojson` in the data dir (or `GEOFED_REGION_OVERRIDE`) and wins over `GEOFED_REGION`, which stays the original that *Oorspronkelijk gebied herstellen* returns to.

**Owner and user agent:** on every node's **Instellingen** tab the owner enters contact details (contact person, organisation, e-mail, phone, website). They appear on the node's public `/contact` page and on the status page of the regions above it. On a crawl node the same tab sets the crawler's User-Agent; left empty it is built from the contact details, e.g. `geofed-crawler/0.1 (+https://www.vught.nl/zoeken; zoeken@vught.nl)` (without a website it links to the node's `/contact` page), and without contact details the crawl config's `user_agent` is used. A custom User-Agent must contain a URL or e-mail address. Crawls started on the node and command-line crawls with `--node` both send it. The `/contact` page also tells website owners how to block the crawler in robots.txt.

**Map colours:** under **Kleuren op de kaart** on the same tab, the operator sets one colour for the regions' outlines and one for the search results' dots. They are also used for the badge next to the logo and the dot before each result's region. Left unset, the theme's colours are used, a shade for light and one for dark; a colour set by hand is used in both. The node puts them in every page it serves (`<style id="node-colors">`, the CSS variables `--region` and `--hit`), so they need no extra request. The node also tells the federation its colours through gossip (`colors` in its digest, only `#rrggbb` values are kept), so an aggregator above it draws that node's region and its results in the node's own colours; a node without colours set is drawn in the aggregator's.

The settings are saved in `settings.json` in the data dir (or `GEOFED_SETTINGS_FILE`).

**Another municipality:** copy `crawl/vught.json` and change the boundary query, gazetteer (places, postcodes, aliases) and seeds. Then add a node with that region file.

The boundary, OSM and Wikidata data are © OpenStreetMap contributors (ODbL) and Wikidata (CC0).

## API

| Endpoint | |
|---|---|
| `POST /documents`, `POST /documents/bulk` (crawl nodes; documents located elsewhere are returned in `rejected`) | `{id?, title, body, url?, tags[], location?: {lat, lon}, kind?, date?, ends?, venue?}` |
| `POST /documents/delete` | `{ids: []}`, removes several documents everywhere |
| `DELETE /documents/{id}` | removes the document from the crawl node that holds it |
| `GET /search` | `q`, `kind=page\|news\|event`, `sort=relevance\|newest\|soonest`, `upcoming=true`, `past_events=true`, `bbox=minLon,minLat,maxLon,maxLat`, `lat`+`lon`+`radius_km`, `near=lat,lon`, `half_life_km`, `k`, `timeout`, `prev` (the missed search just before, see Missed searches). Answers with an `ETag` (also `etag` in the body; `cached: true` when it came from the result cache) and `304` on `If-None-Match` while nothing changed |
| `GET /federation/peers` | membership view: region, heartbeat, alive, doc count, data extent |
| `GET /federation/status` | this node and, on an aggregator, every region below it, checked live: `up`, `down` (with the error), `unknown` (never seen, no address) |
| `GET /children` | an aggregator's child regions; `POST` `{id, name?, url?}` adds or changes one, `DELETE /children/{id}` removes it (the child node and its data stay) |
| `GET /federation/route?lat=&lon=` | which crawl node stores documents at a point (`null` if none) |
| `GET /regions/{region}/sites` | the node's crawl list and the `excluded` sites. Only the node's own list (`{region}` must be the node itself; other regions get `403` with the right node's address). `POST` `{url, name?, osm?, tags?, profiles?, lat?, lon?, max_pages?, scope?, local?, crawl?}` adds an entry, `PATCH …/{id}` `{name?, osm?, tags?, profiles?, lat?, lon?, max_pages?, scope?, local?}` edits one (see Website types; `types` is still read as `profiles`), `POST …/{id}/crawl` crawls one, `POST …/sites/crawl` crawls them all, `DELETE …/{id}` removes one and its pages, `POST …/sites/include {url}` lifts an exclusion. Aggregators have no list. `suggestions`, `dismissed` and `excluded` (with how often visitors proposed each) only for the operator: visitors get the crawl list |
| `GET /settings` / `PUT /settings` | the owner's contact details `{name, organisation, email, phone, website}` and the crawler's `user_agent` (empty: generated); `GET` also returns the `effective_user_agent` and where it comes from |
| `GET /region` / `PUT /region` / `DELETE /region` | this node's own region: `{name, geojson, custom, vertices, polygons}`. `PUT {name?, geojson?}` renames and/or replaces the outline, checked first (polygons only, valid coordinates, at most 100 000 corners); `DELETE` returns to `GEOFED_REGION` |
| `GET /contact` | public page: who runs this node, the User-Agent it crawls with, how to block it, and what the missed-search log counts |
| `GET /admin/system` | for the operator (shown on **Instellingen → Systeem**): versions (geofed and the commit it was built from, Python, SQLite, libraries), storage (index backend, data dir and its files, documents), the process (uptime, memory, CPU time), searches since the start (how many from the result cache or `304`, median and p95 answer time), the federation (peers alive, children's p95) and, on a crawl node, websites, pages and running crawls |
| `GET /admin/missed?days=30&limit=100` | the searches here that found fewer than 3 results in the last days: `{days, since, few, queries: [{query, searches, zero, next: [{query, times}]}]}`, those that found nothing most often first |
| `GET /geo/reverse?lat=&lon=` | the street address at a spot, for showing where a site is. Looked up once (see `GEOFED_GEOCODER`: PDOK's Locatieserver in the Netherlands, else OpenStreetMap's Nominatim with the node's User-Agent, at most one request per second) and cached in the node database (an address for a year, "not found" for a week) |
| `GET /geo/search?q=` | an address typed on the Sites page → matching spots inside this node's region (same services, rules and cache; also used for addresses found while crawling) |
| `DELETE /regions/{region}/sites/excluded?url=` | forget a removed site: it is no longer listed nor blocked (`POST …/sites/include {url}` puts it back in the list instead) |
| `GET /places` / `PUT /places` | the place names of the node's region `{names: [{name, strength: strong\|weak\|off, source}], postcodes}`; `POST /places/fetch {code?}` fills them from CBS and BAG at PDOK |
| `POST /regions/{region}/sites/proposals` | public: a visitor proposes a website `{url, name?, note?}`. It joins the suggestions, marked as proposed by visitors and listed first, for the operator to add or turn down; nothing is fetched on a visitor's word. Answers `status`: `received` (new), `again` (proposed before: counted once more), `known` (turned down or removed before: it stays there, but the proposal is counted, with its note, and shown in Genegeerd or Uitgesloten), or `listed` (in the crawl list already, also as an alias of an entry). At most 30 new proposals an hour and 200 waiting (`429` beyond that); a filled-in hidden field (`website`) is thanked and dropped. Nothing about the visitor is kept |
| `GET /region/osm?q=` / `PUT /region/osm` | for the operator: the OSM administrative boundaries matching a name (`{boundaries: [{osm, name, description, rank}]}`, via Nominatim), and `PUT {osm: "relation/…"}` makes one the node's region (see OpenStreetMap import) |
| `POST /regions/{region}/sites/osm-import` | for the operator: the OSM import (see OpenStreetMap import). Answers `{at, places, websites, outside, sites, suggested_new, suggested, skipped, gone}`; the last one is also `osm_import` in `GET …/sites`. `502` when Overpass can't be reached |
| `POST /regions/{region}/sites/suggestions/dismiss` | `{host, reason?, note?}`: a suggested website that doesn't belong in the list, and why. `reason` is one of `broad` (too broad, not local), `brand` (a national or international brand), `elsewhere` (another municipality or region), `platform`, `webmaker` (web designer or hosting), `cookies` (cookie or tracking service), `cdn` (CDN or technical service), `dead` (not working or parked), `duplicate` (already in the list) or `other` (with a `note`). Dismissing it again changes the reason; `dismissed` lists it with `reason`, `note` and `at` |
| `GET /federation/parent` | the aggregator this node hangs under, and the state: `none`, `setup` (region not set yet), `waiting`, `requested` or `member`. `PUT {url}` asks to join (only an aggregator is accepted), `DELETE` leaves. Under a domain the parent follows from the name |
| `GET /children` → `requests` | nodes that asked to join this aggregator; `POST /children {id}` admits one, `POST /children/{id}/decline` turns it down |
| `GET /admin/session` | `{required, has_password, logged_in, domain, child_suffix}`: whether changes need a login here |
| `POST /admin/login` `{password}` / `POST /admin/logout` | start or end a browser session (cookie `geofed_admin`, 12 h). Scripts send `Authorization: Bearer <password>` instead |
| `GET /` | map UI (MapLibre + OpenFreeMap tiles): search with **All / News / Events** tabs (newest news first, upcoming events by date), regions, node status, and a **Sites** tab for hand-picked sites |

Example:
```bash
curl 'localhost:8001/search?q=kerst'                            # Nederland: asks every crawl node below it
curl 'localhost:8001/search?q=kerst&bbox=5.2,51.6,5.35,51.69'   # only the crawl nodes touching the box
curl 'localhost:8004/search?kind=event&upcoming=true&sort=soonest'  # Vught only
```

## Website types

A website in the crawl list is described the way [OpenStreetMap](https://www.openstreetmap.org) describes the place:

- **`osm`**: its OSM object, e.g. `node/123` (an openstreetmap.org link works too).
- **`tags`**: its OSM tags (at most 100), e.g. `amenity=doctors`, `healthcare=doctor` for a huisarts. The API takes them as an object or as text: one per line (a `;` then belongs to the value), or on one line separated by `;` (`"amenity=doctors; healthcare=doctor"`).

Discovery through Overpass and the OSM import fill in both, with all of the object's tags, as in OSM. **Toevoegen…** on an OSM suggestion opens the form with them filled in: with one place, its tags and its object; with several, the tags they share.

**Editing tags** (in the form for adding and editing a website) works like OpenStreetMap's editor:
- **As a list:** a key and a value per row, with a delete button per row. An empty row at the end adds a tag.
- **As text:** **Als tekst bewerken** shows one `key=value` per line. A `;` stays part of the value, as in OSM (`cuisine=french;wine_bar`).
- **Badges:** everyone sees what the place is, in words: the main tags translated (`shop=bakery` → "Bakker", `amenity=fire_station` → "Brandweer"), from `geofed/locales/<lang>/osm.json`. A value without a name of its own gets its key's word ("Winkel: fishing tackle"). The operator also sees the raw tags: hover over a badge, or over "+N" for the rest.

How a website is crawled is its **crawl type** (`profiles` in the API). What the place is decides it: the tags, from OpenStreetMap or set by hand. The operator can tick a crawl type by hand, and that wins. Crawl types are the operator's: visitors don't see them. The crawl list leaves `profiles`, `crawl_profiles`, `tag_profiles` and `contact_changes` out for visitors, and search results carry only `site_tags` (no `site_profiles`).

| Crawl type | Pages | Link depth | Visited first | Crawled again | Follows from the tags |
|---|---|---|---|---|---|
| `website` | 200 | 3 | news, agenda | every two weeks | `amenity=townhall`, `fire_station`, `police`, `school`, `library`, `community_centre`, `place_of_worship`, …; `office=government`, `association`, `foundation`, …; `club=*`, `sport=*` |
| `business` | 30 | 2 | contact and opening hours pages (all pages revisited weekly) | every week | `shop=*`, `craft=*`, `healthcare=*`, `amenity=restaurant`, `doctors`, …: any main tag that no other rule takes |
| `news` | 300 | 3 | news (fresh articles revisited after 3 h) | every day | `office=newspaper` |
| `events` | 200 | 3 | agenda (upcoming events revisited after 12 h) | every day | `amenity=theatre`, `cinema`, `arts_centre`, `events_venue`, …; `tourism=museum`, `gallery` |

- **Main tags:** `amenity`, `shop`, `craft`, `office`, `healthcare`, `tourism`, `leisure`, `club`, `sport`, `historic`, `emergency`. Other tags, such as `name` or `opening_hours`, are kept but don't decide the profile.
- **Set by hand:** a crawl type set by hand wins over the tags. Use this for a news site or an agenda, which OSM has no object for.
- **Several crawl types:** the site gets the most generous value of each setting and the links of every profile first.
- **No crawl type:** the node's defaults apply (50 pages, depth 3), and the site is only crawled when someone starts it.
- **Page limit:** a `max_pages` set on the site wins over its crawl type.
- **Re-crawling:** scheduled crawls are incremental: unchanged pages cost one cheap request, or none until their revisit time. A crawl that a restart cut off (queued or running at the time) is taken up again within five minutes of the node starting, also when it was the site's first.
- **Before OSM tags:** sites stored with `types` and Dutch keys (`overheid`, `bedrijf`, …) are converted to `profiles` once, when the node starts.
- **Before the four crawl types:** `government`, `association` and `personal` (and their Dutch keys) are read as `website`.

The profiles and rules are in [geofed/sitetypes.py](https://github.com/geofed-nl/geofed/blob/main/geofed/sitetypes.py).

## OpenStreetMap import

A new crawl node can start from OpenStreetMap:

1. **The region.** On **Instellingen → Gebied**, **Uit OpenStreetMap…** searches the administrative boundaries by name (Nominatim). The one picked becomes the node's region, and the region keeps its OSM relation.
2. **The import.** On the **Index** page, **OpenStreetMap importeren** asks Overpass (the public instances, or your own: `GEOFED_OVERPASS`) for every OSM object (node, way or relation) inside the region with a `website`, `contact:website` or `url` tag. For each object it keeps:
   - its name, position and main tags;
   - its `opening_hours`;
   - its contact details: phone (`phone`, `contact:phone`, `mobile`, …), e-mail (`email`, `contact:email`) and address (`addr:*`).
3. **Grouped by website.**
   - **A website in the crawl list** gets its places, at most 20. With exactly one place, the entry also gets the OSM object, the tags and the name, unless those were set by hand. Without a pin, its position comes from the place.
   - **A website not in the list** becomes a suggestion carrying its places, unless it was dismissed or removed before. Suggestions show the name, tags, opening hours and phone.
   - **A link to a page** of a website, such as a chain's branch page (`ah.nl/winkel/8648`), stands for that page, not the whole website. It becomes a suggestion of its own, one per page. **Toevoegen…** fills in **Alleen pad** with the page's path, so only that page and what is under it are crawled. Links from there to the rest of the website (its menu, its home page) are not followed. Pages indexed earlier outside the path are removed at the next crawl. Paths like `/`, `/index.html`, `/home` or `/nl/` still mean the whole website.
   - **Which entry gets a place:** the entry whose path covers the link, the longest first. A page of a website that is in the list as a whole goes to that entry.
   - **Add** a suggestion and its places come along.
4. **Run it again** whenever you like. Places no longer in OSM are dropped. A suggestion that only OSM made disappears with them.

**Contact details:**
- **From the website:** the crawl reads a local website's phone, e-mail, address and opening hours from its first page and its contact pages. It uses schema.org data (`telephone`, `email`, `openingHours`, `openingHoursSpecification`) and, failing that, the first `tel:` and `mailto:` links. Opening hours are written the way OSM writes them (`Mo-Fr 08:00-17:00; Sa 09:00-12:00`), so the two can be compared. Each crawl updates what it finds again and keeps the rest.
- **Edit form:** **Bewerken** shows the contact details and opening hours next to the settings.
- **Precedence:** what the website itself says wins. Then come the entry's own tags (`phone`, `contact:email`, `opening_hours`, `addr:*`), as the operator set them. OpenStreetMap's place fills the gaps. A tag that only repeats OpenStreetMap's value counts as OpenStreetMap's.
- **Place results:** a search result from a website that stands for a place someone can visit carries `site_place`: name, website, OSM object, position and contact details with opening hours. Such a website is local, and either its tags say what it is (a main tag: a bakery, a town hall, a library) or it has an OSM object. A news site or agenda without a place, and a general website, don't count. The page shows the first result of each place as the place itself:
  - its address, phone and e-mail (as links), website and opening hours, with "Nu open · tot 18:00" or "Nu gesloten · opent morgen om 08:00" and the week when unfolded;
  - what its tags say besides what it is: cuisine, wheelchair access, terrace, takeaway, delivery, reservations, vegetarian or vegan, wifi;
  - a link to the OpenStreetMap object;
  - the page that matched, under it;
  - its other pages in the results, folded into the card instead of each being a result: the kinds people look for (Contact, Reserveren, Openingstijden, Menukaart, Prijzen, Aanbod, Recensies, Over ons, Vacatures, recognised by address or title) as links, the rest by their title, four shown and "+N meer". When that leaves fewer results on the page than asked for, the page asks for more hits (up to 100).

  Its news and events show as usual. A page of a place without a position of its own is at the place (not "hele gebied"). Opening hours are read for the usual forms (`Mo-Fr 08:00-18:00; Sa 09:00-12:00`, also with a comma between the rules, `24/7`, `off`, times past midnight). Public holidays aren't shown. Anything else is shown as written.
- **Changes:** when a crawl finds a different phone, e-mail, address or opening hours than the last one, the new value wins and the change is kept: the field, the old and new value, and when (`contact_changes`, the newest 20). The same value written differently is no change. The operator sees "Openingstijden gewijzigd op de website" in the crawl list for 30 days, and in the form "gewijzigd op …, was: …" (`changed` and `was` on the field in `contact`). Businesses are crawled weekly, contact pages first, so a change shows up within a week.
- **Differences:** where the two differ, both are shown, so OSM can be corrected. The same value written differently doesn't count as a difference, for example `+31 73 123 4567` and `073-1234567`.
- **Public list:** the crawl list (`GET …/sites`) carries them as `contact: {phone, email, address, opening_hours}`. Each field holds `{value, source: crawl|osm, osm?}`, plus `osm_places`.

## Running it for real

Put the federation under one domain, with names following the tree: `geofed.nl` → `noord-brabant.geofed.nl` → `vught.noord-brabant.geofed.nl`. You keep the DNS. To hand a name to an operator you trust, you add one record. They run the node on their own server with HTTPS and their own admin password. Step by step: [docs/DEPLOY.md](https://github.com/geofed-nl/geofed/blob/main/docs/DEPLOY.md).

Each node type has a ready-made repository with Docker Compose and automatic HTTPS: [geofed-nl/crawl-node](https://github.com/geofed-nl/crawl-node) for crawl nodes (the lowest level, e.g. one per municipality) and [geofed-nl/aggregate-node](https://github.com/geofed-nl/aggregate-node) for aggregate nodes (provinces, the country; they can hang under each other). A new node needs no region file. Its operator logs in, sets the outline and contact details, and names its parent. The parent's operator then adds it, or under a domain it joins by itself.

## Configuration

Set as environment variables; the ones with a `geofed serve` flag (in brackets) can also be given on the command line, and the flag wins.

| Env var | Default | |
|---|---|---|
| `GEOFED_NODE_ID` (`--id`) | from the name under `GEOFED_DOMAIN`, else made up once and kept in `<data dir>/node_id` | unique node name |
| `GEOFED_URL` (`--url`) | `http://127.0.0.1:8000` | URL other nodes use to reach this one |
| `GEOFED_REGION` (`--region`) | none | path to a GeoJSON file, or `minLon,minLat,maxLon,maxLat`. Optional: without it the node starts unset, stays out of the federation and refuses documents until its outline is set on the settings page |
| `GEOFED_PARENT_FILE` | `<data dir>/parent.json` | the aggregator this node asked to join (under a domain it follows from the name) |
| `GEOFED_SEEDS` (`--seeds`) | – | comma-separated node URLs to join through |
| `GEOFED_CHILDREN` (`--children`) | – | comma-separated ids of the regions directly below; makes this node an aggregator without an index. Seeds the list once; after that the aggregator keeps it in `children.json` in its data dir (or `GEOFED_CHILDREN_FILE`), edited on its status page |
| `GEOFED_ROLE` (`--role`) | from `GEOFED_CHILDREN` | `crawl` or `aggregator`; set `aggregator` to start one without children (`gemeente`, the old name for `crawl`, still works) |
| `GEOFED_DATA_DIR` (`--data`) | in-memory only | persistence directory |
| `GEOFED_INDEX` (`--index`) | `memory` | index backend of a crawl node: `memory` or `sqlite` (see Storage) |
| `GEOFED_REGION_OVERRIDE` | `<data dir>/region.geojson` | the outline and name set on the settings page; wins over `GEOFED_REGION` until reset |
| `GEOFED_GEOCODER` | `pdok` | addresses ↔ spots. `pdok`: in the Netherlands PDOK's Locatieserver (the BAG; no rate limit), with Nominatim for what it does not find and for anywhere else. `nominatim`: only Nominatim (one request per second) |
| `GEOFED_PDOK` | `https://api.pdok.nl/bzk/locatieserver/search/v3_1` | the Locatieserver |
| `GEOFED_NOMINATIM` | `https://nominatim.openstreetmap.org/reverse` | where Nominatim is asked (point it at your own Nominatim if you run one) |
| `GEOFED_OVERPASS` | (the public instances) | your own Overpass server(s), comma separated, e.g. `https://overpass.geofed.nl/api/interpreter`; the OSM import and discovery then ask only these. [geofed-nl/overpass](https://github.com/geofed-nl/overpass) sets one up: the Netherlands, only the objects with a website |
| `GEOFED_OVERPASS_KEY` | | the key for `GEOFED_OVERPASS`, sent as `Authorization: Bearer <key>`; never sent to the public instances |
| `GEOFED_SETTINGS_FILE` | `<data dir>/settings.json` | the owner's contact details and the crawler's User-Agent |
| `GEOFED_DOMAIN` (`--domain`) | – | the federation's domain, e.g. `geofed.nl`. Names then follow the tree (`vught.noord-brabant.geofed.nl`): `GEOFED_URL` must fit, parents call children at `<id>.<own name>`, foreign gossip is ignored, and every node needs a password. See [docs/DEPLOY.md](https://github.com/geofed-nl/geofed/blob/main/docs/DEPLOY.md) |
| `GEOFED_ADMIN_PASSWORD` | – | the admin password (otherwise set with `geofed admin set-password --data <data dir>`) |
| `GEOFED_ADMIN_FILE` | `<data dir>/admin.json` | the password hash and session secret |
| `GEOFED_NODE_PASSWORD` | – | for the command-line crawler: the password of the node it sends pages to |
| `GEOFED_GOSSIP_INTERVAL` / `GEOFED_FAIL_AFTER` / `GEOFED_TIMEOUT` | 1 / 5 / 2 s | |
| `GEOFED_RESULT_CACHE` | `256` | search answers kept in memory (see Result cache); `0` turns the cache off |
| `GEOFED_LANG` (`--lang`) | `nl` | the page's language (see Languages) |
| `GEOFED_LANGS` (`--langs`) | `GEOFED_LANG` | comma-separated languages the page is served in, e.g. `nl,en`; each needs `geofed/locales/<lang>/` |
| `GEOFED_LOG` (`--log`) | `INFO` | log level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `GEOFED_COMMIT` | (set when the image is built) | the commit shown under Systeem; without it, asked of git in a checkout |

## Languages

The page (not what the server writes, such as crawl messages) is compiled per language. `geofed/static/index.html` is the template, with `{{key}}` for each text. `geofed/locales/<lang>/page.json` holds those texts, and `app.json` holds the script's own texts, which go into the page as a small JSON block that `app.js` reads with `t("key")` and `tn("key", n)` (`key.one` / `key.other`). A text missing in a language falls back to Dutch.

A node compiles its pages at startup, and again when a file changes. Each visitor gets the language they ask for with `?lang=en` (kept in a cookie), else the best match for the browser's `Accept-Language`, else `GEOFED_LANG`. With more than one language, the page shows links to the others (`NL · EN`); they need no script. `python -m geofed.i18n build --out DIR` writes the compiled `index.<lang>.html` files.

To add a language, copy `geofed/locales/nl/` to `geofed/locales/<code>/`, set `language.name`, and translate the values. Some values hold HTML (`<b>`, `<a id="…">`); keep the tags and ids, which the script uses, and only change the words. `tests/test_i18n.py` checks that every key exists in Dutch and that other languages have no keys Dutch lacks.

## Known limits and next steps

- **Ranking by date:** recent news and upcoming events get up to a 1.6× boost; past events are halved.
- **Availability:** a crawl node is the only home of its documents. Run it on reliable hosting, or add replicas between crawl nodes if a region must stay searchable while its node is down.
- **Security:** changes need the node's admin password once it has one, or always under `GEOFED_DOMAIN`. Under a domain, DNS decides which server answers for which node. The node-to-node search calls stay unauthenticated, since what they return is public. For more, put mTLS between nodes.
- **Scale:** each node has one in-memory index. To scale within a region, put Tantivy, Lucene or OpenSearch behind `LocalIndex` and shard inside the region. The federation layer does not change.

## Releasing

The version is `__version__` in `geofed/__init__.py`. Raise it in a pull request; once merged, tag main with the same version and push the tag:

```bash
git tag v0.2.0 && git push origin v0.2.0
```

CI then tests, publishes the package to [PyPI](https://pypi.org/p/geofed) (trusted publishing, no token) and the image `ghcr.io/geofed-nl/geofed` with that version. A tag that differs from `__version__` stops the release.

## License

© 2026 Milo van der Linden. geofed is licensed under the [European Union Public Licence v1.2](https://interoperable-europe.ec.europa.eu/collection/eupl/eupl-text-eupl-12) (EUPL-1.2); the full text is in [LICENSE](LICENSE). The EUPL is available with equal legal force in all EU languages, including [Dutch](https://interoperable-europe.ec.europa.eu/collection/eupl/eupl-text-eupl-12).

In short: anyone may use, change and share geofed, including commercially. Whoever distributes geofed, or runs a changed version that others use over the network (such as a node), must publish the source code of their changes under the EUPL. Improvements are welcome back here as pull requests.

Third-party data keeps its own license: `regions/vught-pdok.geojson` is from PDOK (Kadaster), and the map tiles are from OpenFreeMap / OpenStreetMap (ODbL).
