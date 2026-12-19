# Product Mold: Contract check shop (prod-ac8ab8e8)
- **Version:** `1.1.0`
- **Run ID:** `01a28d15-9970-74c8-ab60-b25b11305e2b`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\check-change-1.jsonl`

## Goal
Ensure every refund action is posted in the #approvals channel for visibility and tracking.

## Escalation Rules (Human Handoff)

## Rules
- **refund-post-approval-channel — Post every refund in #approvals channel**: When a refund is issued -> Post a message about the refund in the #approvals channel
  - Numbers: `{}` | Source: `request_text`
  - Reason: Explicit client request to post every refund in #approvals channel.

## Approval Gates

## Handled Event Kinds
- `refund_issued`: Trigger posting refund details to #approvals channel (Source: `request_text`)
