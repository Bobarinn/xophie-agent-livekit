# Supabase to Backend API Migration Plan

This document lists all direct Supabase database calls in `agent.py` that need to be migrated to backend API endpoints.

---

## ⚠️ Security Issue

The agent currently uses `SUPABASE_SERVICE_ROLE_KEY` which grants **full database access**. This is a security risk if the agent runtime is compromised.

**Target State**: Agent should ONLY call backend APIs with a scoped `AGENT_API_KEY`.

---

## 📋 Direct Supabase Calls (22 Total)

### Category 1: Agent/Organization Config (3 calls)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 544 | `agents` | SELECT | `GET /agents/agent/config` |
| Line 566 | `agents` | SELECT | `GET /agents/agent/config` |
| Line 582 | `organizations` | SELECT | `GET /agents/agent/config` |

**Proposed Endpoint**: `GET /agents/agent/config?agent_id={}`

Returns: `{ agent_id, organization_id, system_prompt, first_message, voice_id, agent_name, organization: { name, timezone, transfer_number } }`

---

### Category 2: Service Types (3 calls)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 642 | `service_types` | SELECT (by name) | `GET /service-types/agent` |
| Line 656 | `service_types` | SELECT (partial match) | `GET /service-types/agent` |
| Line 681 | `service_types` | SELECT (list all) | `GET /service-types/agent` |

**Proposed Endpoint**: `GET /service-types/agent?organization_id={}&name={optional}`

Returns: Array of service types with duration, min_notice, etc.

**STATUS**: ✅ Already defined in API spec

---

### Category 3: Patients (6 calls)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 1065 | `patients` | SELECT (by phone) | `POST /patients/agent` |
| Line 1083 | `patients` | SELECT (by email) | `POST /patients/agent` |
| Line 1101 | `patients` | SELECT (by name+dob) | `POST /patients/agent` |
| Line 1129 | `patients` | UPDATE | `POST /patients/agent` |
| Line 1147 | `patients` | INSERT | `POST /patients/agent` |
| Line 1459 | `patients` | SELECT (lookup) | `POST /patients/agent/lookup` |

**Proposed Endpoints**:
1. `POST /patients/agent` - Create or update (lookup + upsert) ✅ Already defined
2. `POST /patients/agent/lookup` - Lookup only (no create)

---

### Category 4: Providers (4 calls)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 1206 | `providers` | SELECT (verify provider) | `GET /providers/agent` |
| Line 1219 | `providers` | SELECT (find available) | `GET /providers/agent` |
| Line 1374 | `providers` | SELECT (get_providers) | `GET /providers/agent` |
| Line 1582 | `providers` | SELECT (get names) | `GET /providers/agent` |

**Proposed Endpoint**: `GET /providers/agent?organization_id={}&service_type_id={optional}`

Returns: Array of providers with service types, working hours

**STATUS**: ✅ Already defined in API spec

---

### Category 5: Knowledge Base (1 call)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 1316 | `knowledge_base` | SELECT | `POST /knowledge/agent/search` |

**Proposed Endpoint**: `POST /knowledge/agent/search`

Request: `{ organization_id, query, limit }`
Returns: Array of matching knowledge base entries

---

### Category 6: Appointments (3 calls)

| Location | Table | Operation | New Endpoint Needed |
|----------|-------|-----------|---------------------|
| Line 1539 | `patients` | SELECT (for apt lookup) | Part of `/appointments/agent/lookup` |
| Line 1562 | `appointments` | SELECT (lookup) | `POST /appointments/agent/lookup` |
| Line 1668 | `appointments` | SELECT (for cancel) | `POST /appointments/agent/cancel` |
| Line 1692 | `patients` | SELECT (verify) | Part of `/appointments/agent/cancel` |
| Line 1711 | `appointments` | UPDATE (cancel) | `POST /appointments/agent/cancel` |

**Proposed Endpoints**:
1. `POST /appointments/agent/lookup` - Look up patient appointments
2. `POST /appointments/agent/cancel` - Cancel an appointment

---

## 🔌 New Backend Endpoints Required

### Priority 1: Critical for Migration

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `GET /agents/agent/config` | GET | Get agent config + org details |
| `POST /patients/agent/lookup` | POST | Lookup patient without creating |
| `POST /knowledge/agent/search` | POST | Search knowledge base |
| `POST /appointments/agent/lookup` | POST | Lookup patient appointments |
| `POST /appointments/agent/cancel` | POST | Cancel appointment |

### Priority 2: Already Defined (Verify Implementation)

| Endpoint | Method | Purpose | Status |
|----------|--------|---------|--------|
| `GET /providers/agent` | GET | List providers | ✅ Defined |
| `GET /service-types/agent` | GET | List service types | ✅ Defined |
| `POST /patients/agent` | POST | Create/update patient | ✅ Defined |
| `POST /appointments/agent` | POST | Create appointment | ✅ Defined |
| `POST /calls/agent` | POST | Create call record | ✅ Defined |
| `POST /calls/agent/transcript/rough` | POST | Save transcript | ✅ Defined |

---

## 📝 Detailed Endpoint Specifications

### 1. `GET /agents/agent/config`

**Purpose**: Get agent configuration and organization details at call start.

