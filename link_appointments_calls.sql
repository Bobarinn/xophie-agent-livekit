-- =====================================================
-- Link Appointments and Calls - Database Schema Updates
-- =====================================================
-- This script adds bidirectional linking between appointments and calls
-- using database columns and a trigger for automatic synchronization.
-- =====================================================

-- Step 1: Add call_id column to appointments table
-- This allows appointments to reference the call during which they were created
ALTER TABLE appointments
ADD COLUMN IF NOT EXISTS call_id UUID REFERENCES calls(call_id) ON DELETE SET NULL;

-- Add index for efficient lookups
CREATE INDEX IF NOT EXISTS idx_appointments_call_id ON appointments(call_id);

-- Step 2: Add appointment_id column to calls table
-- This allows calls to reference the appointment created during the call
ALTER TABLE calls
ADD COLUMN IF NOT EXISTS appointment_id UUID REFERENCES appointments(appointment_id) ON DELETE SET NULL;

-- Add index for efficient lookups
CREATE INDEX IF NOT EXISTS idx_calls_appointment_id ON calls(appointment_id);

-- Step 3: Create trigger function that automatically updates calls table
-- when an appointment is created with a call_id
CREATE OR REPLACE FUNCTION update_call_appointment_id()
RETURNS TRIGGER AS $$
BEGIN
    -- Only update if call_id is provided and appointment_id is being set
    IF NEW.call_id IS NOT NULL AND NEW.appointment_id IS NOT NULL THEN
        -- Update the calls table with the appointment_id
        UPDATE calls
        SET appointment_id = NEW.appointment_id
        WHERE call_id = NEW.call_id;
    END IF;
    
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Step 4: Create trigger that fires after an appointment is inserted
CREATE TRIGGER trigger_update_call_appointment_id
AFTER INSERT ON appointments
FOR EACH ROW
WHEN (NEW.call_id IS NOT NULL)
EXECUTE FUNCTION update_call_appointment_id();

-- =====================================================
-- Verification Queries (optional - run these to verify)
-- =====================================================

-- Check that columns were added successfully:
-- SELECT column_name, data_type, is_nullable
-- FROM information_schema.columns
-- WHERE table_name = 'appointments' AND column_name IN ('call_id')
-- UNION
-- SELECT column_name, data_type, is_nullable
-- FROM information_schema.columns
-- WHERE table_name = 'calls' AND column_name IN ('appointment_id');

-- Check that trigger was created:
-- SELECT trigger_name, event_object_table, action_statement
-- FROM information_schema.triggers
-- WHERE trigger_name = 'trigger_update_call_appointment_id';

-- =====================================================
-- Notes:
-- =====================================================
-- 1. The trigger automatically updates the calls table when an appointment
--    is created with a call_id, maintaining bidirectional linkage.
--
-- 2. Both columns are nullable (ON DELETE SET NULL) to handle cases where:
--    - An appointment might be created without a call (manual entry)
--    - A call might not result in an appointment
--    - Records might be deleted independently
--
-- 3. The trigger only updates if call_id is provided, avoiding unnecessary
--    database operations.
--
-- 4. Foreign key constraints ensure referential integrity between the tables.
-- =====================================================

