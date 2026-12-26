# LegacyCore — Meta WhatsApp Cloud API (v21.0+) Integration

Strictly transactional WhatsApp messaging (**Authentication OTPs** and **Utility** policy notifications) sent from LegacyCore's single verified Meta Business Account on behalf of funeral schemes and parlours. Zero marketing messaging is sent on this number.

---

## 1. Environment Variables

Configure these in cPanel / `.env` (see `.env.example`):

| Variable | Description | Default |
|---|---|---|
| `META_WA_PHONE_NUMBER_ID` | Phone Number ID from Meta WhatsApp Manager | `""` |
| `META_WA_WABA_ID` | WhatsApp Business Account (WABA) ID | `""` |
| `META_WA_ACCESS_TOKEN` | Permanent System User token (`whatsapp_business_messaging`) | `""` |
| `META_WA_APP_SECRET` | Meta App Secret (verifies `X-Hub-Signature-256`) | `""` |
| `META_WA_VERIFY_TOKEN` | Random string entered in Meta Webhooks setup | `""` |
| `META_WA_API_VERSION` | Meta Graph API version | `v21.0` |
| `META_WA_DEFAULT_COUNTRY_CODE` | Default country calling code (digits only) | `27` |
| `META_WA_ENABLED` | Master switch (auto-enabled when Phone ID + Token set) | Auto |
| `META_WA_AUTO_SEND_POLICY_PDF` | Auto-send `policy_issued_pdf` on Step 8 → Step 9 confirmation | `False` |
| `META_WA_AUTO_SEND_PAYMENT_RECEIPT` | Auto-send `payment_received` on completed payment capture | `False` |

---

## 2. Meta Business Manager Templates to Submit

Submit these **5 templates** in **Meta Business Manager → WhatsApp Manager → Message Templates** using language **`en`** (English):

### 1. `otp_verify` — Category: **Authentication**
- **Header:** None
- **Body:** `{{1}} is your LegacyCore policy verification code. For your security, do not share this code.`
- **Button (Copy Code / URL index `0`):** `{{1}}` (OTP code)
- **Parameters:**
  - `{{1}}`: 6-digit OTP code (e.g. `482910`)

### 2. `policy_issued_pdf` — Category: **Utility**
- **Header:** **Document (PDF)** (uploaded dynamically via `/media` as `Policy_<POLICY_NO>.pdf`, automatically AES-256 encrypted with the Main Member's SA ID / Passport number)
- **Body:**
  > Dear {{1}}, your funeral policy with {{2}} has been issued. Policy Number: {{3}} | Plan: {{4}}. Please find your official policy schedule attached. For your security, enter your SA ID or Passport number to open the attached policy document. Reply STOP to opt out of WhatsApp alerts.
- **POPIA Note:** Never put the member's ID/Passport number in a template variable or message body—keep the instruction sentence static.
- **Parameters:**
  - `{{1}}`: Client full name
  - `{{2}}`: Scheme / Funeral Parlour name
  - `{{3}}`: Policy number
  - `{{4}}`: Plan name

### 3. `payment_received` — Category: **Utility**
- **Header:** None
- **Body:**
  > Dear {{1}}, thank you. {{2}} has received your payment of {{4}} for Policy {{3}} (Ref: {{5}}). Reply STOP to opt out of WhatsApp alerts.
- **Parameters:**
  - `{{1}}`: Client full name
  - `{{2}}`: Scheme / Funeral Parlour name
  - `{{3}}`: Policy number
  - `{{4}}`: Formatted amount (e.g. `R150.00`)
  - `{{5}}`: Payment reference

### 4. `arrear_reminder` — Category: **Utility**
- **Header:** None
- **Body:**
  > Dear {{1}}, this is a friendly payment reminder from {{2}} for Policy {{3}}. Amount due: {{4}}, due by {{5}}. Please contact your funeral parlour if you have already paid. Reply STOP to opt out of WhatsApp alerts.
- **Parameters:**
  - `{{1}}`: Client full name
  - `{{2}}`: Scheme / Funeral Parlour name
  - `{{3}}`: Policy number
  - `{{4}}`: Formatted amount due (e.g. `R150.00`)
  - `{{5}}`: Due date (`YYYY-MM-DD`, e.g. `2026-05-07`)

### 5. `lapse_warning` — Category: **Utility**
- **Header:** None
- **Body:**
  > Urgent notice from {{2}} for {{1}}: Policy {{3}} is currently in its grace period with {{4}} day(s) remaining before it lapses. Please settle your outstanding premium to keep your cover active. Reply STOP to opt out of WhatsApp alerts.
- **Parameters:**
  - `{{1}}`: Client full name
  - `{{2}}`: Scheme / Funeral Parlour name
  - `{{3}}`: Policy number
  - `{{4}}`: Days remaining in grace period (integer)

---

## 3. Webhook Configuration in Meta Developers Console

- **Callback URL:** `https://legacyadmin.co.za/webhooks/whatsapp/`
- **Verify Token:** exact value of `META_WA_VERIFY_TOKEN`
- **Subscribed Webhook Fields:** `messages` (covers both delivery `statuses` and inbound `messages`)

---

## 4. Testing with `curl`

### A. Verify Webhook GET Handshake
```bash
curl -i "https://legacyadmin.co.za/webhooks/whatsapp/?hub.mode=subscribe&hub.verify_token=YOUR_VERIFY_TOKEN&hub.challenge=123456"
# Expected: HTTP 200 with body: 123456
```

### B. Test Signed POST Status Update (`delivered`)
```bash
PAYLOAD='{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":{"statuses":[{"id":"wamid.TEST123","status":"delivered"}]}}]}]}'
SIG="sha256=$(printf '%s' "$PAYLOAD" | openssl dgst -sha256 -hmac "$META_WA_APP_SECRET" | awk '{print $2}')"

curl -i -X POST "https://legacyadmin.co.za/webhooks/whatsapp/" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: $SIG" \
  -d "$PAYLOAD"
# Expected: HTTP 200 {"status": "ok"}
```

### C. Test Signed POST Inbound `STOP` Opt-Out
```bash
PAYLOAD='{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":{"messages":[{"from":"27821234567","type":"text","text":{"body":"STOP"}}]}}]}]}'
SIG="sha256=$(printf '%s' "$PAYLOAD" | openssl dgst -sha256 -hmac "$META_WA_APP_SECRET" | awk '{print $2}')"

curl -i -X POST "https://legacyadmin.co.za/webhooks/whatsapp/" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: $SIG" \
  -d "$PAYLOAD"
```

---

## 5. Scheduled Reminders (cPanel Cron)

Preview first without sending:
```bash
python manage.py send_whatsapp_reminders --dry-run
```

Daily cron job (e.g. 08:30 SAST):
```cron
30 8 * * * /home1/legacybi/virtualenv/legacyadmin_app/3.12/bin/python /home1/legacybi/legacyadmin_app/manage.py send_whatsapp_reminders >> /home1/legacybi/legacyadmin_app/tmp/whatsapp_reminders.log 2>&1
```

Each policy is deduplicated by `(policy, template_name, billing_cycle='YYYY-MM')`, so running daily never sends the same reminder twice in the same billing month.
