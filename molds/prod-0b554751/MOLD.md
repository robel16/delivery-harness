# Product Mold: Contract check shop (prod-0b554751)
- **Version:** `1.1.0`
- **Run ID:** `01a282e9-34f1-779b-9ddd-61bca7002a77`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\check-change-1.jsonl`

## Goal
Process customer requests and payments, ensuring every refund is also posted in the approvals channel.

## Escalation Rules (Human Handoff)
- **esc-default-payment-failure** `[DEFAULT]`: Payment processing fails unexpectedly (Source: `software/payments@1.0.0` — Standard operational safeguard for payment processing failures.)

## Rules
- **rule-refund-approval-channel — Post every refund to approvals channel**: When a refund is processed -> Post the refund notification/details to the #approvals teamchat channel
  - Numbers: `{}` | Source: `request_text`
  - Reason: Explicitly requested by client to post every refund in #approvals.

## Approval Gates
- Channel `teamchat`, threshold `0` cents (`>=`) — Source: `request_text`

## Handled Event Kinds
- `payments_refund`: Process refund and post notification to #approvals (Source: `request_text`)
- `webhook`: Receive and acknowledge inbound webhook events (Source: `software/helpdesk@1.0.0`)
- `timer`: Trigger scheduled maintenance and recurring tasks (Source: `software/teamchat@1.0.0`)
- `error`: Catch and log system faults and brownouts (Source: `software/payments@1.0.0`)