**Request**:
```
GET /agents/agent/config?agent_id={uuid}
X-API-Key: {agent_api_key}
```

**Response (200)**:
```json
{
  "agent_id": "uuid",
  "organization_id": "uuid",
  "system_prompt": "You are a friendly dental receptionist...",
  "first_message": "Hello, thank you for calling...",
  "voice_id": "cartesia-voice-id",
  "agent_name": "Sophie",
  "organization": {
    "name": "Smile Dental",
    "timezone": "America/New_York",
    "transfer_number": "+15551234567"
  }
}
```

---

### 2. `POST /patients/agent/lookup`

**Purpose**: Look up patient by phone, email, or name+DOB. Does NOT create.

**Request**:
```json
POST /patients/agent/lookup
{
  "organization_id": "uuid",
  "phone": "+15551234567",      // Optional
  "email": "john@example.com",  // Optional
  "name": "John Smith",         // Optional
  "dob": "1990-05-15"           // Optional
}
```

**Response (200 - Found)**:
```json
{
  "found": true,
  "patient": {
    "patient_id": "uuid",
    "full_name": "John Smith",
    "phone": "+15551234567",
    "email": "john@example.com",
    "date_of_birth": "1990-05-15"
  }
}
```

**Response (200 - Not Found)**:
```json
{
  "found": false,
  "patient": null
}
```

**Response (200 - Multiple)**:
```json
{
  "found": true,
  "multiple": true,
  "count": 3,
  "message": "Multiple patients match. Need more specific criteria."
}
```

---

### 3. `POST /knowledge/agent/search`

**Purpose**: Search knowledge base for policy/FAQ information.

**Request**:
```json
POST /knowledge/agent/search
{
  "organization_id": "uuid",
  "query": "insurance accepted",
  "limit": 5
}
```

**Response (200)**:
```json
{
  "results": [
    {
      "document_id": "uuid",
      "topic": "Insurance",
      "content": "We accept Delta Dental, Cigna, and most major PPO plans.",
      "relevance_score": 0.95
    }
  ],
  "total_count": 1
}
```

---

### 4. `POST /appointments/agent/lookup`

**Purpose**: Look up appointments for a patient.

**Request**:
```json
POST /appointments/agent/lookup
{
  "organization_id": "uuid",
  "patient_id": "uuid",           // Optional - use if known
  "phone": "+15551234567",        // Optional - to find patient first
  "name": "John Smith",           // Optional
  "include_past": false,          // Default: false (future only)
  "limit": 10
}
```

**Response (200)**:
```json
{
  "patient_id": "uuid",
  "patient_name": "John Smith",
  "appointments": [
    {
      "appointment_id": "uuid",
      "appointment_date": "2026-01-20",
      "appointment_time": "10:30:00",
      "service_type": "Dental Cleaning",
      "provider_name": "Dr. Smith",
      "status": "scheduled"
    }
  ],
  "total_count": 1
}
```

---

### 5. `POST /appointments/agent/cancel`

**Purpose**: Cancel an appointment with verification.

**Request**:
```json
POST /appointments/agent/cancel
{
  "organization_id": "uuid",
  "appointment_id": "uuid",
  "patient_id": "uuid",           // Optional - for verification
  "phone": "+15551234567",        // Optional - for verification
  "name": "John Smith",           // Optional - for verification
  "reason": "Patient requested"   // Optional
}
```

**Response (200)**:
```json
{
  "success": true,
  "appointment_id": "uuid",
  "cancelled_date": "2026-01-20",
  "cancelled_time": "10:30:00",
  "service_type": "Dental Cleaning",
  "message": "Appointment cancelled successfully"
}
```

**Response (400 - Already Cancelled)**:
```json
{
  "success": false,
  "error": "already_cancelled",
  "message": "This appointment was already cancelled"
}
```

**Response (403 - Verification Failed)**:
```json
{
  "success": false,
  "error": "verification_failed",
  "message": "Patient information does not match appointment"
}
```

---

## 🔄 Migration Steps

### Phase 1: Add New Endpoints to Backend
1. `GET /agents/agent/config`
2. `POST /patients/agent/lookup`
3. `POST /knowledge/agent/search`
4. `POST /appointments/agent/lookup`
5. `POST /appointments/agent/cancel`

### Phase 2: Update Agent to Use New Endpoints
Replace each direct Supabase call with corresponding API call.

### Phase 3: Remove Supabase Direct Access
1. Remove `SUPABASE_URL` from agent environment
2. Remove `SUPABASE_SERVICE_ROLE_KEY` from agent environment
3. Remove `get_supabase_client()` function
4. Remove all `client.table()` calls

### Phase 4: Cleanup
1. Remove Supabase SDK import
2. Update documentation
3. Verify all operations work through backend

---

## 📊 Benefits After Migration

| Benefit | Description |
|---------|-------------|
| **Security** | Agent can't access database directly if compromised |
| **Audit Logging** | All operations logged centrally in backend |
| **Rate Limiting** | Backend can enforce rate limits per agent |
| **Validation** | Backend validates all inputs before DB operations |
| **Consistency** | Single source of business logic |
| **Monitoring** | Easier to monitor and debug issues |

