# Database Schema Design

This document describes the database schema for the multi-tenant dental AI voice receptionist platform.

## Architecture

The schema follows a proper multi-tenant structure:
- **Organizations** are the top-level tenant entity (each dental clinic is an organization)
- **Agents** belong to organizations (one org can have multiple agents)
- All other entities (patients, providers, appointments, knowledge_base) belong to organizations
- This ensures proper data isolation and allows organizations to have multiple agents sharing the same resources

## Tables

### organizations

Top-level tenant entity representing a dental clinic/office.

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| organization_id | uuid | PRIMARY KEY | Unique identifier for the organization |
| name | text | NOT NULL | Name of the dental office/organization |
| timezone | text | NOT NULL, DEFAULT 'UTC' | IANA timezone string (e.g., "America/New_York", "America/Los_Angeles") |
| transfer_number | text | NULL | Phone number for call transfers (e.g., "+1234567890"). Used for SIP REFER transfers when agent needs to escalate to human staff. |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |
| updated_at | timestamp | NOT NULL, DEFAULT now() | Last update timestamp |

**Indexes:**
- Primary key on `organization_id`

### agents

Stores configuration for each AI agent. Multiple agents can belong to one organization.

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| agent_id | uuid | PRIMARY KEY | Unique identifier for the agent |
| organization_id | uuid | NOT NULL, FOREIGN KEY -> organizations.organization_id | Which organization this agent belongs to |
| agent_name | text | NOT NULL | Name of the AI agent (e.g., "Riley", "Sarah") |
| system_prompt | text | NOT NULL | System instructions for the agent's personality and behavior |
| first_message | text | NOT NULL | Initial greeting message the agent says |
| voice_id | text | NULL | Voice ID for TTS (optional, defaults to session config) |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |
| updated_at | timestamp | NOT NULL, DEFAULT now() | Last update timestamp |

**Indexes:**
- Primary key on `agent_id`
- Index on `organization_id` for fast filtering

### providers

Stores provider information and working hours for each organization.

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| provider_id | uuid | PRIMARY KEY | Unique identifier for the provider |
| organization_id | uuid | NOT NULL, FOREIGN KEY -> organizations.organization_id | Which organization this provider belongs to |
| name | text | NOT NULL | Provider name (e.g., "Dr. Smith") |
| working_hours | jsonb | NOT NULL | Working hours schedule (see format below) |
| service_types | text[] | NOT NULL | Array of services this provider offers |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |

**working_hours JSONB format:**
```json
{
  "monday": {"start": "09:00", "end": "17:00"},
  "tuesday": {"start": "09:00", "end": "17:00"},
  "wednesday": {"start": "09:00", "end": "17:00"},
  "thursday": {"start": "09:00", "end": "17:00"},
  "friday": {"start": "09:00", "end": "15:00"},
  "saturday": null,
  "sunday": null
}
```

**Indexes:**
- Index on `organization_id` for fast filtering by organization

### appointments

Stores booked appointments.

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| appointment_id | uuid | PRIMARY KEY | Unique identifier for the appointment |
| organization_id | uuid | NOT NULL, FOREIGN KEY -> organizations.organization_id | Which organization this appointment belongs to |
| agent_id | uuid | NULL, FOREIGN KEY -> agents.agent_id | Which agent handled the booking (optional, for tracking) |
| patient_id | uuid | NOT NULL, FOREIGN KEY -> patients.patient_id | Patient who booked the appointment |
| provider_id | uuid | NOT NULL, FOREIGN KEY -> providers.provider_id | Provider for the appointment |
| appointment_date | date | NOT NULL | Date of the appointment |
| appointment_time | time | NOT NULL | Time of the appointment |
| service_type | text | NOT NULL | Type of service (e.g., "cleaning", "checkup") |
| status | text | NOT NULL, DEFAULT 'scheduled' | Status: 'scheduled', 'cancelled', 'completed' |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |

**Indexes:**
- Index on `(organization_id, appointment_date, appointment_time)` for fast availability queries
- Index on `agent_id` for tracking which agent handled bookings
- Index on `patient_id`
- Index on `provider_id`

**Constraints:**
- Unique constraint on `(provider_id, appointment_date, appointment_time)` where status = 'scheduled' to prevent double booking

### patients

Stores patient information.

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| patient_id | uuid | PRIMARY KEY | Unique identifier for the patient |
| organization_id | uuid | NOT NULL, FOREIGN KEY -> organizations.organization_id | Which organization this patient belongs to |
| full_name | text | NOT NULL | Patient's full name |
| date_of_birth | date | NOT NULL | Patient's date of birth |
| phone_number | text | NULL | Patient's phone number (optional) |
| email | text | NULL | Patient's email (optional) |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |

**Indexes:**
- Index on `(organization_id, full_name, date_of_birth)` for duplicate detection

### knowledge_base

Stores knowledge base documents for RAG (Retrieval-Augmented Generation).

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| document_id | uuid | PRIMARY KEY | Unique identifier for the document |
| organization_id | uuid | NOT NULL, FOREIGN KEY -> organizations.organization_id | Which organization this document belongs to |
| content | text | NOT NULL | The policy/knowledge text content |
| topic | text | NOT NULL | Category/topic label (e.g., "insurance", "cancellation", "parking") |
| embedding | vector(1536) | NOT NULL | OpenAI embedding vector (text-embedding-3-small) |
| created_at | timestamp | NOT NULL, DEFAULT now() | Creation timestamp |

