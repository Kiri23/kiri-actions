# kiri-actions

Reusable GitHub Actions for tracking repository activity in GitHub Projects v2.

## `pm-actividad`

Records default-branch commits, pull requests, and issues into a daily draft item inside a GitHub Project v2:

```text
🤖 2026-10-03 · Docs · actividad
```

It also keeps each PR and issue item in sync on the same project (Area, Status, completion date, and archiving closed unmerged PRs), while preserving any manual notes written below a `**Notas**` heading.

Because this action lives in a public repository, **both public and private repositories** can call it directly with a single workflow stub and a single `project`-scoped token — no extra read PAT or sparse checkout is required.

### Prerequisites

Before enabling the workflow, ensure your GitHub Project v2 has:

- A single-select area field (default `Área`) containing the option passed in `area`.
- A `Status` single-select field with the options configured in `status-done`, `status-review`, and `status-backlog` (defaults: `Done`, `In review`, `Backlog`).
- The completion date field (default `Hecho el`) is created automatically if missing.

> **Language note:** Activity draft titles, section headers, status labels (`abierto`/`mergeado`/`cerrado`/`editado`), and diagnostic messages are currently emitted in Spanish.

### Usage

Create `.github/workflows/pm-actividad.yml` in your repository (for example `acme/demo-repo`) and store a classic PAT with only the `project` scope in the `PM_TOKEN` repository secret:

```yaml
name: pm-actividad

on:
  push:
  pull_request:
    types: [opened, closed, reopened]
  issues:
    types: [opened, closed, reopened, edited]

# Avoid `concurrency`: merging a PR that closes an issue fires push,
# pull_request, and issues simultaneously. Concurrent writes are merged
# and verified by the action itself.

permissions:
  contents: read

jobs:
  actividad:
    # For personal repositories, limit runs to the owner.
    # For organization repositories, remove this `if:` or check an allowlist of logins.
    if: github.event.sender.login == github.repository_owner
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      # Prefer pinning a release tag (for example @v1) or commit SHA once published.
      - uses: Kiri23/kiri-actions/pm-actividad@main
        with:
          project-number: 1
          area: Docs
          timezone: UTC
          token: ${{ secrets.PM_TOKEN }}
```

Fork pull requests and Dependabot runs do not receive repository secrets; when `token` is empty, the action logs a short notice and exits with code `0`.

### Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `project-number` | yes | — | GitHub Projects v2 number (for example `1`). |
| `area` | yes | — | Option name in the project's Area single-select field (for example `Docs`). |
| `token` | yes | — | Classic PAT with only the `project` scope. Empty values skip cleanly with exit `0`. |
| `owner` | no | `${{ github.repository_owner }}` | GitHub Project owner login (for example `octocat` or `acme`). |
| `owner-type` | no | `user` | Project owner type: `user` or `organization`. |
| `timezone` | no | `UTC` | IANA timezone used to map event timestamps to local dates (validated with `zoneinfo`). |
| `field-area` | no | `Área` | Name of the single-select field storing the area. |
| `field-status` | no | `Status` | Name of the single-select field storing item status. |
| `field-done-date` | no | `Hecho el` | Name of the date field storing completion dates (auto-created if missing). |
| `status-done` | no | `Done` | Status option applied to completed items and daily activity drafts. |
| `status-review` | no | `In review` | Status option applied when a non-draft PR opens. |
| `status-backlog` | no | `Backlog` | Status option applied when an issue opens without a status. |
| `pin-prefix` | no | `📍` | Status prefix marking pinned items that automation must never modify. |
| `live-status-rules` | no | `""` | Optional multiline TSV (`owner/repo#N<TAB>regex<TAB>status_if_nonzero<TAB>status_if_zero`) deriving an open issue's status from its body. |
| `dry-run` | no | `"false"` | When `"true"`, prints the diff and planned writes without mutating GitHub. |

### Behavior Highlights

- **Idempotent merging & race recovery**: Concurrent events merge into the oldest matching daily draft (`🤖 YYYY-MM-DD · <Area> · actividad`), remove duplicate drafts only after writing the merged body, and re-verify against GraphQL search index lag.
- **Human notes preserved**: Anything written under an exact `**Notas**` line at the end of the draft body is preserved byte-for-byte across updates and never redacted. Manual lines added *above* `**Notas**` fail safely rather than being overwritten.
- **Sensitive-text guard**: Commit messages and titles containing financial amounts or account digit runs are redacted before publishing into the daily draft.
- **Minimal token scope**: All project queries avoid reading private repository `content`, so a PAT with only the `project` scope works on private repositories.

### Running Tests

```bash
python3 -m unittest discover -s pm-actividad -v
```

### License

MIT — see [LICENSE](LICENSE).
