# Wrench · Self-hosted AI assistant

Wrench reads two Gmail inboxes and public Bengaluru hackathon listings, then sends deadline briefings and registration alerts to a private Telegram chat. It runs on an old Lenovo laptop with 2 GB of RAM. Clear deadlines and public registration alerts work without a model or a paid AI subscription.

I started Wrench as a second-year Computer Science (AI & ML) student at RVCE. I was missing college deadlines and hackathon registrations in email and wanted a low-cost, self-hosted alternative for that part of a personal AI assistant.

## What works today

| Workflow | Behavior |
| --- | --- |
| Gmail intake | Checks personal and college Gmail every five minutes with read-only OAuth. Stores checkpoints and derived items in SQLite. |
| Deadlines | Uses local rules first. Sends a 7 a.m. IST briefing and an urgent alert for a newly received, confirmed deadline due before the next briefing. Marks ambiguous items for review. |
| Hackathons | Detects registration openings in mail and public Bengaluru listings from Techsnap, Unstop, and Devfolio. Checks Techsnap and Unstop hourly and Devfolio every six hours. |
| Duplicate detection | Matches recognizable platform links or an exact normalized title and cutoff date. Renamed listings with different links and cutoff dates can still produce duplicates. |
| Telegram | A paired private chat can request a fresh pass with `/checkmail`, see the saved agenda with `/brief`, and check host status with `/health`. |
| Operations | systemd user services schedule scans and delivery. Known send failures are retried. Ambiguous sends are flagged for review. Local SQLite backups rotate across seven weekday slots. |

The deployment audit on **18 December 2026** confirmed successful checks of both mailboxes, three daily briefings recorded as sent, and two hackathon opening alerts recorded as sent. One additional briefing was marked covered by an earlier briefing. A real `/checkmail` produced a Telegram acknowledgement and result during a separate live test. The latest observed Devfolio run returned zero qualifying Bengaluru listings. Its adapter ran, but an actual Devfolio-origin alert has yet to be verified.

## Architecture

```mermaid
flowchart LR
    Gmail["Two Gmail inboxes"] --> Mail["Bounded read-only sync"]
    Mail --> Rules["Local filtering and date extraction"]
    Rules --> Store[("SQLite agenda and outbox")]
    Rules -->|"Optional redacted excerpts"| Model["OpenRouter extraction"]
    Model -->|"Evidence checked locally"| Store
    Feeds["Techsnap, Unstop and Devfolio"] --> Public["Bengaluru registration scanner"]
    Public --> Store
    Phone["Private Telegram chat"] --> Listener["Owner-only command listener"]
    Listener --> Mail
    Listener --> Store
    Store --> Delivery["systemd scheduler and delivery"]
    Delivery --> Phone
    Store --> Backup["Local rotating backups"]
```

[See how an email or listing becomes an alert](docs/workflows.md).

SQLite keeps the mail cursor, agenda, duplicate keys, and delivery records on the same machine without a database service. The model is used for difficult cases and has no access to Gmail credentials or tools. Gmail text is read by the local process. Telegram receives selected titles and summaries, and optional model requests send allowlisted excerpts to OpenRouter.

## Reference hardware and stack

| Component | Verified setup |
| --- | --- |
| Host | Repurposed Lenovo G570 running headless Debian 13.8 |
| CPU | Intel Pentium **B940** at 2.00 GHz, two cores and two threads, verified with `lscpu` |
| RAM and disk | 2 GB installed, 1,851 MiB reported by Linux, 465.8 GiB spinning disk, 1,989 MiB swap |
| Runtime | Python 3.13, SQLite, systemd user services, Requests, curl |
| Integrations | Gmail API with desktop OAuth and PKCE, Telegram Bot API, public listings, optional OpenRouter |

One observed combined public scan used **2.566 CPU seconds** and **31.2 MiB peak memory**, as reported by systemd. This is a single job measurement and excludes whole-system power and other processes.

## Operating costs

| Cost | What is known |
| --- | --- |
| Hosting | Runs on an already-owned laptop. No rented host is required by this deployment. |
| Model inference | Optional requests target a free model and set allowed prompt, completion, and request prices to zero. Availability and quotas can change. Provider billing records were not inspected. |
| Electricity | Wall power and monthly energy have not been measured. A single battery discharge reading while plugged in cannot establish wall draw. |