**Indexes:**
- Index on `organization_id` for fast filtering by organization
- Vector index on `embedding` using pgvector for similarity search (use HNSW index type)

**Required PostgreSQL Extension:**
- `pgvector` extension must be enabled for the `vector` type

## SQL Setup Example

```sql
-- Enable pgvector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- Create organizations table (top-level tenant)
CREATE TABLE organizations (
    organization_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    transfer_number TEXT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

-- Create agents table
CREATE TABLE agents (
    agent_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
    agent_name TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    first_message TEXT NOT NULL,
    voice_id TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_agents_organization_id ON agents(organization_id);

-- Create providers table
CREATE TABLE providers (
    provider_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    working_hours JSONB NOT NULL,
    service_types TEXT[] NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_providers_organization_id ON providers(organization_id);

-- Create patients table
CREATE TABLE patients (
    patient_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    date_of_birth DATE NOT NULL,
    phone_number TEXT,
    email TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_patients_lookup ON patients(organization_id, full_name, date_of_birth);

-- Create appointments table
CREATE TABLE appointments (
    appointment_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
    agent_id UUID REFERENCES agents(agent_id) ON DELETE SET NULL,
    patient_id UUID NOT NULL REFERENCES patients(patient_id) ON DELETE CASCADE,
    provider_id UUID NOT NULL REFERENCES providers(provider_id) ON DELETE CASCADE,
    appointment_date DATE NOT NULL,
    appointment_time TIME NOT NULL,
    service_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    UNIQUE(provider_id, appointment_date, appointment_time) WHERE status = 'scheduled'
);

CREATE INDEX idx_appointments_availability ON appointments(organization_id, appointment_date, appointment_time);
CREATE INDEX idx_appointments_agent_id ON appointments(agent_id);
CREATE INDEX idx_appointments_patient_id ON appointments(patient_id);
CREATE INDEX idx_appointments_provider_id ON appointments(provider_id);

-- Create knowledge_base table
CREATE TABLE knowledge_base (
    document_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    topic TEXT NOT NULL,
    embedding vector(1536) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_knowledge_base_organization_id ON knowledge_base(organization_id);
CREATE INDEX idx_knowledge_base_embedding ON knowledge_base USING hnsw (embedding vector_cosine_ops);
```

## Performance Optimization: RPC Function for Availability

For production deployments with high call volume, consider implementing a PostgreSQL RPC function to calculate available slots server-side. This dramatically improves performance compared to Python loops (reduces latency from ~500ms to <50ms).

### Example RPC Function

```sql
-- Run this in Supabase SQL Editor
CREATE OR REPLACE FUNCTION get_available_slots(
  org_id UUID,
  target_date DATE,
  service_type TEXT,
  slot_duration_minutes INT DEFAULT 30
) RETURNS TABLE (
  slot_time TIME,
  provider_name TEXT,
  provider_id UUID
) 
LANGUAGE plpgsql
AS $$
BEGIN
  RETURN QUERY
  WITH 
    -- Generate all possible time slots for the day (every 30 minutes)
    time_slots AS (
      SELECT generate_series(
        '00:00'::TIME,
        '23:59'::TIME,
        (slot_duration_minutes || ' minutes')::INTERVAL
      )::TIME AS slot_time
    ),
    -- Get providers and their working hours for this day
    provider_schedules AS (
      SELECT 
        p.provider_id,
        p.name AS provider_name,
        (p.working_hours->>LOWER(TO_CHAR(target_date, 'Day')))::JSONB AS day_schedule
      FROM providers p
      WHERE p.organization_id = org_id
        AND service_type = ANY(p.service_types)
    ),
    -- Get booked appointments
    booked_slots AS (
      SELECT 
        a.provider_id,
        a.appointment_time
      FROM appointments a
      WHERE a.organization_id = org_id
        AND a.appointment_date = target_date
        AND a.status = 'scheduled'
    )
  SELECT 
    ts.slot_time,
    ps.provider_name,
    ps.provider_id
  FROM time_slots ts
  CROSS JOIN provider_schedules ps
  WHERE 
    -- Slot is within working hours
    ts.slot_time >= (ps.day_schedule->>'start')::TIME
    AND ts.slot_time < (ps.day_schedule->>'end')::TIME
    -- Slot doesn't conflict with appointment duration
    AND (ts.slot_time + (slot_duration_minutes || ' minutes')::INTERVAL)::TIME <= (ps.day_schedule->>'end')::TIME
    -- Slot is not already booked
    AND NOT EXISTS (
      SELECT 1 FROM booked_slots bs
      WHERE bs.provider_id = ps.provider_id
        AND bs.appointment_time = ts.slot_time
    )
  ORDER BY ts.slot_time
  LIMIT 10;  -- Return top 10 slots
END;
$$;
```

### Usage in Python

Once the RPC function is created, update `DatabaseHelper.find_available_slots()`:

```python
# Replace the Python loop with:
result = client.rpc('get_available_slots', {
    'org_id': organization_id,
    'target_date': date_str,
    'service_type': service_type,
    'slot_duration_minutes': APPOINTMENT_DURATION_MINUTES
}).execute()

# Format results
if not result.data:
    return f"NO_SLOTS_AVAILABLE: No openings for {service_type} on {formatted_date}..."
    
slots = [row['slot_time'].strftime('%I:%M %p') for row in result.data]
return f"On {formatted_date}, we have openings at {', '.join(slots)}..."
```


