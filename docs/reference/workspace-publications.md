(workspace-publications)=

# Published workspace references

:::{note}
This page specifies a proposed feature. Named lookup, the
`workspace_default_source` setting, and the `--source` option are tracked in
[#212](https://github.com/conda-incubator/conda-workspaces/issues/212) and
are not implemented yet. Direct archive URLs already work with
`conda workspace quickstart`.
:::

A published reference names a workspace archive at a configured source:

```sh
conda workspace quickstart example-org/analysis
```

The source chooses the default revision. A reference can also name one:

```sh
conda workspace quickstart example-org/analysis:2026.11.06.1
```

Quickstart resolves the reference to a workspace archive and, when the source
declares one, a receipt. It restores the archive into a new directory,
installs the selected environment from its lockfile, and opens a shell.
`--target`, `-e`, `--no-shell`, and JSON output behave as they do for
[archive URLs](cli.md). The archive filename sets the default destination
directory.

The reference selects a starting snapshot. `conda workspace install`,
`update`, and `lock` operate on the restored workspace and never contact the
publication source. Quickstart refuses an occupied destination, so repeating
the command needs a new one.

An immutable revision describes the published archive. It does not freeze the
restored environments, and quickstart writes no `conda-meta/frozen` marker
([CEP 22](https://github.com/conda/ceps/blob/main/cep-0022.md)).

On this page, the client is conda-workspaces and a publisher is whoever
maintains a source.

## Publication approach

Version 1 uses one JSON document per workspace, served over HTTP or HTTPS.
Each revision entry points to an archive file and an optional receipt file.
Examples use HTTPS. Plain HTTP and redirects follow the
[remote archive transport policy](archive-receipts.md).

| Approach | What it supplies | Work still needed | Decision |
| --- | --- | --- | --- |
| Static HTTPS files | Ordinary file hosting, conda's downloads, one lookup document | A small reference and descriptor format | Use for version 1 |
| OCI distribution with ORAS | Registry manifests, blobs, tags, digests, and platform descriptors | Registry client integration, workspace media types, default selection, and receipt association | Keep as a possible later transport |
| Service-specific APIs | A service's own discovery and build identities | An adapter for each service | Leave outside quickstart |

Static files reuse the archive download path and need no registry client.
The [OCI distribution protocol](https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md#pull)
is vendor neutral and [ORAS](https://oras.land/docs/commands/oras_pull/)
pulls by tag or digest, but workspace media types and receipt association
would need their own specification first. The
[open conda OCI proposal](https://github.com/conda/ceps/pull/115) covers
packages and channel metadata. Prior art is collected in
[#207](https://github.com/conda-incubator/conda-workspaces/issues/207).

A service with its own API can serve this convention directly or give users
an archive URL. Quickstart has no extension point for service-specific
discovery.

## Reference syntax and input classification

A published reference is `owner/name` or `owner/name:revision`, with exactly
one slash and at most one colon.

| Component | Grammar |
| --- | --- |
| Owner and name | 1 to 64 lowercase ASCII letters, digits, underscores, or hyphens, starting and ending with a letter or digit |
| Revision | 1 to 128 ASCII letters, digits, dots, underscores, plus signs, or hyphens, starting with a letter or digit |

Owner and name exclude dots. A reference therefore cannot end in `.conda` or
`.tar.gz`, and a URL typed without its scheme, such as
`files.example.org/analysis.tar.gz`, fails as a malformed reference.

Clients compare all three components exactly, without case folding, percent
decoding, or Unicode normalization. A revision is an opaque name. Clients do
not read it as a version range, date, branch, or hash.

Quickstart classifies each positional with the first rule that matches,
before any network request or filesystem check:

1. A token using conda's `channel::package` or bracketed-selector syntax,
   such as `numpy[url=https://packages.example.org/numpy-2.0-0.conda]`, is a
   package specification. Quickstart validates it with `MatchSpec`. A URL
   inside the brackets does not make the token a URL input.
2. A URL whose filename ends in `.conda` or `.tar.bz2` is a package URL. A
   URL whose filename ends in `.tar.zst`, `.tar.zstd`, `.tar.gz`, or `.tgz`
   is a workspace archive. `--archive` selects the archive reading for
   `.tar.bz2`. Any other URL is an error.
3. A POSIX absolute path, a Windows drive or UNC path, or a token starting
   with `./`, `../`, `~/`, or their Windows separator forms is a local path.
   A path to a `.conda` or `.tar.bz2` file is a package input. Any other
   path is an error that points to `--copy PATH`. Quickstart takes no local
   workspace archive as a positional. `conda workspace unarchive` restores
   those.
4. A relative path ending in `.conda` or `.tar.bz2`, such as
   `downloads/pkg-1.0-0.conda`, is a local package input.
5. Any other token containing `/` is a published reference and MUST match
   the grammar above. A token that does not match is an error that shows the
   grammar. It is never passed on as a package specification.
6. Every remaining token is a package specification.

A published reference MUST be the only positional. It conflicts with
`--archive`, `--receipt`, `--copy`, and `--clone`, and with the options that
archive quickstart rejects: `--file`, `--format`, `--name`, `--platform`,
`--channel`, `--override-channels`, `--force-reinstall`, and `--frozen`.
`--locked` is accepted and redundant. `--target` and `--allow-large-archive`
apply to the resolved archive.

| Input | Interpretation |
| --- | --- |
| `example-org/analysis` | Published reference, even if a local directory has that name |
| `example-org/analysis:2026.11.06.1` | Published reference with an explicit revision |
| `Example-Org/analysis` | Error: malformed reference |
| `files.example.org/analysis.tar.gz` | Error: malformed reference |
| `conda-forge::numpy` | Package specification |
| `https://conda.anaconda.org/conda-forge::numpy` | URL-qualified package specification |
| `https://files.example.org/analysis.tar.gz` | Workspace archive URL |
| `https://files.example.org/pkg-1.0-0.tar.bz2` | Package URL unless `--archive` is supplied |
| `downloads/pkg-1.0-0.conda` | Local package path |
| `--copy team/analysis numpy` | Copy that local manifest and add `numpy` |
| `./team/analysis` | Local-path error pointing to `--copy` |

After a failed request, quickstart never tries a second reading of the same
input.

(workspace-source-configuration)=

## Source configuration

The plugin registers one setting through conda's
[`conda_settings` hook](https://docs.conda.io/projects/conda/en/stable/dev-guide/plugins/settings.html):

| Setting under `plugins` | Type | Default | Meaning |
| --- | --- | --- | --- |
| `workspace_default_source` | String | Empty string | Base URL used for named lookups when `--source` is absent |

The parameter is `PrimitiveParameter("", element_type=str)`, read through
`context.plugins`. Conda handles configuration file precedence, environment
overrides, and type validation. Source resolution runs before any
`WorkspaceContext` exists.

There is no built-in source. When the setting is empty and `--source` is
absent, quickstart fails and shows the setup command, with the URL marked as
a placeholder for the user's own source:

```sh
conda config --set plugins.workspace_default_source https://workspaces.example.org/
```

`--source URL` overrides the setting for one invocation:

```sh
conda workspace quickstart example-org/analysis --source https://other.example.org/catalog/
```

`--source` applies to published references only. Combining it with an archive
URL, package specifications, or `--copy` is an error. An archive URL never
reads the setting, so an invalid value there does not break direct retrieval.

A base URL is an absolute HTTP or HTTPS URL with a hostname and an optional
path. Clients append a trailing slash when it is missing. Clients MUST reject
a base URL that contains user information, a query, a fragment, an embedded
Anaconda token, dot path segments (literal or percent-encoded),
percent-encoded separators, or control characters.

Conda's channel settings (`channel_alias`, `channels`, `default_channels`,
and `custom_channels`) keep their package meaning. Clients never derive a
workspace source from them.

## Static publication convention, version 1

For a source base `B`, the reference `owner/name` is published at:

```text
B + v1/owner/name/index.json
```

For `B = https://research.example.org/workspaces/` and
`example-org/analysis`, the client requests:

```text
https://research.example.org/workspaces/v1/example-org/analysis/index.json
```

This is the only metadata request. The document lists every revision, and the
client resolves the reference from it once.

The digests and sizes in this example are placeholders:

```json
{
  "version": 1,
  "name": "example-org/analysis",
  "default": "2026.11.06.1",
  "revisions": {
    "2026.11.06.1": {
      "archive": {
        "type": "conda-workspaces-archive-v1",
        "url": "https://files.example.org/analysis-2026.11.06.1.tar.zst",
        "sha256": "1111111111111111111111111111111111111111111111111111111111111111",
        "size": 4096
      },
      "receipt": {
        "url": "https://files.example.org/analysis-2026.11.06.1.tar.zst.receipt.json",
        "sha256": "2222222222222222222222222222222222222222222222222222222222222222",
        "size": 2048
      }
    }
  }
}
```

### Document fields and validation

| Field | Requirement |
| --- | --- |
| `version` | Required integer `1` |
| `name` | Required, exactly the `owner/name` that was requested |
| `revisions` | Required nonempty object mapping revision names to entries |
| `default` | Optional revision name, which MUST exist in `revisions` |
| Entry `archive` | Required archive descriptor |
| Entry `receipt` | Optional descriptor for the archive's receipt |

Revision names use the revision grammar. An archive descriptor requires
`type`, `url`, `sha256`, and `size`. A receipt descriptor requires `url`,
`sha256`, and `size`.

Clients MUST reject a document with an unsupported `version`, a `name` that
differs from the request, duplicate object keys, non-finite numbers, or a
known field that is null or has the wrong type. A JSON boolean is not an
integer for `version` or `size`.

Clients MUST ignore unknown fields. A later revision of this convention can
then add fields. A change that older clients cannot safely ignore will be
published under `v2/`.

A publication document is a UTF-8 JSON object of at most 1 MiB, fetched
through the bounded download path. `--allow-large-archive` does not raise
that limit. Publishers SHOULD send `Content-Type: application/json`. Clients
accept any content type when the body validates, because static hosts often
send a generic one.

Descriptor URLs MUST be absolute HTTP or HTTPS URLs with a hostname and
without user information or a fragment. Query strings are allowed, which
permits expiring signed URLs. A URL on another host uses that host's conda
authentication settings. Redirects follow the archive download policy, which
strips credential headers when the origin changes. Publishers SHOULD NOT rely
on a redirect picking up the destination host's authentication handler.

The archive `type` MUST be `conda-workspaces-archive-v1`, which names the
current workspace archive layout. The decoded URL filename MUST be a single
safe filename ending in `.tar.zst`, `.tar.zstd`, `.tar.gz`, `.tgz`, or
`.tar.bz2`. A published `.tar.bz2` archive needs no `--archive` flag. The
client saves the download under that filename, because receipts match on it.
A redirect cannot change the name.

`sha256` is 64 lowercase hexadecimal characters. `size` is a positive integer
count of file bytes. Both describe the file as served, so archive compression
is part of the bytes. Publishers MUST serve documents, archives, and receipts
with identity HTTP content encoding. The downloader requests it and rejects
any other encoding.

The client MUST check size and digest before it decompresses an archive or
parses a receipt. A mismatch is fatal. The usual archive and receipt size
limits apply even when a descriptor claims a larger size.

### Default revision and immutability

Without a revision, the client uses `default`. If the document has no
`default`, the client fails and asks for `owner/name:revision`. It never
picks a revision by sorting or position. An unknown revision is an error.

- A publisher MUST NOT reassign a revision name to different archive bytes,
  and MUST NOT add, replace, or remove that revision's receipt. Either change
  needs a new revision name.
- A publisher MAY move `default` to another revision.
- A publisher MAY replace a descriptor URL, for example to refresh an
  expiring one, as long as the digests, sizes, and filenames stay the same.
- A publisher MAY remove a revision. Clients then report it as unknown.

`default` might point to `2026.11.06.1` today and `2026.11.20.1` later. One
invocation resolves it once and verifies the download against that entry's
digests. To select the same snapshot again, pass the revision name. A caller
that also keeps the archive digest can detect a publisher that reassigned
the name.

Descriptor digests bind the download to the lookup response. They are not
receipt verification, and they do not authenticate the publisher.

Clients MUST NOT cache publication documents or reuse one after a failed
request. They send `Cache-Control: no-cache`, and publishers SHOULD serve
`index.json` with the same header. In offline mode a named lookup fails
before any network access.

(publication-receipt-selection)=

## Receipt selection and verification

The source decides whether a receipt applies, following the policy agreed in
[#208](https://github.com/conda-incubator/conda-workspaces/issues/208):

| Source declares a receipt | Client behavior |
| --- | --- |
| No | Normal archive and package checks, plus descriptor size and digest. The client requests no sibling receipt, leaves bundled packages unstaged, and reports `verified: false`. |
| Yes | The client downloads the declared receipt, checks its descriptor size and digest, and verifies it in full. Any failure aborts the operation. |

`--receipt` is an error with a published reference. To verify against another
receipt, pass the archive URL from the JSON result to quickstart directly,
where `--receipt` keeps its meaning. No option skips a declared receipt.

`--require-sha256` applies to the declared receipt's package records. It is
an error when the source declares no receipt.

A declared receipt is verified in this order:

1. The receipt's whole-archive digest passes before the client inspects or
   extracts the archive.
2. The manifest, lockfile, and package-inventory checks pass against the
   extraction staging tree. The receipt MUST bind the root manifest and the
   `conda.lock` that the installer selects.
3. Every bundled package staged for installation passes the receipt's
   identity and cache-metadata checks.

All checks finish before the client publishes the target directory, stages
bundled packages, or starts installation or a shell. The receipt verifier
owns the receipt format, as it does for
[archive URLs](archive-receipts.md).

An unsigned receipt shows that the archive is consistent with what the source
declared. It does not authenticate the publisher. Signing is tracked in
[#62](https://github.com/conda-incubator/conda-workspaces/issues/62).

## Resolution result and JSON output

Resolution does not parse workspace manifests. It returns the requested
reference, the source base, the resolved revision, the archive descriptor,
and the declared receipt descriptor. The archive path interprets the
downloaded files.

Quickstart's JSON result gains an `origin` object:

| Field | Value |
| --- | --- |
| `requested_reference` | The `owner/name[:revision]` given on the command line |
| `source_url` | Normalized source base, redacted |
| `publication_url` | Lookup URL, redacted |
| `resolved_revision` | Revision name the client selected |
| `archive` | Object with `type`, `url` (redacted), `basename`, `sha256`, and `size` |
| `receipt` | Object with `url` (redacted), `sha256`, and `size`, or null when the source declares none |

The other keys keep their archive quickstart meaning. `source` is the
redacted archive URL and `artifact` is its filename. `receipt` identifies the
declared receipt, and `verified` is true only when a declared receipt
verified. Human output reports the source, the resolved revision, the archive
digest, and the target.

Quickstart writes no origin record into the workspace. A caller that needs
one keeps the JSON result. Redacted URLs may not be replayable. The revision
name and the digests identify the content.

`--dry-run` performs the lookup, the downloads, the descriptor checks, receipt
verification, and the locked-environment preview. It returns the same
`origin` object and creates no target. If installation or the shell fails
after restoration, the target stays in place and the archive quickstart
recovery commands apply. Recovery never resolves the reference again.

## Host examples

A host needs static file storage that answers GET requests, and a publishing
job. An institute can serve this tree:

```text
https://research.example.org/workspaces/
  v1/example-org/analysis/index.json
  artifacts/analysis-2026.11.06.1.tar.zst
  artifacts/analysis-2026.11.06.1.tar.zst.receipt.json
```

The descriptors hold the absolute URLs of the two `artifacts/` files. A user
configures the root once:

```sh
conda config --set plugins.workspace_default_source https://research.example.org/workspaces/
conda workspace quickstart example-org/analysis
```

A community project can host only the lookup document and keep the archive in
its release storage:

```text
https://community.example.net/catalog/v1/example-org/analysis/index.json
https://releases.example.net/example-org/analysis/2026.11.06.1/analysis.tar.gz
```

Its entry has no `receipt` field, so the client installs with normal package
checks and leaves bundled packages unused:

```sh
conda workspace quickstart example-org/analysis:2026.11.06.1 \
  --source https://community.example.net/catalog/ --target analysis-community --no-shell
```

A publishing job does three things:

1. It uploads the archive and any receipt, then computes each descriptor's
   size and SHA-256 from the uploaded bytes.
2. It replaces `index.json` atomically, so a client sees either the old
   document or the new one.
3. It detects a concurrent update, with an ETag or storage-generation
   precondition or by serializing jobs, so one publication cannot erase
   another.

Publishers SHOULD keep the files of every listed revision. Content-addressed
paths such as `objects/sha256/<digest>/<original-filename>` keep URLs
immutable and preserve the filename that receipts match on. The 1 MiB limit
covers the whole index. A publisher close to it removes old revisions.

## Authentication and failures

Lookups, archives, and receipts all go through conda sessions and the archive
downloader. Proxy settings, TLS verification, client certificates, timeouts,
retries, offline mode, and redirect handling apply unchanged.

Credentials stay in conda's
[authentication handlers](https://docs.conda.io/projects/conda/en/stable/dev-guide/plugins/auth_handlers.html),
which `channel_settings` can select for a publication host by URL. That
selection does not turn the host into a package channel. Downloaded documents
and manifests cannot change source configuration or relax verification.

| Failure | Response |
| --- | --- |
| No source configured | Show the setup command |
| Invalid source URL | Name the setting or option and stop |
| Malformed reference | Show the reference grammar |
| Lookup returns 404 or 410 | Report that `owner/name` was not found at the source |
| Lookup returns 401 or 403 | Report an access failure, distinct from an unknown name |
| Invalid document | Report the malformed publication before any download |
| No `default` in a valid document | Ask for an explicit revision |
| Unknown revision | Name the revision |
| `--receipt` with a published reference | Point to the archive URL form |
| `--require-sha256` without a declared receipt | Report that the source declares none |
| Transport failure, or a missing archive or receipt | Report the failed download and stop |
| Size, digest, or receipt verification failure | Reject the download and clean up staging |
| Occupied target | Refuse, including an empty directory or a symlink |
| Installation or shell failure after restoration | Keep the target and print the recovery commands |

Errors use the same credential redaction and JSON error structure as archive
quickstart, and never include response bodies. A failed lookup is final. The
client does not try another source or another reading of the input.

Publishing commands, upgrades to a newer publication, synchronization,
merging local changes, remote manifest-only import, search, and organization
management are outside this convention.
