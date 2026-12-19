# One article per JSON file

Each image has `alt_text` and `attribution` inside `blog_details.featured_image`
or the corresponding `blog_details.content_images` entry:

```json
{
  "asset_id": "$cover",
  "alt_text": "Describe what is visible in this image",
  "attribution": {
    "credit": "Actual photographer or source name",
    "sourceUrl": "https://example.com/original-image-page",
    "license": "",
    "licenseUrl": ""
  }
}
```

Replace example values with actual image information. `sourceUrl` is the original
source/credit page, not the local upload path or the B2 URL. URLs must use HTTPS.
A source URL requires a credit name; a license URL requires a license name.
Unknown optional source/license values may stay empty strings. Local image paths
remain in `uploads`. For body images, keep the Tiptap node's `attrs.alt` consistent
with `alt_text`; the backend uses the validated details to set the saved node alt.

The default `blog_v11_publish_new.template.json` is cover-only. With no body image,
leave `content_images: []` and include no image node in `content_json`. The cover
is never inserted into the article. Even if repeated by a client, V1.1 removes
that cover reference from the body. To add body images, use separate uploads and
Tiptap nodes as in `blog_v11_images.example.json`; do not reference `$cover` inline.

Selectable AILetterGen profiles: `creator_id: 1` = Alexender John,
`2` = Ashaaz Ahmed, `3` = Bidz Pak. The role saved for Alexender is Game Expert.
`blog_v11_publish_new.with-body.template.json` is the publish template with a
separate optional body image. Use either template for one article. Replace every
sample text and path; keep `post_id: null` for a new article and `status: published`
for direct publication. `locale` must match the article language, e.g. en or ru.

Run from `D:/AIModels_SearchAPIS`:

```powershell
uv run python scripts/test_blog_v11_post.py --list-creators ailettergen
uv run python scripts/test_blog_v11_post.py --payload scripts/examples/blog_v11_post.example.json --dry-run
uv run python scripts/test_blog_v11_post.py --payload path/to/your-article.json
```

- `blog_v11_post.example.json`: create one text draft. `post_id: null` creates;
  a positive `post_id` updates that existing post. The script fetches its current
  version; optionally supply `version` to reject edits since your last read.
- `blog_v11_images.example.json`: replace the sample text and provide real PNG,
  JPEG or WebP files (up to 10 MiB each). Paths resolve relative to the JSON file.
  `uploads` keys match `$cover` and `$inline` asset references. A cover and at most
  three inline images are supported. Inline positions follow `content_json`.
  Existing registered integer asset IDs also work, without local uploads.
- `blog_v11_publish.example.json`: publishes existing AILetterGen draft 13 without
  replacing its article text. Add `uploads`, `blog_details`, and the complete
  `content_json` from the article if adding inline images before publishing.
  Setting `status: published` in a create/update file also publishes in that request.

`creator_id: null` uses the existing author rules. A numeric ID selects an existing
creator returned by `--list-creators`; admin permission and schema `blog_0004` are
required. AILetterGen now has `blog_0004` and selectable creator ID `1` (Alexender
John, Game Expert), copied from draft 13's existing author snapshot. Image and
publish examples select that profile; replace the ID with another returned creator
when appropriate. No migration is performed by this script.
Publishing also requires blog.publish permission and a complete logged-in dashboard
author profile (name, designation, description and avatar).

The command processes a single object; arrays/batches are rejected. It never loops
over a folder. Upload receipts and post IDs are stored in `scripts/.blog-receipts/`.
Repeating an unchanged payload reads the recorded post rather than creating another.
Change the JSON after a successful run to perform another intentional update, using
its post_id. Do not run multiple copies against the same article simultaneously.
Upload retries reuse the saved UUID. An interrupted/ambiguous post write is fenced:
inspect the posts API and receipt before resolving it; no automatic post retry runs.
Files uploaded before a later error remain registered for reuse.

Store a current raw session token or browser cookie via `--store-token`; it encrypts
the decoded token with Windows DPAPI. Use `--base-url` and `--origin` for a remote
backend and its registered dashboard Origin. Dry-run validates the JSON and local
paths only, without HTTP, uploads or publication. These examples have not been
published by this change.
