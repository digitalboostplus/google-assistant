---
description: Deploy Gmail automations to Modal for scheduled execution
---

# Modal Setup Guide

Follow these steps to deploy your Gmail scripts to [Modal](https://modal.com) for scheduled, serverless execution.

## 1. Install Modal CLI
```powershell
pip install modal
```

## 2. Authenticate
```powershell
modal token set
```

## 3. Create Secrets
The Modal app requires three secrets for authentication. Run these commands to create them (replace with your actual data):

### Gemini API Key
```powershell
modal secret create gemini-secrets GEMINI_API_KEY=AIzaSyBduImu5xEAMsqgOlbVKDkQHvBki1Ic5QM

### Gmail Secrets
We need to store the contents of your `credentials.json` and `token.json` as strings.

**On Windows (PowerShell):**
```powershell
$creds = Get-Content execution\credentials.json -Raw
$token = Get-Content execution\token.json -Raw
modal secret create gmail-secrets GMAIL_CREDENTIALS="$creds" GMAIL_TOKEN="$token"
```

## 4. Sync Data to Cloud
Upload your local style database and labeling rules to Modal's persistent storage:
```powershell
modal run modal_app.py::upload_data
```

## 5. Initialize & Test
Create the Network File System (NFS) and run a dry-run test:
```powershell
modal run modal_app.py::test_all --dry-run
```

## 5. Deploy
Deploy the application to Modal. This will start the scheduled cron jobs.
```powershell
modal deploy modal_app.py
```

## 6. Monitor
Check your [Modal Dashboard](https://modal.com/apps) to see the logs and upcoming scheduled runs for:
- `organize_daily` (Every 10 minutes)
- `cleanup_daily` (Every 10 minutes)
- `draft_responses_periodic` (Every 10 minutes)

---

> [!NOTE]
> All scripts are in **SAFE MODE**. They only modify labels or create drafts; they **do not send emails** automatically.
