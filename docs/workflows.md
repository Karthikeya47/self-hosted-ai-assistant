# Workflows

## Incoming email

```mermaid
flowchart TD
    Trigger["Five-minute timer or /checkmail"] --> Fetch["Read both mailboxes in bounded batches"]
    Fetch --> Cursor["Check saved message IDs and cursors"]
    Cursor --> Filter["Filter by task or event signals"]
    Filter -->|"Relevant"| Extract{"Clear date or opening?"}
    Filter -->|"Discarded"| Seen["Record the message as processed"]
    Extract -->|"Yes"| Save["Save agenda item or queue opening alert"]
    Extract -->|"Ambiguous"| Review["Save for review"]
    Review -.->|"Optional"| AI["Redact and ask the model"]
    AI -->|"Validated evidence"| Save
    Save --> Tick["Minute scheduler"]
    Review --> Tick
    Tick --> Digest["Daily briefing at 7 a.m. IST"]
    Tick --> Urgent["Urgent cutoff before the next briefing"]
    Tick --> Dispatch["Deliver queued opening alerts and replies"]
    Digest --> Dispatch
    Urgent --> Dispatch
    Dispatch --> Telegram["Paired private Telegram chat"]
```

## Public registrations and delivery

```mermaid
flowchart TD
    Timer["Hourly systemd timer"] --> Sources["Techsnap and Unstop each run, Devfolio every six hours"]
    Sources --> Check{"Bengaluru venue and open registration?"}
    Check -->|"Yes"| Identity["Look up registered platform link or normalized title and cutoff"]
    Mail["Opening detected in Gmail"] --> Identity
    Identity --> Duplicate{"Opening already queued or sent?"}
    Duplicate -->|"No"| Outbox[("Commit to SQLite outbox")]
    Duplicate -->|"Yes"| Retain["Keep the existing alert"]
    Outbox --> Send["Send from the minute worker"]
    Send -->|"Telegram accepted"| Receipt["Record Telegram message ID"]
    Send -->|"Known retryable failure"| Retry["Retry later"]
    Send -->|"Delivery uncertain"| Inspect["Record for manual review"]
    Retry --> Send
```

Public scans accept explicit local city evidence and provider registration status. Exact platform IDs can match even when email subjects differ. Title-and-cutoff matching is a fallback, so cases with no shared identifier can require manual reconciliation. A duplicate registration notice does not cancel a separately scheduled deadline.