For a measured electricity cost, multiply the wall meter’s energy reading in kWh by your local per-kWh tariff. With a representative average power reading, use `average watts × hours ÷ 1,000` to estimate kWh. No savings claim is based on these formulas.

## Try it offline

On Linux with Python 3.13 and system time zone data, run:

```sh
python3 -B examples/daily_report.py
```

The command runs the production scheduler against synthetic records in a temporary database. [View the generated report](examples/daily-report.txt).

## Run it on Debian

1. Install the runtime packages using your normal administration process.

   ```sh
   sudo apt install python3 python3-requests ca-certificates curl tzdata
   ```

2. As the account that will run the assistant, copy the runtime files into the locations referenced by the bundled units.

   ```sh
   install -d -m 0700 "$HOME/lenassistant" "$HOME/.local/state/lenassistant"
   install -m 0600 app/*.py "$HOME/lenassistant/"
   install -d "$HOME/.config/systemd/user"
   install -m 0644 app/*.service app/*.timer "$HOME/.config/systemd/user/"
   ```

3. For Gmail, enable the Gmail API in your Google Cloud project. Create a **Desktop app** OAuth client, configure its audience, and add both mailboxes as test users if you use External Testing. Transfer the downloaded JSON privately to the host as `~/.local/state/lenassistant/google.json` and set mode `0600`. The app asks for `gmail.readonly` and requires distinct Gmail accounts for the two slots. College-managed accounts may require administrator approval. [Google desktop OAuth guide](https://developers.google.com/identity/protocols/oauth2/native-app)

   On a headless host, open this SSH session from the machine with your browser. Substitute your private SSH destination and use a login that permits local forwarding.

   ```sh
   ssh -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 USER@HOST
   cd ~/lenassistant
   python3 -B gmail_auth.py personal
   python3 -B gmail_auth.py college
   ```

   Run the two authorizations sequentially in that session, opening each Google URL in your local browser. Gmail refresh tokens for External Testing expire after seven days. This version requires repeating consent when a grant expires. [Google refresh-token expiry rules](https://developers.google.com/identity/protocols/oauth2#expiration)

4. Create your own Telegram bot with BotFather. In an interactive terminal on the host, run the pairing prompt, enter the token privately, then open the printed link and press **Start** in your private chat.

   ```sh
   cd ~/lenassistant
   python3 -B assistant.py pair
   ```

5. Optional model extraction requires consent to send redacted excerpts and an OpenRouter key. Skip this step to run local extraction. The current integration selects one free model in code. [OpenRouter routing options](https://openrouter.ai/blog/insights/model-routing/)

   ```sh
   python3 -B openrouter_trial.py setup
   ```

6. Start the app and verify each workflow. Public discovery can run with just Telegram pairing. Enable the Gmail timer after authorizing the inboxes. If the service should start at boot without an interactive login, ask the host administrator to enable systemd lingering for your account.

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now lenassistant-chat.service lenassistant.timer
   systemctl --user enable --now lenassistant-public-hackathons.timer
   systemctl --user list-timers --all
   cd ~/lenassistant
   python3 -B assistant.py status
   ```

   For Gmail, enable the timer after authorizing both inboxes.

   ```sh
   systemctl --user enable --now lenassistant-mail.timer
   ```

   Send `/checkmail` from the paired chat after Gmail is authorized. Use `journalctl --user -u lenassistant-mail.service -n 20` to inspect a failed or delayed pass locally. Treat logs and the SQLite database as private.

## Tests and limitations

```sh
python3 -B inbox_test.py
python3 -B sync_test.py
python3 -B examples/daily_report.py
```

- The initial mail backfill is keyword-filtered and capped. PDFs, attachments, and many date formats still need human review.
- Public coverage depends on the source listings and their freshness. Devfolio reads public page data, and Unstop uses its public search endpoint. Upstream page or schema changes can break these adapters.
- Cross-source matching can use links in visible email text. A URL hidden behind an HTML button may be lost during mail-to-text conversion.
- Time and display conventions are set to India Standard Time. Public listing URLs should be checked on the organizer’s site before registering.
- The SQLite database and backups contain derived mail information and are stored on the same disk. Delivery uses retries and persists ambiguous outcomes for manual review.
- Planned work includes a reproducible extraction benchmark, a second model provider, attachment-aware extraction, and off-host backups. Nebius Token Factory is a candidate for the benchmark.

[Security and data handling](docs/security.md)
