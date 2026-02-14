---
description: Clean up Gmail inbox — archive old emails and unsubscribe from mailing lists
---

# Gmail Cleanup Workflow

## Prerequisites

1. **Python 3.10+** with packages:
   ```
   pip install google-auth-oauthlib google-api-python-client requests
   ```

2. **Google Cloud credentials** (`execution/credentials.json`)
   - Same credentials used by the organize/review Gmail scripts
   - Scopes: `gmail.modify`, `gmail.labels`, `gmail.compose`
   - Delete `execution/token.json` if upgrading scopes from a previous script

## Usage

### Archive old emails (remove from Inbox, keep in All Mail)

```powershell
# Preview what will be archived
// turbo
python execution/cleanup_gmail.py --archive --dry-run --days 90

# Archive for real
python execution/cleanup_gmail.py --archive --days 90

# Archive including starred emails
python execution/cleanup_gmail.py --archive --days 90 --no-keep-starred
```

### Unsubscribe from mailing lists

```powershell
# Generate mailing list report only
// turbo
python execution/cleanup_gmail.py --unsubscribe --dry-run

# Create draft unsub emails + HTTP unsubscribe
python execution/cleanup_gmail.py --unsubscribe --auto-unsubscribe
```

### Full cleanup

```powershell
# Archive + unsubscribe in one run
python execution/cleanup_gmail.py --archive --unsubscribe --auto-unsubscribe --days 90
```

## Options

| Flag | Description | Default |
|------|-------------|---------|
| `--archive` | Archive emails older than `--days` | — |
| `--unsubscribe` | Detect mailing lists | — |
| `--dry-run` | Preview without changes | off |
| `--auto-unsubscribe` | Create draft emails for mailto unsubs, HTTP GET for URL unsubs | off |
| `--days N` | Archive cutoff in days | 90 |
| `--keep-starred` | Skip starred emails | on |
| `--no-keep-starred` | Include starred emails | — |
| `--output-dir` | Report output directory | `.tmp/gmail-cleanup` |

## Output

- **Archive**: Removes `INBOX` label from old emails (they remain in All Mail)
- **Unsubscribe report**: `.tmp/gmail-cleanup/unsubscribe-report-YYYY-MM-DD.md`
- **Draft emails**: Created in Gmail Drafts for manual review before sending

## Troubleshooting

- **Scope error**: Delete `execution/token.json` and re-run
- **Slow listing**: The optimized version only collects message IDs (~seconds for 10K+ emails)
- **Rate limits**: Built-in delays between batches; increase `time.sleep()` if hitting 429s
