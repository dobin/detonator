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
      polling_time_minutes: 15  # Optional; default is 5
```

### What to configure, where, and how to get it

| Key | Where to configure | What it is / how to get it |
|---|---|---|
| `tenant_id` | `data.edr_mde` in the profile | The Entra **Directory (tenant) ID** of the tenant that holds your MDE data. Get it in `https://entra.microsoft.com` → **Identity** → **Overview** → *Tenant ID*, or in the Azure portal → **Microsoft Entra ID** → **Properties**. |
| `client_id` | `data.edr_mde` in the profile | The **Application (client) ID** of the Entra App Registration Detonator uses to call Microsoft Graph. Get it in `https://entra.microsoft.com` → **App registrations** → your app → **Overview**. It identifies the app, so use the same value in every profile that uses that app registration. |
| `hostname` | `data.edr_mde` in the profile | The Windows hostname of the VM being detonated, as reported by MDE. Detonator uses it to match MDE alerts to the submission (it compares against `evidence.hostName` / `deviceDnsName` in the alert). This key is required. |
| `polling_time_minutes` | `data.edr_mde` in the profile | Optional. How long polling continues after agent cleanup (default: 5). See below. |
| Client secret | **Not** in the profile | The secret value from the App Registration's **Certificates & secrets**. Store it in the `MDE_AZURE_CLIENT_SECRET` environment variable; Detonator reads it from the process environment or a `.env` file in the repository root. To configure the latter, copy `.env.sample` to `.env` and set:<br>`MDE_AZURE_CLIENT_SECRET=your-client-secret` |

Values supplied through the process environment take precedence over `.env`. The secret is global (one value for the server), while `tenant_id`, `client_id`, and `hostname` are configured per profile. Detonator matches new MDE alerts to the configured hostname and resolves collected alerts after polling finishes.

Set `data.edr_mde.polling_time_minutes` to an integer from 0 to 5,256,000 to control how long MDE polling continues after agent cleanup (default: 5 minutes). For example, 15 allows more time for alerts to appear. For existing profiles, update the profile's data in the UI or API; changing `profiles_init.yaml` alone does not update profiles already in the database, because the migration skips existing profiles. The setting applies when a new submission starts.

Make sure that all components (Detonator Linux, VM etc.) have the correct time configured.


## Entra app configuration

1. In `https://entra.microsoft.com`, create an **App Registration** (single tenant is fine).
2. Under **API permissions**, add application permissions for `Microsoft Graph`:
   - `SecurityAlert.Read.All` and `SecurityAlert.ReadWrite.All`
   - `SecurityIncident.Read.All` and `SecurityIncident.ReadWrite.All` *(needed if you want Detonator to auto-close related incidents)*
   - `ThreatHunting.Read.All`

   After adding them, click **Grant admin consent** for the tenant so the application permissions are active.
3. Under **Certificates & secrets**, create a **client secret**; copy the secret **value** (not the secret ID) to `MDE_AZURE_CLIENT_SECRET` in the process environment or the repository-root `.env` file.
4. Copy the app’s **Application (client) ID** into `data.edr_mde.client_id` in each profile, and the tenant’s **Directory (tenant) ID** into `data.edr_mde.tenant_id`. Set `data.edr_mde.hostname` to the VM’s Windows hostname.

Detonator automatically requests the `https://graph.microsoft.com/.default` scope during client-credentials auth, so you don’t need to configure a scope per profile.

You can test it using `tools/mde_cloud_client_test.py <profile_name>` (make sure there are some alerts for that machine). 


## Detection window & polling lifecycle

- The alert activity window runs from submission creation to agent cleanup. During execution its end advances with the current time; after cleanup it stays fixed. Matching uses the alert's `firstActivityDateTime`.
- Polling continues for the configured post-cleanup duration, with a final poll at or after the deadline. This allows late-generated alerts with activity inside the window to be collected; it does not extend the activity window. The log shows the remaining time after cleanup, or `pending completion` before cleanup. Logged times are UTC.
- Once polling ends, Detonator attempts to resolve the collected alerts and their incidents.

Administrators can use **Re-poll MDE** on a completed submission after cloud polling finishes. It performs one query using the profile's current MDE configuration and the original activity window, adds any new matching alerts, and updates the verdict if alerts are found. It does not rerun the submission, restart the polling timer, or resolve alerts or incidents. Like automatic polling, it only matches alerts currently marked `new` in MDE.

In the UI you’ll see the submission’s badge flip to `polling` while the detection window is active. The submissions list now shows a compact Defender summary (alert count + most recent alert metadata) so you can triage at a glance; click “View Details” to see the full evidence block per alert.
