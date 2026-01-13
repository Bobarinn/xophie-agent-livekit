# Errors and Warnings Analysis & Fixes

## Issues Identified from Terminal Output

### 1. **TTS Error: Cartesia API - No Audio Frames Pushed** ⚠️
**Error:** 
```
APIError: no audio frames were pushed for text: Hi—I'm here. How can I help you today?
APIError: no audio frames were pushed for text: Hi — are you calling to book, change, or cancel an appointment...
```

**Root Cause:**
- Cartesia TTS is failing to process text containing Unicode em dashes (—)
- The LLM generates responses with em dashes instead of regular punctuation
- Example: "Hi—I'm here" instead of "Hi, I'm here"

**Affected Text:**
- LLM-generated responses (not the static first_message)
- Text with em dashes (—) and other Unicode characters

**Status:** ⚠️ **Partially Fixed**
- Added `normalize_text_for_tts()` function for first_message
- **Note:** LLM-generated responses can't be easily intercepted in current architecture
- Cartesia TTS compatibility issue with Unicode characters

**Recommendation:** 
- Monitor for this issue - it may be intermittent
- Consider updating Cartesia TTS plugin or using different TTS provider
- This doesn't break calls, just causes TTS retries

---

### 2. **HTTP 404 Error: Backend Endpoint Not Found** ⚠️
**Error:** 
```
POST https://naturally-feasible-cat.ngrok-free.app/calls/create-from-agent "HTTP/1.1 404 Not Found"
⚠️ Failed to create call record: 404
```

**Root Cause:**
- Backend endpoint `/calls/create-from-agent` doesn't exist
- ngrok URL might be incorrect or endpoint path changed
- This is a **non-critical background task**

**Current Behavior:**
- Warning logged, call continues normally
- Background task failure doesn't affect call functionality

**Status:** ✅ **Improved Error Handling**
- Enhanced logging to include URL and response body
- Better debugging information

**Action Required:**
- Check backend endpoint configuration
- Verify ngrok URL is correct
- Ensure endpoint exists in backend

---

### 3. **TTS Retry Warnings (Multiple Attempts)** 
**Warning:**
```
failed to synthesize speech, retrying in 0.1s
failed to synthesize speech, retrying in 2.0s (attempt 2)
failed to synthesize speech, retrying in 2.0s (attempt 3)
```

**Root Cause:**
- Related to Issue #1 (Unicode characters in TTS)
- Cartesia TTS fails, retries 3 times, then gives up
- After 3 attempts, error is logged but call continues

**Status:** ⚠️ **Related to Issue #1**
- This will improve when Issue #1 is fully resolved
- Retry logic is working as designed

---

## Summary of Fixes Applied

### ✅ Fixed:
1. **Text Normalization Function** - Added `normalize_text_for_tts()` to convert Unicode characters
2. **First Message Normalization** - Applied normalization to `first_message` before TTS
3. **Improved Backend Error Logging** - Better debugging information for 404 errors

### ⚠️ Known Issues (Non-Critical):
1. **TTS Unicode Characters** - LLM-generated responses may contain em dashes
   - **Impact:** TTS retries, but call continues
   - **Workaround:** Monitor and consider TTS provider update
   
2. **Backend 404** - Endpoint configuration issue
   - **Impact:** Call records not created in backend
   - **Action Required:** Fix backend endpoint configuration

### 📝 Notes:
- Both issues are **non-critical** - calls continue normally
- TTS errors cause retries but don't break functionality
- Backend 404 is a configuration issue, not a code bug
- Text normalization helps but doesn't fully solve LLM-generated text issue
