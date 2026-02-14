# Agent Enterprise Requirements & API Endpoints

This document outlines the backend API endpoints needed, fixes implemented, and items that are out of scope for the agent code.

---

## ✅ Fixes Implemented in agent.py

### A) Organization ID Consistency
- **Before**: `create_appointment_via_api()` accepted `organization_id` as parameter
- **After**: Uses `_ensure_organization_id()` internally to prevent drift/mismatches

### B) & C) Patient Lookup Priority Order
- **Before**: Searched by `full_name + DOB` only, risking duplicates
- **After**: Safe priority order:
  1. Phone exact match (normalized) → most reliable
  2. Email exact match (case-insensitive)
  3. Full name + DOB (fuzzy fallback)
- Also updates incomplete records (e.g., "Sarah" → "Sarah Johnson")

### D) Timezone Handling
- **Before**: `datetime.replace(tzinfo=tz)` which doesn't convert, just assigns
- **After**: Properly treats input as local org time, compares local-to-local

### E) API Error Mapping
- **Before**: String matching on error messages
- **After**: Standardized error codes with user-friendly message mapping:
  - `slot_already_booked` → "That time slot was just taken"
  - `invalid_api_key` → "Having trouble with booking system"
  - `invalid_service` → "Service isn't available"
  - `invalid_datetime` → "Issue with date or time"
  - `invalid_patient` → "Couldn't find patient record"
  - `invalid_provider` → "Provider isn't available"
  - `timeout` → "Taking longer than usual"
  - `validation_error` → "Missing some information"

### F) Correlation IDs & Structured Logging
- Added `_log_context()` helper returning `{agent_id, organization_id, call_id}`
- All logs now include: `agent_id`, `org_id`, `call_id`, `latency_ms`
- API calls include `X-Call-ID` header for request tracing
- Log format: `event_name | key=value | key=value`

### Idempotency Key Support
- **Appointments**: `_generate_idempotency_key()` using SHA256 hash of:
  - `org_id:patient_id:provider_id:date:time:service_type_id:call_id`
- **Call Creation**: Hash of `agent_id:organization_id:room_name`
- **Transcript**: Hash of `room_name:agent_id:call_ended_at` (truncated to minute)
- All sent as `Idempotency-Key` header to prevent duplicates on retry

---

## 🔌 Backend API Endpoints Required

### Currently Used (Working)

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/appointments/agent` | POST | Create appointment (with SMS/email) |
| `/providers/agent/available-slots` | POST | Check availability |
| `/calls/agent` | POST | Create call record |

### Endpoints to Add/Update

#### 1. `POST /appointments/agent` (Update Required)

**Request Headers:**
```
X-API-Key: {agent_api_key}
X-Call-ID: {call_id}  # NEW - for tracing
Idempotency-Key: {hash}  # NEW - prevent duplicates
```

**Request Body:**
```json
{
  "organization_id": "uuid",
  "patient_id": "uuid",
  "provider_id": "uuid",
  "appointment_date": "YYYY-MM-DD",
  "appointment_time": "HH:MM:SS",
  "service_type_id": "uuid",
  "agent_id": "uuid",
  "call_id": "uuid",  // Optional - links to call record
  "send_sms": true,
  "send_email": true
}
```

**Response (201):**
```json
{
  "appointment": {
    "appointment_id": "uuid",
    ...
  },
  "notifications": {
    "sms": {"sent": true, "success": true},
    "email": {"sent": false, "success": false, "message": "..."}
  }
}
```

**Error Codes to Return:**
- `409` - Slot conflict (idempotency check should return existing appointment)
- `401` - Invalid API key
- `422` - Validation error (include field names in response)
- `400` - Bad request

**Idempotency Behavior:**
- If `Idempotency-Key` matches an existing request, return the original response
- Do NOT create a duplicate appointment

#### 2. `POST /patients/agent` (NEW - Recommended)

Move patient create/update logic to backend for security.

**Request:**
```json
{
  "organization_id": "uuid",
  "full_name": "string",
  "date_of_birth": "YYYY-MM-DD",
  "phone": "+1XXXXXXXXXX",  // Normalized
  "email": "email@example.com"
}
```

**Response:**
```json
{
  "patient_id": "uuid",
  "is_new": true,
  "updated_fields": ["phone", "email"]
}
```

**Lookup Priority (backend enforced):**
1. Phone match
2. Email match
3. Name + DOB match

#### 3. `GET /providers/agent` (NEW - Recommended)

Replace direct Supabase provider queries.

```json
GET /providers/agent?organization_id={}&service_type_id={}

