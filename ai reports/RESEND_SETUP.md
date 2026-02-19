# Resend Inbound Setup (EASA)

## 1) Inbound address
- Use: `@ierkieorko.resend.app`
- Example: `easa-notices@ierkieorko.resend.app`

## 2) Webhook
- URL: `https://yourapp.com/webhooks/easa-inbound`
- Events: `email.received`
- Signing secret: set as `RESEND_WEBHOOK_SECRET`

## 3) Environment variables (server)
- `RESEND_WEBHOOK_SECRET=whsec_...`
- `RESEND_API_KEY=re_...`

## 4) Test
- Send a test email to the inbound address
- Confirm records are created in `regulation_notices`

## Notes
- EASA emails should include one or more links to EASA regulation pages.
- We fetch the EASA page and store `easa_text` for summaries.
