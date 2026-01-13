# Backend API: Duration-Aware Availability

## Endpoint: `/providers/agent/available-slots`

This document outlines the requirements for the backend API to correctly handle appointment slot availability with service-specific durations.

---

## Critical Requirements

### 1. Service Type is REQUIRED

The agent will ALWAYS send a `service_type` with every availability request. The backend must:

1. **Look up the service type** in the `service_types` table to get:
   - `service_type_id` (UUID)
   - `duration_minutes` (INTEGER) - **This is critical for overlap detection**
   - `min_notice_hours` (INTEGER, optional) - Minimum advance booking time

2. **Return an error** if the service type doesn't exist or isn't active

---

### 2. Duration-Aware Slot Calculation

**The Problem:**
A slot at 8:00 AM might appear "free" if you only check for exact start time matches. But if a patient has an appointment at 8:30 AM, and the requested service is 1 hour long, the 8:00 AM slot should NOT be offered.

**The Solution:**
For each potential slot, the backend must verify that the ENTIRE duration block is free.

#### Algorithm:

```python
def is_slot_available(
    slot_start: time,
    duration_minutes: int,
    provider_id: str,
    date: str,
    existing_appointments: List[Appointment],
    blocked_schedules: List[BlockedSchedule]
) -> bool:
    """
    Check if a slot has enough contiguous free time for the full service duration.
    """
    slot_end = slot_start + timedelta(minutes=duration_minutes)
    
    # Check against existing appointments
    for apt in existing_appointments:
        if apt.provider_id != provider_id:
            continue
        if apt.date != date:
            continue
            
        apt_start = apt.appointment_time
        apt_end = apt_start + timedelta(minutes=apt.duration_minutes)  # Use apt's OWN duration!
        
        # Check for overlap: slot overlaps if it starts before apt ends AND ends after apt starts
        if slot_start < apt_end and slot_end > apt_start:
            return False  # Overlap detected
    
    # Check against blocked schedules
    for block in blocked_schedules:
        if block.provider_id != provider_id:
            continue
        if block.date != date:
            continue
            
        if slot_start < block.end_time and slot_end > block.start_time:
            return False  # Overlaps with blocked time
    
    return True
```

---

### 3. Request Payload

```json
{
  "organization_id": "uuid",
  "specific_date": "YYYY-MM-DD",
  "service_type": "cleaning",       // REQUIRED - used to get duration
  "provider_id": "uuid",            // Optional - filter to specific provider
  "time_of_day": "morning|afternoon|evening",  // Optional
  "min_time": "HH:MM:SS",          // Optional
  "max_time": "HH:MM:SS",          // Optional
  "limit": 10                       // Max slots to return
}
```

---

### 4. Response Format

```json
{
  "slots": [
    {
      "slot_time": "09:00:00",
      "provider_id": "uuid",
      "provider_name": "Dr. Smith",
      "duration_minutes": 45
    },
    {
      "slot_time": "10:00:00",
      "provider_id": "uuid",
      "provider_name": "Dr. Smith",
      "duration_minutes": 45
    }
  ],
  "date": "2026-01-15",
  "service_type": "cleaning",
  "service_duration_minutes": 45
}
```

---

### 5. Database Queries Needed

#### a) Get Service Type Info
```sql
SELECT service_type_id, name, duration_minutes, min_notice_hours, is_active
FROM service_types
WHERE organization_id = :org_id
  AND name ILIKE :service_type
  AND is_active = true
LIMIT 1;
```

#### b) Get Providers Offering the Service
```sql
SELECT provider_id, name, working_hours
FROM providers
WHERE organization_id = :org_id
  AND service_type_ids @> ARRAY[:service_type_id]::uuid[];
```

#### c) Get Existing Appointments (with their durations!)
```sql
SELECT 
  a.appointment_time,
  a.provider_id,
  st.duration_minutes
FROM appointments a
JOIN service_types st ON a.service_type_id = st.service_type_id
WHERE a.organization_id = :org_id
  AND a.appointment_date = :date
  AND a.status = 'scheduled';
```

#### d) Get Blocked Schedules
```sql
SELECT provider_id, start_time, end_time
FROM provider_schedules
WHERE organization_id = :org_id
  AND schedule_date = :date
  AND is_blocked = true;
```

---

### 6. Edge Cases to Handle

| Scenario | Expected Behavior |
|----------|------------------|
| Service type not found | Return error: "Service type 'xyz' not found" |
| No providers offer this service | Return error: "No providers available for this service" |
| Provider has no working hours on this day | Skip this provider, check others |
| All slots blocked/booked | Return empty slots with message |
| Slot starts in the past | Skip (use current time + min booking window) |
| Service requires advance notice | Skip slots within `min_notice_hours` |

---

### 7. Performance Optimization (Optional)

Consider using a Supabase RPC (Stored Procedure) for better performance:

```sql
CREATE OR REPLACE FUNCTION get_available_slots(
  p_organization_id UUID,
  p_date DATE,
  p_service_type TEXT,
  p_provider_id UUID DEFAULT NULL,
  p_limit INT DEFAULT 10
)
RETURNS TABLE (
  slot_time TIME,
  provider_id UUID,
  provider_name TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
  v_service_type_id UUID;
  v_duration_minutes INT;
BEGIN
  -- Get service type info
  SELECT service_type_id, duration_minutes
  INTO v_service_type_id, v_duration_minutes
  FROM service_types
  WHERE organization_id = p_organization_id
    AND name ILIKE p_service_type
    AND is_active = true
  LIMIT 1;
  
  IF v_service_type_id IS NULL THEN
    RAISE EXCEPTION 'Service type not found';
  END IF;
  
  -- ... slot generation logic with overlap checking
END;
$$;
```

---

## Summary

**The key fix is:** When checking if a slot is available, you must:

1. Know the **duration of the requested service**
2. Know the **duration of existing appointments** (not just their start times)
3. Check for **overlaps** using: `slot_start < existing_end AND slot_end > existing_start`

This ensures a 1-hour cleaning won't be offered at 8:00 AM if there's a 30-minute checkup at 8:30 AM.

