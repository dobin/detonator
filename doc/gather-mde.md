# Gather Microsoft Defender for Endpoint (MDE) logs

Profiles can optionally include an `edr_mde` block to let Detonator correlate alerts and incidents of
MDE. The configuration is a little bit tricky and may take some time.  

Example configuration:

```yaml
myfirstvm:
  connector: Live
  ...
  data:
    ...
    edr_mde:
      tenant_id: "00000000-0000-0000-0000-000000000000"
      client_id: "11111111-2222-3333-4444-555555555555"
      hostname: "DESKTOP-12356"
      device_id: "4234k4j2k3j4k23j4k2j43"
      polling_time_minutes: 15  # Optional; default is 5
```

Store the corresponding Azure client secret in `MDE_AZURE_CLIENT_SECRET`. Detonator reads this from either the process environment or a `.env` file in the repository root. To configure the latter, copy `.env.sample` to `.env` and set:

```dotenv
MDE_AZURE_CLIENT_SECRET=your-client-secret
```

Values supplied through the process environment take precedence over `.env`. Detonator matches new MDE alerts to the configured hostname and resolves collected alerts after polling finishes.

Set `data.edr_mde.polling_time_minutes` to an integer from 0 to 5,256,000 to control how long MDE polling continues after agent cleanup (default: 5 minutes). For example, 15 allows more time for alerts to appear. For existing profiles, update the profile's data in the UI or API; changing `profiles_init.yaml` alone does not update profiles already in the database, because the migration skips existing profiles. The setting applies when a new submission starts.

Make sure that all components (Detonator Linux, VM etc.) have the correct time configured.


## Entra app configuration

1. In `https://entra.microsoft.com`, create an **App Registration** (single tenant is fine).  
2. Under **API permissions**, add application permissions for `Microsoft Graph`:  
   - `SecurityAlert.Read.All` and `SecurityAlert.ReadWrite.All`  
   - `SecurityIncident.Read.All` and `SecurityIncident.ReadWrite.All` *(needed if you want Detonator to auto-close related incidents)*  
   - `ThreatHunting.Read.All`
3. Under **Certificates & secrets**, create a **client secret**; copy the value to `MDE_AZURE_CLIENT_SECRET` in the process environment or the repository-root `.env` file.  
4. Use the app’s **Application (client) ID**, tenant ID in each profile’s `mde` block as shown above, and export `MDE_AZURE_CLIENT_SECRET`. Detonator automatically requests the `https://api.security.microsoft.com/.default` scope, so you don’t need to configure it per profile.

You can test it using `tools/mde_log_test.py` (make sure there are some alerts for that machine). 


## Detection window & polling lifecycle

- The alert activity window runs from submission creation to agent cleanup. During execution its end advances with the current time; after cleanup it stays fixed. Matching uses the alert's `firstActivityDateTime`.
- Polling continues for the configured post-cleanup duration, with a final poll at or after the deadline. This allows late-generated alerts with activity inside the window to be collected; it does not extend the activity window. The log shows the remaining time after cleanup, or `pending completion` before cleanup. Logged times are UTC.
- Once polling ends, Detonator attempts to resolve the collected alerts and their incidents.

Administrators can use **Re-poll MDE** on a completed submission after cloud polling finishes. It performs one query using the profile's current MDE configuration and the original activity window, adds any new matching alerts, and updates the verdict if alerts are found. It does not rerun the submission, restart the polling timer, or resolve alerts or incidents. Like automatic polling, it only matches alerts currently marked `new` in MDE.

In the UI you’ll see the submission’s badge flip to `polling` while the detection window is active. The submissions list now shows a compact Defender summary (alert count + most recent alert metadata) so you can triage at a glance; click “View Details” to see the full evidence block per alert.
