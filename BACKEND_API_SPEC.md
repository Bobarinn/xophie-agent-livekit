# Backend API Specification for Voice Agent

This document specifies **exactly** what each backend endpoint must do to support the voice agent.

---

## 📋 Summary of All Endpoints

| Endpoint | Method | Idempotency Required | Purpose |
|----------|--------|---------------------|---------|
| `/providers/agent/available-slots` | POST | ❌ No (read-only) | Check appointment availability |
| `/appointments/agent` | POST | ✅ Yes | Create appointment + notifications |
| `/calls/agent` | POST | ✅ Yes | Create call record at call start |
| `/calls/agent/transcript/rough` | POST | ✅ Yes | Save transcript at call end |
| `/patients/agent` | POST | ✅ Yes | Create/update patient (NEW) |
| `/providers/agent` | GET | ❌ No (read-only) | List providers (NEW) |
| `/service-types/agent` | GET | ❌ No (read-only) | List service types (NEW) |

---

## 1. `POST /providers/agent/available-slots`

### Purpose
Check available appointment slots for a specific date and service type.

### Idempotency
❌ Not required (read-only operation)

### Request Headers
```
Content-Type: application/json
X-API-Key: {agent_api_key}
X-Call-ID: {call_id}  # Optional - for request tracing
```

### Request Body
```json
{
  "organization_id": "uuid",           // REQUIRED
  "specific_date": "2026-01-20",       // REQUIRED - YYYY-MM-DD
  "service_type": "cleaning",          // REQUIRED - name or ID
  "provider_id": "uuid",               // Optional - filter by provider
  "time_of_day": "morning|afternoon|evening",  // Optional
  "min_time": "09:00:00",              // Optional - HH:MM:SS
  "max_time": "17:00:00",              // Optional - HH:MM:SS
  "limit": 10                          // Optional - max slots to return
}
```

### Response (200 OK)
```json
{
  "slots": [
    {
      "slot_time": "10:00:00",
      "slot_date": "2026-01-20",
      "provider_id": "uuid",
      "provider_name": "Dr. Smith"
    },
    {
      "slot_time": "14:30:00",
      "slot_date": "2026-01-20",
      "provider_id": "uuid",
      "provider_name": "Dr. Smith"
    }
  ],
  "message": "Found 2 available slots"
}
```

### Response (422 Validation Error)
```json
{
  "error": "validation_error",
  "message": "service_type is required",
  "field": "service_type"
}
```

