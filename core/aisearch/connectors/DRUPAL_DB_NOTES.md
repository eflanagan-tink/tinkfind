# Drupal database connector: schema notes

What `drupal_db.py` reads, and why, found on the owner's local ddev copy of the VIA Rail site
(`via-rail-website`: Drupal 10, MariaDB 10.11, 1,442 tables, 5,502 nodes, 10,920 node translations,
languages `fr` and `en`; the findings are dated 2026-12-04). The method was `SHOW TABLES`, `DESCRIBE`
and `SELECT` counts, in a read-only session. Nothing was written and nothing was run in the ddev
containers.

## Boundaries and how they are enforced

| Rule | How |
| --- | --- |
| Read-only | The session is set `READ ONLY` and verified (`@@session.tx_read_only` must be 1, else the connector refuses to run), then one `START TRANSACTION READ ONLY, WITH CONSISTENT SNAPSHOT` covers the run and is rolled back at the end. |
| SELECT only | `GuardedDatabase` accepts one `SELECT`: no `;`, comments, `INTO`, `OUTFILE`, `FOR UPDATE`, `LOCK`, `SLEEP`. |
| Content tables only | The same guard checks every table after `FROM`/`JOIN` against an allow list: `node_field_data`, `node_access`, `path_alias`, `taxonomy_term_field_data`, `paragraphs_item_field_data`, `block_content_field_data`, and `node__*`, `paragraph__*`, `block_content__*` field tables. Users, sessions, webform submissions, orders, logs, caches, key-value and config are not on it. |
| Published only | `node_field_data.status = 1` on the translation itself (per-translation status). Paragraph translations need `paragraphs_item_field_data.status = 1` and no `field_unpublished` flag; reusable blocks need `block_content_field_data.status = 1`. |
| Anonymous-accessible only | `node_access` view grant for realm `all`, gid 0 (see below). |
| No HTTP | Nothing is fetched from the site. |

## Where the page text lives

- **Node fields** (`node__body`, `node__field_*`): `body` on pages, `field_answer_short` and
  `field_answer_long` on FAQs, `field_ckeditor_live/post` on sale pages, station fields (address,
  directions, parking, accessibility, baggage and ticket-counter comments, opening hours).
- **Paragraphs** (the Paragraphs module): most landing pages are built from `field_paragraph`
  trees. Container paragraphs (`content_wrapper`, `scroll_driven_animation`, `accordion_wrapper`,
  `onglet_wrapper`) nest others through `field_inside_content`, `field_paragraph`,
  `field_accordion_*`, `field_onglet_*`; the text is in `field_content` (HTML), `field_title`,
  `field_subtitle`, `field_accordion_title`, `field_onglet_title`, `field_description`,
  `field_extended_description`. Reading order: a paragraph's own texts, then its children in
  field order, each child list in `delta` order. The fixed order is a choice: the display
  configuration lives in the `config` table, which is not read.
- **Reusable blocks** (`block_content__body`) referenced by `block` paragraphs (`field_block`).
- Layout Builder is not used. No revision tables are read: the `*_field_data` tables hold the
  default revision.

Paragraph types that are read: `accordion`, `accordion_wrapper`, `block`, `card`, `ckeditor`,
`content_wrapper`, `food_menu_category`, `food_menu_item`, `hero_banner`, `jumbotron`, `onglet`,
`onglet_wrapper`, `route`, `scroll_driven_animation`, `switcher_route`. Left out with their
children: carousels and their tiles, fare tiles (`lowest_fares_*`), `crowdriff`, `mapbox`,
anchor menus, social buttons, related-article teasers (`articles`, `article_simple`, `blog`),
`faq` (a reference to FAQ nodes), alerts, train packages.

## Translations and language

- One document per translation, id `{nid}:{langcode}`. Text is **never** borrowed across
  languages. Paragraph references are mostly untranslated (only the default language holds the
  rows), so a translation uses the default language's references, but only the paragraph
  translations that exist in its own language. Where a paragraph has no English translation the
  English page has no text from it: Drupal shows the French paragraph on the English page; the
  document schema forbids that, so the English document is thinner. Visible effect: the 153
  English route pages are about 140 characters each (the intro line) against several thousand
  characters in French.
- Taxonomy: term reference fields `field_categories_research` (vocabulary
  `categories_de_recherches`, on every bundle), `field_faq_category`, `field_blog_tags`,
  `field_promo_category`, `field_related_seasons`, `field_reservia_category`, `field_route_entity`.
  The vocabulary key is the term's vocabulary id; the label is the term's name in the document's
  language (`taxonomy_term_field_data`), or a language-neutral term (`zxx`, `und`); a term with no
  name in that language is left out.
- Language `und`/`zxx` nodes (`blog_author` only) are not sent: `locale` must be `fr` or `en`.

## URLs

`base URL` + `/{langcode}` + alias + nothing else. The alias is the highest `path_alias.id` of
the translation's language for `/node/{nid}` (Drupal's own rule), else a language-neutral alias,
else `/node/{nid}`. Aliases carry no language prefix in the table. The `/fr` and `/en` prefixes
are an assumption: the language negotiation settings live in the `config` table, so they were
not read, and the site was not fetched. Check one URL in a browser before relying on it.
256 FAQ documents and 4 pages (2 per language) have no alias and use `/{lang}/node/{nid}`.

