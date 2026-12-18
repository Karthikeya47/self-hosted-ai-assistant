# Security and data handling

- The service uses read-only Gmail OAuth. The authorization callback binds to loopback and checks OAuth state and PKCE. A headless installation can run the browser step through an SSH local tunnel.
- Use a dedicated, unprivileged service account. Keep the state directory mode `0700` and credential files mode `0600`. Gmail and OpenRouter validate credential file permissions when reading. Telegram relies on the private directory and its secure pairing write.
- The Telegram listener accepts messages only from the paired sender in the paired private chat. Delivery includes derived titles and summaries. The chat is an external destination and should be treated as private.
- The optional model path strips links and email addresses and applies a vocabulary allowlist before sending excerpts. This reduces exposure. It is a heuristic and residual information can still be present. Leave the OpenRouter key unset if you want extraction to stay local.
- Treat the database, backups, logs, and OAuth callback URLs as sensitive. File permissions do not protect them against root access, disk theft, or code execution under the service account. Backups are local and use the same disk.
- Review the exact staged files and history before any public push. If a credential is ever committed, revoke or rotate it and coordinate any history cleanup before publishing. A later deletion or ignore rule does not remove an earlier Git object.
