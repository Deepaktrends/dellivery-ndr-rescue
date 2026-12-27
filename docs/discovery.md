
# Dellivery NDR Rescue — Discovery & System Design

## 1. Problem Analysis and Sandbox Findings

Non-Delivery Reports (NDRs) create a significant operational problem for Indian D2C brands. When a shipment fails on its first delivery attempt, the customer may be unreachable, the address may be incorrect, or the customer may refuse the order. Unresolved cases can become Return-to-Origin (RTO) shipments, increasing costs for the brand.

The Dellivery TMS sandbox provided a dataset of 2,000 simulated NDR records across multiple brands and locations. The project was designed to help operations teams recover these shipments through shipment-specific customer conversations rather than a general-purpose chatbot.

The main findings and design considerations were:

1. **Shipment context matters:** Every conversation must be linked to a particular shipment so the agent can access the relevant delivery information and take only shipment-related actions.
2. **Uncontrolled AI actions are risky:** An LLM should not directly confirm a reattempt, invent delivery promises, or mutate TMS records without policy validation.
3. **Customer privacy matters:** Phone numbers, addresses, PIN codes and other personal information should be protected before customer messages are sent to an external AI provider.
4. **TMS operations may fail or return uncertain results:** The system must avoid duplicate operations and must not tell a customer that a delivery was rescheduled until the TMS confirms it.
5. **Human assistance is necessary:** Customers must have a way to request an operator when automation is unsuitable.

## 2. Architecture and Design Decisions

### System Flow

The application follows this flow:

TMS Sandbox → FastAPI Backend → Conversation Agent → Customer Web Chat → TMS Write-back → Operations Console

PostgreSQL stores conversation information, shipment-related state and TMS operation records. The React frontend provides the operations dashboard and customer-facing chat.

### Shipment-Specific Customer Access

An operator selects a shipment from the operations console and creates a customer chat link associated with that shipment.

The link uses a random, expiring token. The token is stored in hashed form, and the customer chat uses the associated shipment context.

This approach prevents the customer from having to search for or manually enter an AWB number. However, possession of the link establishes shipment access, not the real-world identity of the person opening it.

### Hybrid AI and Deterministic Policy

The system separates AI-assisted intent extraction from business-rule execution.

- `backend/gemini_gateway.py` integrates the Gemini provider and extracts structured customer intent.
- `backend/pii_redactor.py` and related privacy utilities help remove sensitive information before external AI processing.
- `backend/conversation_agent.py` applies the application's conversation and delivery-recovery rules.
- Customer confirmation is required before a rescheduling operation is submitted to the TMS.
- Rescheduling dates are validated using the configured IST date window and Sunday restrictions.
- STOP requests are treated as opt-out instructions and automation must stop for that customer.

AI output is therefore treated as input to the decision process, not as permission to perform an external operation.

### Reliable TMS Write-back

TMS operations are recorded in the database and use idempotency protection to reduce duplicate writes.

The backend also accounts for rate limits and uncertain external API responses. Where a response is uncertain, the system must reconcile the shipment state rather than immediately reporting success.

A customer-facing success message is returned only after the backend receives confirmation of the relevant TMS operation.

### Human Handoff

When a customer requests human assistance, the conversation can be moved into a human-controlled state. Automated replies are paused while the operator handles the conversation.

The operations console provides visibility into the conversation and supports operator actions.

## 3. Product Experience

### Operations Console

The deployed `/ops` dashboard provides:

- NDR totals and recovery-related KPI cards.
- Contacted, resolved, rescued and rescheduled metrics.
- Search and filters for shipments, brands, statuses and reasons.
- Shipment conversation history and timeline.
- TMS operation details and shipment information.
- Brand configuration access.
- An option to open a shipment-specific customer chat.
- Human takeover and conversation management capabilities.

### Customer Chat

The `/chat/:token` interface is a mobile-friendly, WhatsApp-style web experience. It is connected to an individual shipment and polls for conversation updates and human-control state.

The current implementation simulates the customer messaging channel; it is not a direct WhatsApp Business API integration.

## 4. Known Limitations and Future Improvements

1. **Authentication and authorization:** The current evaluator demo exposes the operations console without a full production login and role-based access system. Production use requires authentication, authorization and tenant-scoped access controls.
2. **Messaging channel:** The customer experience is a web-chat simulation. WhatsApp Business API integration, delivery receipts and official messaging templates are future work.
3. **AI abuse protection:** The public demo needs stronger production-grade request limits, usage quotas and monitoring to protect the server-side AI API key from excessive use through public endpoints.
4. **Scaling:** The current deployment uses a single application process. Horizontal scaling should use shared rate limiting and a suitable background-job system.
5. **Operational readiness:** Production deployment should include monitoring, alerting, backup and recovery procedures, and security review.

The current system demonstrates the core NDR recovery workflow against the Dellivery sandbox while keeping AI interpretation separate from deterministic business rules and TMS operations.
