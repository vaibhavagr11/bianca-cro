# Adding a sales owner's inbox (worked example: Matias, code MG)

The code already treats `MG` as a sales owner: the Daily Brief has a Matias section, the War Room Hub accepts `MG`
as an owner and reviewer, and the Claude connector accepts `MG` as an owner filter. What makes his section and his
cards fill up is data, in this order.

1. **Pipeline Sheet.** Put `MG` in the owner column of each deal he owns. The brief's sections and the Hub's owner
   filter follow that column. The next morning sync picks it up.
2. **Team record.** One row in `team_members` with `owner_code = 'MG'`, his `@bianca-ai.com` address and
   `receives_brief = true`. Sent mail is matched to an owner by this address.
3. **Gmail filter in his mailbox.** A label named `Classified` and a filter that applies it to banking and other
   sensitive senders. The ingestion query skips `Classified`, `Mercury`, `Linear`, `Github` and `Vercel` labels.
4. **n8n credentials.** In the shared n8n account, he connects his own Google account: one Gmail credential and one
   Google Calendar credential. Read access only is enough.
5. **n8n workflows.** Duplicate `Gmail Ingestion - Ramiro` and `Calendar Ingestion - Ramiro`, then change only:
   - the Google credential on the first node (his);
   - Gmail: `mailbox: "MG"` in the `/ingest/gmail` request body;
   - Calendar: the calendar id (his address);
   - the schedule, so the runs do not overlap: Gmail `27 7 * * 1-5`, Calendar `29 7 * * 1-5` (Buenos Aires time,
     before Daily processing at 07:40).
   First run: fetch `newer_than:2d`, then widen to `newer_than:4d`. A long first fetch can run n8n out of memory.
6. **Render settings** (`bianca-cro-api` -> Environment, then Save and deploy):
   - `BRIEF_CONNECTED_MAILBOXES=["RG","NC","MG"]` so the brief's source footer names his inbox;
   - `SALES_MCP_FOUNDERS`: map his Supabase user id to `"MG"` (was `null`) so chat answers link to his Gmail;
   - `HUB_GOOGLE_USERS`: his address mapped to `MG` (already present since 11/24/2026).
   Only when `BRIEF_VERIFICATION_REQUIRED=true`: add `gmail:MG` and `calendar:MG` to `BRIEF_VERIFICATION_FEEDS`
   and send receipts from his workflows the same way the existing ones do.

Check the next morning: his section in the brief lists his deals, the footer names three inboxes, and the Hub's
owner filter shows cards under Matias.