## Node access

`node_access` is not the default: 8,001 rows, realm `all` for 4,009 nodes plus realms
`view_unpublished_*` (the View Unpublished module: grants for editors and authors, only ever
added to). There is no default row (`nid = 0`), so access is decided per node. The rule used:
a translation with grant rows of its own uses those, else the `fallback = 1` rows; it is
anonymous-viewable if one of them is realm `all`, gid 0, `grant_view` 1. Three published
translations fail it (`page` 38162:fr, `page_paragraph` 71885:fr, `sale_page` 67932:fr, each with
only a `view_unpublished_published_content` or author realm): they are excluded, because whether
anonymous holds that role's permission is stored in the `config`/user tables, which are not read.
A published translation of a bundle outside the list, `corporate_offer` 83821:fr, fails too.

## Counts (the run of 2026-12-04, 1,994 documents)

Published translations that pass access, and documents sent (a translation whose cleaned body is
empty is not sent: 7 skipped, 6 of them `route_page` and `station_content` with no text).

| Bundle | fr published | en published | fr docs | en docs | Notes |
| --- | --- | --- | --- | --- | --- |
| `blog_content` | 181 | 181 | 181 | 181 | blog articles |
| `classes_and_services_page` | 1 | 1 | 1 | 1 | |
| `faq` | 128 | 128 | 128 | 128 | no alias: `/node/{nid}` |
| `food_menu` | 1 | 1 | 1 | 1 | |
| `lowest_fare` | 2 | 2 | 2 | 2 | |
| `page` | 58 | 57 | 57 | 57 | includes 403/404, "Thank you", "Monitoring" pages |
| `page_hub` | 4 | 4 | 4 | 4 | |
| `page_paragraph` | 95 | 95 | 95 | 95 | the paragraph-built landing pages |
| `route_page` | 155 | 155 | 153 | 153 | English ones are thin, see above |
| `sale_page` | 4 | 4 | 4 | 4 | time-limited sales |
| `service_status_page` | 1 | 1 | 1 | 1 | |
| `station_content` | 371 | 371 | 370 | 370 | many are address-only |

Unpublished translations in scope: 2,374 (never read beyond a count). Body length (characters):
median 643, p90 8,890, p99 14,344, max 83,854 (the Accessibility page); 371 documents are under
100 characters (stations with an address only).

Mapped but **not default** (`--bundle` opts in): `text` (21 per language: snippets of the
booking application, titles are paths such as `/reservia_content/...`) and `webform` (13: forms;
only the intro text, a line or two).

## Left out, and why

| Bundle (published per language) | Reason |
| --- | --- |
| `blog_author` (49 to 50), `blog_city`, `blog_category` | author names are personal data in a schema that forbids editor names; the city and category nodes are labels |
| `corporate_account` (205 to 208) | fare tables plus company contact emails and phones and VIA contact names, emails and phones: never read |
| `corporate_offer`, `corporate_benefit`, `profile_offer`, `promo_offer` (250), `popup_overlay`, `short_code_prices_fees_entity`, `booking_confirmation`, `express_deal_list_page` | tiles, banners and offer data with no page of their own (no alias), time-limited |
| `express_deals` (167), `lowest_fares` (2,159) | generated fare rows, no text |
| `train_package` (15), `timetable` (28), `advisory` (1 to 2), `maintenance`, `blog_hub_page` | no readable text, or alert or operations pages |

Fields never read although present: the `*_private` telephone and fax fields of stations,
`field_other_comments_via_only` (internal by name), `field_alert_travel_advisory_*`, every
`field_meta_tags`, `field_search_key_words_*`, author fields of paragraphs (`field_author`),
`field_hashtag`, CTA labels and URLs.

## Not read at all

All `users*`, `sessions`, `webform_submission*`, commerce, `watchdog`, `cache_*`, `key_value*`,
`config*`, `content_moderation_*`, `menu_*`, `node_revision*`, `*_revision__*` tables. Whether any
of them holds personal data was not examined.

## Personal data in the output

None of the excluded sources reaches the documents. The text of public pages does carry
organisation contact details, which are page content and were kept: 53 distinct email addresses
(VIA's own, parking operators at stations, partner and assistance organisations), 95 distinct
telephone numbers (toll-free lines and station numbers), station street addresses and postal
codes. One address on a free-mail domain (`cgdb@sympatico.ca`, the "Associations and
Organizations for Travellers" page, ids `38109:en` and `38109:fr`) is an organisation listed
there; it is flagged for the owner's review. No address of the form `first.last@`, no names of
editors or authors, no booking numbers.

## Known gaps

- `updated_at` is the translation's `changed`; a change to a nested paragraph or block that does
  not save the host node is not seen by `--since`. A full run always sees it.
- Scheduled publishing (`publish_on`, `unpublish_on`) was not needed: no published node had a
  pending date.
- Taxonomy for blog tags can exceed 50 terms on a node in theory; the connector keeps the first 50.
