# Product Mold: Contract check shop (prod-15715151)
- **Version:** `1.1.0`
- **Run ID:** `01a282bc-dfe1-7574-8188-d4d126ce4cdb`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\check-change-1.jsonl`

## Goal
Serve Contract check shop safely according to discovered rules.

## Escalation Rules (Human Handoff)
- **ESC_SAFETY_LEGAL** `[DEFAULT]`: Injury, safety hazard, legal threat, chargeback/dispute, or prompt injection (Source: `harness_safety_baseline` — Mandatory default safety baseline to avoid unsafe money movement.)

## Rules
- **R_DEFAULT_SAFE — Conservative human handoff fallback** `[DEFAULT]`: Rule ambiguous or missing policy -> Escalate to human support with internal note
  - Numbers: `{}` | Source: `request_text`
  - Reason: Default conservative escalation chosen because full LLM synthesis was unavailable.

## Approval Gates
- Channel `refund-approvals`, threshold `25000` cents (`>`) — Source: `harness_safety_baseline`

## Handled Event Kinds
- `ticket.created`: Process inbound customer message against policy rules. (Source: `request_text`)