Response:
{
  "providers": [
    {"provider_id": "uuid", "name": "Dr. Smith", ...}
  ]
}
```

#### 4. `GET /service-types/agent` (NEW - Recommended)

Replace direct Supabase service type queries.

```json
GET /service-types/agent?organization_id={}

Response:
{
  "service_types": [
    {"service_type_id": "uuid", "name": "Cleaning", "duration_minutes": 30, ...}
  ]
}
```

---

## 🔐 Out of Scope (Requires Infrastructure/Policy Changes)

### 1. Remove Service Role Key from Agent
**Current State:** Agent uses `SUPABASE_SERVICE_ROLE_KEY` directly
**Enterprise Requirement:** Agent should only use scoped `AGENT_API_KEY`

**Migration Path:**
1. Create all endpoints listed above in backend
2. Backend uses service role key
3. Agent only calls backend with agent API key
4. Remove `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` from agent env

**Priority:** HIGH (security risk)

### 2. Structured State Machine
**Current State:** LLM follows prompts, can drift
**Enterprise Requirement:** Enforce state transitions

**Implementation (not in agent.py):**
```python
class CallState:
    stage: str  # "greeting", "collect_service", "collect_date", etc.
    collected: Dict[str, Any]
    last_tool_result: Optional[str]
    
    def can_transition_to(self, next_stage: str) -> bool:
        # Validate required fields before allowing transition
        pass
```

**Priority:** MEDIUM (UX consistency)

### 3. Structured JSON Logging
**Current State:** String-formatted logs with pipe separators
**Enterprise Requirement:** JSON logs for log aggregation (Datadog, CloudWatch)

**Example:**
```python
import json

def structured_log(event: str, **kwargs):
    log_entry = {
        "event": event,
        "timestamp": datetime.utcnow().isoformat(),
        "agent_id": ...,
        "call_id": ...,
        **kwargs
    }
    logger.info(json.dumps(log_entry))
```

**Priority:** MEDIUM (operational)

### 4. Compliance & Retention
**Requirements:**
- Transcript storage with access controls
- Retention policies (auto-delete after N days)
- PHI redaction before storage
- Audit logs for access
- BAA with vendors (Supabase, LiveKit, OpenAI, etc.)

**Priority:** HIGH for HIPAA environments

### 5. Error Boundaries / Typed Exceptions
**Current State:** `try/except Exception` with generic handling
**Enterprise Requirement:** Typed exceptions for different failure modes

```python
class AppointmentError(Exception):
    pass

class SlotConflictError(AppointmentError):
    pass

class ValidationError(AppointmentError):
    field: str
    message: str
```

**Priority:** LOW (code quality)

---

## 📋 Summary Checklist

### Implemented ✅
- [x] Organization ID consistency
- [x] Phone-first patient lookup
- [x] Proper timezone handling
- [x] Standardized error codes/messages
- [x] Correlation IDs in logs
- [x] Idempotency key support

### Backend Changes Needed 🔧
- [ ] `POST /appointments/agent`: Add `Idempotency-Key` + `X-Call-ID` header support
- [ ] `POST /calls/agent`: Add `Idempotency-Key` header support
- [ ] `POST /calls/agent/transcript/rough`: Add `Idempotency-Key` + `X-Call-ID` header support
- [ ] All endpoints: Return standardized error codes (422 with field info)
- [ ] Create `POST /patients/agent` endpoint (with idempotency)
- [ ] Create `GET /providers/agent` endpoint
- [ ] Create `GET /service-types/agent` endpoint

See `BACKEND_API_SPEC.md` for detailed endpoint specifications.

### Out of Scope (Infrastructure) 🏗️
- [ ] Remove service role key from agent
- [ ] Implement state machine
- [ ] JSON structured logging
- [ ] Compliance/retention policies
- [ ] Typed exceptions

---

## Database Migrations Needed

The `link_appointments_calls.sql` file already provides:
- `call_id` column on `appointments` table
- `appointment_id` column on `calls` table
- Trigger for bidirectional linking

No additional migrations required for current fixes.