### Backend Logic
1. Validate `organization_id` exists
2. Look up `service_type` to get `duration_minutes`
3. Get provider working hours for the date
4. Get existing appointments + blocked schedules
5. Calculate available slots based on:
   - Provider working hours
   - Existing appointments (with their durations)
   - Blocked time slots
   - Service duration (don't offer 30-min slot for 1-hour service)
6. Filter by optional constraints (time_of_day, min/max time)
7. Return formatted slots

---

## 2. `POST /appointments/agent`

### Purpose
Create a new appointment with automatic:
- Provider schedule blocking
- SMS notification to patient
- Email notification to patient

### Idempotency
✅ **Required** - Prevents duplicate bookings on network retry

### Idempotency Key Generation (Agent Side)
```python
key = sha256(f"{org_id}:{patient_id}:{provider_id}:{date}:{time}:{service_type_id}:{call_id}")[:32]
```

### Request Headers
```
Content-Type: application/json
X-API-Key: {agent_api_key}
X-Call-ID: {call_id}           # For request tracing
Idempotency-Key: {hash}        # REQUIRED - 32-char hash
```

### Request Body
```json
{
  "organization_id": "uuid",        // REQUIRED
  "patient_id": "uuid",             // REQUIRED
  "provider_id": "uuid",            // REQUIRED
  "appointment_date": "2026-01-20", // REQUIRED - YYYY-MM-DD
  "appointment_time": "10:30:00",   // REQUIRED - HH:MM:SS
  "service_type_id": "uuid",        // REQUIRED
  "agent_id": "uuid",               // Optional - which agent booked
  "call_id": "uuid",                // Optional - links to call record
  "send_sms": true,                 // Optional - default true
  "send_email": true                // Optional - default true
}
```

### Response (201 Created)
```json
{
  "appointment": {
    "appointment_id": "uuid",
    "organization_id": "uuid",
    "patient_id": "uuid",
    "provider_id": "uuid",
    "appointment_date": "2026-01-20",
    "appointment_time": "10:30:00",
    "service_type_id": "uuid",
    "service_type": {
      "name": "Dental Cleaning",
      "duration_minutes": 30
    },
    "status": "scheduled",
    "created_at": "2026-01-15T14:30:00Z"
  },
  "notifications": {
    "sms": {
      "sent": true,
      "success": true,
      "message": "SMS sent successfully",
      "sid": "SMxxxx..."
    },
    "email": {
      "sent": false,
      "success": false,
      "message": "No email configured for patient"
    }
  }
}
```

### Error Responses

**409 Conflict** (Slot Already Booked)
```json
{
  "error": "slot_already_booked",
  "message": "This time slot is no longer available"
}
```

**401 Unauthorized**
```json
{
  "error": "invalid_api_key",
  "message": "Invalid or missing API key"
}
```

**422 Validation Error**
```json
{
  "error": "validation_error",
  "message": "Invalid service type",
  "field": "service_type_id"
}
```

**400 Bad Request**
```json
{
  "error": "bad_request",
  "message": "appointment_time must be in HH:MM:SS format"
}
```

### Backend Logic
1. **Check Idempotency Key**
   - If key exists in cache/DB and request completed → return cached response
   - If key exists and request in progress → wait or return 409
   - If key new → proceed and store key

2. **Validate All Inputs**
   - `organization_id` exists
   - `patient_id` exists in org
   - `provider_id` exists in org and offers `service_type_id`
   - `service_type_id` exists in org
   - `appointment_date` is not in the past
   - `appointment_time` is within provider hours

3. **Check Availability**
   - No existing appointment at same provider/date/time
   - Provider not blocked during service duration

4. **Create Records (Transaction)**
   - Insert into `appointments` table
   - Insert into `provider_schedules` (blocked time = start to start+duration)
   - If `call_id` provided → update `calls` table with `appointment_id`

5. **Send Notifications** (async, don't block response)
   - SMS via Twilio if patient has phone + `send_sms=true`
   - Email via SendGrid/SES if patient has email + `send_email=true`

6. **Return Response**
   - Include appointment details
   - Include notification status (sent/success/error message)

7. **Store Idempotency Key** with response for 24 hours

---

## 3. `POST /calls/agent`

### Purpose
Create a call record when a new call starts. This tracks all inbound calls for analytics and links to appointments.

### Idempotency
✅ **Required** - Agent may retry if network fails at call start

### Idempotency Key Generation (Agent Side)
```python
key = sha256(f"{agent_id}:{organization_id}:{room_name}")[:32]
```

### Request Headers
```
Content-Type: application/json
X-API-Key: {agent_api_key}
Idempotency-Key: {hash}        # REQUIRED
```

### Request Body
```json
{
  "agent_id": "uuid",                          // REQUIRED
  "organization_id": "uuid",                   // REQUIRED
  "room_name": "RM_abc123xyz",                 // REQUIRED - LiveKit room name
  "call_started_at": "2026-01-15T14:30:00Z",   // REQUIRED - ISO timestamp
  "to_phone": "+15551234567",                  // Optional - called number
  "called_number": "+15551234567",             // Optional - alternative field
  "from_phone": "+15559876543"                 // Optional - caller's number
}
```

### Response (201 Created)
```json
{
  "call_id": "uuid",
  "organization_id": "uuid",
  "agent_id": "uuid",
  "room_name": "RM_abc123xyz",
  "status": "in_progress",
  "call_started_at": "2026-01-15T14:30:00Z",
  "created_at": "2026-01-15T14:30:00Z"
}
```

### Response (200 OK - Idempotent Return)
If `Idempotency-Key` matches existing call, return the existing call record.

### Error Responses

**401 Unauthorized**
```json
{
  "error": "invalid_api_key",
  "message": "Invalid or missing API key"
}
```

**400 Bad Request**
```json
{
  "error": "bad_request",
  "message": "room_name is required"
}
```

### Backend Logic
1. **Check Idempotency Key**
   - If exists → return cached call record
   - If new → proceed

2. **Validate**
   - `agent_id` exists
   - `organization_id` exists
   - `room_name` is valid format

3. **Create Call Record**
   - Insert into `calls` table
   - Set `status` = "in_progress"
   - Store `room_name` for later transcript/recording linking

4. **Return call_id** (agent stores this for linking to appointments)

---

## 4. `POST /calls/agent/transcript/rough`

### Purpose
Save the complete conversation transcript when a call ends. Used for QA, compliance, and analytics.

### Idempotency
✅ **Required** - Call shutdown may retry if network fails

### Idempotency Key Generation (Agent Side)
```python
key = sha256(f"{room_name}:{agent_id}:{call_ended_at}")[:32]
```

### Request Headers
```
Content-Type: application/json
X-API-Key: {agent_api_key}
Idempotency-Key: {hash}        # REQUIRED
```

### Request Body
```json
{
  "room_name": "RM_abc123xyz",                 // REQUIRED - matches call record
  "agent_id": "uuid",                          // REQUIRED
  "organization_id": "uuid",                   // REQUIRED
  "call_ended_at": "2026-01-15T14:45:00Z",     // REQUIRED - ISO timestamp
  "total_turns": 24,                           // REQUIRED - conversation turns
  "transcripts": [                             // REQUIRED - full conversation
    {
      "text": "Hello, thank you for calling Smile Dental.",
      "timestamp": "2026-01-15T14:30:05Z",
      "role": "assistant"
    },
    {
      "text": "Hi, I'd like to book an appointment.",
      "timestamp": "2026-01-15T14:30:10Z",
      "role": "user"
    }
    // ... all conversation turns
  ]
}
```

### Response (201 Created)
```json
{
  "transcript_id": "uuid",
  "call_id": "uuid",           // Linked call record
  "total_turns": 24,
  "duration_seconds": 900,     // Calculated from timestamps
  "stored_at": "2026-01-15T14:45:01Z"
}
```

### Backend Logic
1. **Check Idempotency Key**
   - If exists → return cached response
   - If new → proceed

2. **Find Call Record**
   - Look up by `room_name` + `organization_id`
   - If not found, log warning but still save transcript

3. **Process Transcript**
   - Calculate call duration from first to last timestamp
   - Optionally: redact PHI for compliance
   - Optionally: run sentiment analysis

4. **Store Transcript**
   - Insert into `transcripts` table
   - Link to `call_id` if found

5. **Update Call Record**
   - Set `status` = "completed"
   - Set `call_ended_at`
   - Set `duration_seconds`
   - Link `transcript_id`

---

## 5. `POST /patients/agent` (NEW)

### Purpose
Create or update a patient record. Moves patient management to backend (removes service role key from agent).

### Idempotency
✅ **Required** - Patient lookup + create is a critical operation

### Idempotency Key Generation (Agent Side)
```python
key = sha256(f"{organization_id}:{phone or email or (name+dob)}")[:32]
```

### Request Headers
```
Content-Type: application/json
X-API-Key: {agent_api_key}
X-Call-ID: {call_id}
Idempotency-Key: {hash}
```

### Request Body
```json
{
  "organization_id": "uuid",          // REQUIRED
  "full_name": "John Smith",          // REQUIRED
  "date_of_birth": "1990-05-15",      // REQUIRED - YYYY-MM-DD
  "phone": "+15551234567",            // Optional but recommended (normalized)
  "email": "john@example.com"         // Optional
}
```

### Response (201 Created - New Patient)
```json
{
  "patient_id": "uuid",
  "is_new": true,
  "matched_by": null,
  "full_name": "John Smith",
  "date_of_birth": "1990-05-15",
  "phone": "+15551234567",
  "email": "john@example.com"
}
```

### Response (200 OK - Existing Patient Found)
```json
{
  "patient_id": "uuid",
  "is_new": false,
  "matched_by": "phone",              // "phone" | "email" | "name_dob"
  "updated_fields": ["email"],        // Fields that were updated
  "full_name": "John Smith",
  "date_of_birth": "1990-05-15",
  "phone": "+15551234567",
  "email": "john@example.com"
}
```

### Backend Logic (IMPORTANT - Safe Lookup Order)
1. **Check Idempotency Key**

2. **Normalize Inputs**
   - Phone: add +1 country code if 10 digits
   - Email: lowercase
   - Name: trim whitespace

3. **Lookup Priority Order** (prevents duplicates)
   ```
   Priority 1: Phone exact match (most reliable)
   Priority 2: Email exact match (case-insensitive)
   Priority 3: Full name + DOB (fuzzy name match)
   ```

4. **If Found**
   - Update any provided fields that differ from stored values
   - If name is more complete (e.g., "John" → "John Smith"), update it
   - Return `is_new: false` with `matched_by` field

5. **If Not Found**
   - Create new patient record
   - Return `is_new: true`

---

## 6. `GET /providers/agent` (NEW)

### Purpose
List providers for an organization, optionally filtered by service type.

### Idempotency
❌ Not required (read-only)

### Request Headers
```
X-API-Key: {agent_api_key}
```

### Query Parameters
```
organization_id=uuid           # REQUIRED
service_type_id=uuid           # Optional - filter by service
```

### Response (200 OK)
```json
{
  "providers": [
    {
      "provider_id": "uuid",
      "name": "Dr. Sarah Smith",
      "title": "DDS",
      "service_type_ids": ["uuid1", "uuid2"],
      "service_types": ["Cleaning", "Exam"]
    }
  ]
}
```

### Backend Logic
1. Validate `organization_id`
2. Query providers table
3. If `service_type_id` provided, filter by `service_type_ids @> [service_type_id]`
4. Return provider list with service type names

---

## 7. `GET /service-types/agent` (NEW)

### Purpose
List service types for an organization.

### Idempotency
❌ Not required (read-only)

### Request Headers
```
X-API-Key: {agent_api_key}
```

### Query Parameters
```
organization_id=uuid           # REQUIRED
```

### Response (200 OK)
```json
{
  "service_types": [
    {
      "service_type_id": "uuid",
      "name": "Dental Cleaning",
      "duration_minutes": 30,
      "min_notice_hours": 24,
      "description": "Standard dental cleaning"
    },
    {
      "service_type_id": "uuid",
      "name": "Root Canal",
      "duration_minutes": 90,
      "min_notice_hours": 48,
      "description": "Root canal treatment"
    }
  ]
}
```

### Backend Logic
1. Validate `organization_id`
2. Query service_types table
3. Return list with all relevant fields for agent decision-making

---

## 🔐 Security Requirements

### API Key Validation
All endpoints must:
1. Require `X-API-Key` header
2. Validate key exists and is active
3. Verify key belongs to the `organization_id` in request
4. Log failed authentication attempts

### Idempotency Key Storage
1. Store keys in Redis or database with 24-hour TTL
2. Key format: `idempotency:{key_hash}`
3. Value: `{status: "processing|completed", response: {...}}`

### Request Tracing
1. Accept `X-Call-ID` header
2. Include in all log entries
3. Return in response headers as `X-Call-ID`

---

## 📊 Logging Requirements

All endpoints should log:
```json
{
  "event": "appointment_created",
  "timestamp": "2026-01-15T14:30:00Z",
  "organization_id": "uuid",
  "agent_id": "uuid",
  "call_id": "uuid",
  "request_id": "uuid",
  "latency_ms": 45,
  "status_code": 201,
  "idempotency_key": "abc123...",
  "idempotency_hit": false
}
```

---

## Agent Code Updates Needed

After implementing these backend endpoints, update `agent.py`:

1. **Add idempotency to `/calls/agent`**
2. **Add idempotency to `/calls/agent/transcript/rough`**
3. **Replace direct Supabase patient queries with `/patients/agent`**
4. **Replace direct Supabase provider queries with `/providers/agent`**
5. **Replace direct Supabase service type queries with `/service-types/agent`**
6. **Remove `SUPABASE_SERVICE_ROLE_KEY` from agent environment**

