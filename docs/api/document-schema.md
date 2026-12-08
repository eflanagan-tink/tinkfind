# Canonical document schema (v0 draft)

Every site, whatever its CMS, sends the AI Search core the same shape: one **document** per translation of one piece of public content. A plugin's main job is to map its content model to this shape and nothing more. The machine-readable definition is the `Document` schema in [`openapi.yaml`](openapi.yaml); this page explains the rules behind each field.

## Fields

| Field | Type | Required | Rules | Example |
| --- | --- | --- | --- | --- |
| `id` | string | yes | `{entity_id}:{locale}`. `entity_id` is the source item's identifier: unique per site, stable across updates, characters `A-Z a-z 0-9 . _ ~ -` only (no `:`), 1 to 128 characters. The suffix equals `locale`. In a URL path the `:` is sent as `%3A`. | `123:fr` |
| `url` | string (absolute URI) | yes | Canonical public URL of this translation, `http` or `https`, up to 2048 characters. Reachable by an anonymous visitor. This is the link shown in results and the only kind of URL an answer may cite. The host must be one of the site's registered domains, or the document is rejected with 422 (pointer `/url`; in a batch, only that document). `*.example.com` matches subdomains only, so register `example.com` too. Case and a trailing dot in the host are ignored. A site with no registered domains is not restricted. | `https://www.example.com/fr/billets/changer` |
| `title` | string | yes | Plain text, 1 to 500 characters, no markup, HTML entities decoded. | `Changer un billet` |
| `body` | string | yes | Cleaned plain text of the content, 1 to 200 000 characters. See [Cleaning `body`](#cleaning-body). | `Vous pouvez changer votre billet jusqu'a 24 heures avant le depart.` |
| `locale` | string (enum) | yes | `fr` or `en`. Two-letter language code; a regional variant such as `fr-CA` is sent as `fr` in v0. The enum is extensible: new locales are added later, and clients must tolerate unknown values in responses. | `fr` |
| `type` | string | yes | Content type machine name chosen by the adapter, matching `^[a-z0-9_-]{1,64}$`. Used as a search filter. | `page` |
| `taxonomy` | object | no | Vocabulary machine name (`^[a-z0-9_-]{1,64}$`) to an array of term labels. Up to 20 vocabularies, 50 terms each, terms 1 to 200 characters, no duplicates within a vocabulary. Terms are opaque strings; filters match them exactly and case-sensitively. Omit when the content has no classification. | `{"topic": ["Billets"], "region": ["Quebec"]}` |
| `access` | string (enum) | yes | Only `public` in v0, sent explicitly. Any other value is rejected with 422. Private or role-based content is out of scope. | `public` |
| `updated_at` | string (date-time) | yes | RFC 3339 timestamp of the last change to the content in the source CMS, in UTC (`Z`) or with an offset. | `2026-11-20T15:04:05Z` |
| `metadata` | object | no | Free-form adapter data, up to 16 KiB serialized. Stored with the document, not searched or returned in v0. Must not contain personal information. | `{"nid": 123}` |

Unknown top-level fields are rejected with 422. Put adapter-specific data in `metadata`.

## One document per translation

The `id` is `{entity_id}:{locale}`, so each translation is its own document, with its own `url`, `title`, `body` and `updated_at`:

- Node 123 published in French and English gives two documents, `123:fr` and `123:en`.
- A translation that is unpublished or deleted is deleted on its own (`DELETE /v1/documents/123%3Afr`) and leaves the others untouched.
- A search names one `locale` and only sees documents of that locale. Never mix languages in one document, and never send an untranslated fallback copy under another locale.
- The `entity_id` only has to be unique per site and stable. A CMS that keeps one id across translations (Drupal) reuses it with each locale suffix; a CMS where each translation is a separate post (WordPress with Polylang or WPML) uses each post's own id.
- The sitemap crawler, which has no CMS id, derives `entity_id` from a stable hash of the canonical URL.

## Cleaning `body`

`body` is the text a visitor would read on the page, as plain text. The adapter produces it; the core also cleans defensively and never trusts the markup it receives, but a clean body gives better chunks and better answers.

Include:

- The main content of the page: body text, summary or intro fields, and other fields that are part of the visible page.
- Headings, each on its own line, so the core can chunk on them.
- Paragraphs separated by a blank line.
- List items, one per line, prefixed with `- `.
- Table content flattened to one line per row, cells separated by ` | `, when it carries meaning.
- Alternative text of meaningful images, as part of the surrounding text.

Remove:

- All HTML tags, comments, inline scripts and styles, and embedded data URIs. Decode HTML entities and normalise Unicode to NFC.
- Navigation, breadcrumbs, headers, footers, sidebars, cookie banners, share buttons, "related content" blocks and any other boilerplate repeated across pages.
- Form controls and their labels, unless the form's explanation text is part of the content.
- Unrendered CMS syntax: shortcodes, tokens, template tags. Render them first, then strip the markup.
- Hidden text (`display: none`, `hidden`, screen-reader-only duplicates of visible text).
- The title, which is sent in `title` and would otherwise appear twice.
- Anything restricted to logged-in users or to some roles, and any personal information (names or emails of editors or commenters, for example).
- Runs of whitespace: collapse to single spaces within a line and to one blank line between blocks.

A page whose cleaned body is empty is not sent, and is deleted from the index if it was there before.

Only published content that an anonymous visitor can open is sent. The core cannot check this. The adapter enforces it, and an unpublish must trigger a delete.

## Mapping example: Drupal node

Node `123`, bundle `page`, published, in French with an English translation. The Search API index configuration decides which fields feed `title`, `body` and `taxonomy`; the "Entity status" and "Content access" processors keep unpublished and restricted nodes out.

| Document field | Drupal source |
| --- | --- |
| `id` | `{nid}:{langcode}` of the translation, for example `123:fr` |
| `url` | Absolute canonical URL of the translation (alias included), for example `$node->getTranslation('fr')->toUrl('canonical', ['absolute' => TRUE])` |
| `title` | The translation's label |
| `body` | Selected fields (`body`, summary and other text fields) rendered in a dedicated "search index" view mode, then cleaned as above |
| `locale` | The translation's language code, with a region suffix dropped (`fr-ca` becomes `fr`) |
| `type` | Bundle machine name |
| `taxonomy` | Term reference fields, grouped by vocabulary machine name, term labels in the translation's language |
| `access` | `public`; the node is only sent when it is published and anonymous-accessible |
| `updated_at` | The translation's `changed` timestamp, as RFC 3339 |
| `metadata` | Adapter data such as `nid` and `bundle` |

```json
{
  "id": "123:fr",
  "url": "https://www.example.com/fr/billets/changer",
  "title": "Changer un billet",
  "body": "Vous pouvez changer votre billet jusqu'a 24 heures avant le depart.\n\n- Modification en ligne\n- Modification par telephone",
  "locale": "fr",
  "type": "page",
  "taxonomy": { "topic": ["Billets"] },
  "access": "public",
  "updated_at": "2026-11-20T15:04:05Z",
  "metadata": { "nid": 123, "bundle": "page" }
}
```

The English translation of the same node is a second document with `id` `123:en`, its own URL (`https://www.example.com/en/tickets/change`) and its own text.

## Mapping example: WordPress post

Post `456` (post type `page`), published, with no password, in French. With Polylang or WPML its English translation is a separate post (for example `457`) and a separate document.

| Document field | WordPress source |
| --- | --- |
| `id` | `{post_id}:{locale}`, for example `456:fr` |
| `url` | `get_permalink( $post )` (absolute, translated slug) |
| `title` | `get_the_title( $post )`, entities decoded |
| `body` | `apply_filters( 'the_content', $post->post_content )` (renders blocks and shortcodes), plus the ACF fields that are part of the visible page, then cleaned as above |
| `locale` | Language of the post from Polylang (`pll_get_post_language`) or WPML (`wpml_post_language_details`), region dropped. Sites with a single language use the site locale |
| `type` | `$post->post_type` (`page`, `post`, or a custom post type) |
| `taxonomy` | `get_object_taxonomies( $post->post_type )`, then term names per taxonomy slug (`category`, `post_tag`, custom taxonomies) |
| `access` | `public`; the post is only sent when `post_status` is `publish`, `post_password` is empty and the post type is public. Status changes and trashing trigger a delete |
| `updated_at` | `post_modified_gmt` read as UTC, as RFC 3339 (`2026-11-20T15:04:05Z`) |
| `metadata` | Adapter data such as `post_id` and `post_type`; no author names |

```json
{
  "id": "456:fr",
  "url": "https://blog.example.com/fr/conseils-de-voyage/",
  "title": "Conseils de voyage",
  "body": "Arrivez a la gare 30 minutes avant le depart.\n\nBagages\n\nChaque voyageur a droit a deux bagages.",
  "locale": "fr",
  "type": "page",
  "taxonomy": { "category": ["Voyager"], "post_tag": ["bagages", "gare"] },
  "access": "public",
  "updated_at": "2026-11-20T15:04:05Z",
  "metadata": { "post_id": 456, "post_type": "page" }
}
```

## Decisions

Settled for v0:

- **Taxonomy terms are labels.** They are what a visitor reads and filters on, and a stable id would need a label lookup. A renamed term means reindexing the documents that carry it.
- **`metadata` is not returned in search hits.** Whatever an adapter puts in it would become public. If a widget needs thumbnails, they get a dedicated validated field (for example `image_url`), not free-form metadata.
- **Regional locales fold to `fr` and `en`.** `fr-CA` is sent as `fr`. The enum stays extensible, so a new value can be added later.
- **`url` must be on a registered domain.** The core rejects any other host with 422, so a document cannot point visitors to a site the tenant does not own. Content on a CDN or a sub-site not on the list needs its domain registered first.
- **Size limits: `body` at most 200 000 characters, `metadata` at most 16 KiB serialized.** Both are enforced by the core.
