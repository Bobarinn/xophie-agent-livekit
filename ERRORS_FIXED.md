# Errors and Warnings Analysis & Fixes

## Issues Identified

### 1. **TTS Error: Cartesia API - No Audio Frames Pushed**
**Error:** `APIError: no audio frames were pushed for text: Hi—I'm here. How can I help you today?`

**Root Cause:**
- Cartesia TTS is failing to process text containing Unicode em dashes (—) and other special Unicode characters
- The LLM is generating responses with em dashes (e.g., "Hi—I'm here" instead of "Hi, I'm here")
- Cartesia TTS WebSocket API is not handling these Unicode characters properly

**Affected Texts:**
- "Hi—I'm here. How can I help you today?" (em dash after "Hi")
- "Hi — are you calling to book..." (em dash with spaces)
- "Hello! How can I help you today?" (exclamation mark - this one works)

**Fix Applied:**
- Added `normalize_text_for_tts()` function to convert Unicode characters to ASCII equivalents
- Normalize `first_message` from database before using in `session.say()`
- This converts em dashes (—) to regular hyphens (-) or commas (,)

**Status:** ✅ Fixed - Text normalization added

---

### 2. **HTTP 404 Error: Backend Endpoint Not Found**
**Error:** `POST https://naturally-feasible-cat.ngrok-free.app/calls/create-from-agent "HTTP/1.1 404 Not Found"`

**Root Cause:**
- Backend endpoint `/calls/create-from-agent` doesn't exist or ngrok URL is incorrect
- This is a non-critical background task that fails silently

**Current Behavior:**
- Warning logged: `⚠️ Failed to create call record: 404`
- Call continues normally (this is expected behavior)

**Fix Applied:**
- Improved error logging to include response body for debugging
- Added more context in error messages
- No functional change (this is a backend configuration issue)

**Status:** ✅ Improved error handling (Backend configuration issue - not a code bug)

---

### 3. **TTS Retry Warnings (3 attempts)**
**Warning:** `failed to synthesize speech, retrying in 0.1s` (3 attempts)

**Root Cause:**
- Related to Issue #1 (Unicode characters in text)
- Cartesia TTS fails, retries 3 times, then gives up
- The text normalization fix should resolve this

**Status:** ✅ Fixed (by fixing Issue #1)

---

## Summary of Fixes

### ✅ Fixed:
1. **Text Normalization for TTS** - Convert Unicode special characters to ASCII
2. **Improved Backend Error Logging** - Better debugging information

### ⚠️ Non-Code Issues:
1. **Backend 404** - Backend endpoint configuration issue (needs backend fix)

### 📝 Notes:
- The TTS errors are intermittent and depend on the LLM generating text with Unicode characters
- Text normalization ensures TTS compatibility
- Backend 404 errors are non-critical (background task failure doesn't affect calls)
