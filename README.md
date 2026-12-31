[![HACS Default](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
![Installation Count](https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.zte_ng_router.total)

# ZTE NG Router – Home Assistant Custom Integration

This integration targets **recent ZTE NG router platforms** with a shared firmware and API structure.

### Supported models
- **ZTE G5TC** – 5G FWA / Indoor CPE  
- **ZTE G5TS** – 5G Indoor CPE (Wi-Fi 6)  
- **ZTE G5C**  
- **ZTE G5 Max**  
- **ZTE G5 Ultra**

<img width="241" height="340" alt="image" src="https://github.com/user-attachments/assets/5c20d64b-420c-4eb6-9755-0bcd7ee9628e" />
<img width="232" height="317" alt="image" src="https://github.com/user-attachments/assets/f106729c-4dea-4360-8d36-cc292df123d0" />

> ⚠️ Support depends on **firmware version and operator customizations**. On routers that allow only one session, enable **Pause polling (5 min)** before signing in to the router's web interface. See [Polling Groups](#polling-groups).

If you face any issue with this integration, consider contributing that information via an issue.

## Installation

Just click here to open HACS directly in your Homeassistant to install this custom integration.

[![HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rosenrot00&repository=ha-zte-ng-router&category=integration)

## Features

Feature availability depends on router model and firmware.

- Connection status and uptime  
- Access technology (4G / 5G / NR)  
- Radio signal metrics (RSRP, RSRQ, SINR, PCI, bands)  
- WAN / external IP information  
- Traffic counters and current throughput  
- Daily download/upload and lifetime packet error/drop counters
- Read-only monthly limit settings, warning threshold, exceeded status and traffic reset schedule
- RAM usage matching the router WebUI percentage (available memory, rounded to whole percent)
- Firmware update status, advertised version and download progress
- Manual firmware check and a separate update-start button
- GNSS latitude/longitude with fix status, source and the router's original fix time
- Optional WLAN/LAN client trackers with MAC/IP/hostname and presence history
- SMS inbox readout (count, unread, storage capacity + timestamp of the latest message)
- `zte_ng_router_sms_received` event for incoming SMS (see [Received SMS](#received-sms))
- [Delete a single SMS by ID](#delete-an-sms) from an automation or Developer Tools (UBUS only)
- SMS compose + send (via Home Assistant text field and button)  
- Device information (model, firmware, IMEI/ICCID where available)  
- Downloadable diagnostics with selected settings, login method, polling status, and firmware identity; no router URL or raw payloads
- Optional controls (e.g. reboot, mobile data on/off)

If a feature is missing, please open an issue to report it.

### Entity Names

Entity names use Home Assistant's standard translation system, with English and
German translations. Home Assistant adds the device name automatically. Existing
entity IDs, unique IDs, custom names and enable/disable choices are preserved.
Network client hostnames are not translated.

### Polling Groups

- **Fast** (default 5 seconds): download/upload rates, connected-since timestamp,
  CPU/RAM usage, daily download/upload, packet errors and packet drops.
- **Slow/full** (default 60 seconds): other sensors, including monthly traffic,
  data limit settings/status, reset schedule, firmware status/progress and GNSS.

Set both intervals independently during setup or later under **Configure**.
The fast interval accepts 2 to 3600 seconds and the slow interval accepts
5 to 3600 seconds. Changing one does not change the other. If a refresh is
still running when the same group's next interval starts, that poll is
skipped rather than queued.

The **Pause polling (5 min)** switch stops both timers. Turn it off to resume
early, or wait for polling to resume automatically. Both groups reuse the
existing session after a pause. If a browser login invalidated that session,
the integration may need to log in again and sign the browser out.

Daily and packet counters are already returned
by the fast traffic request; RAM adds `meminfo` to the existing CPU request.
These sensors therefore do not add HTTP requests to the fast polling cycle.
If the router denies access to CPU/RAM alone, the integration keeps the
traffic readings without logging in again.
Manual firmware actions request a full refresh without moving firmware metadata
into permanent fast polling.

### Network Client Tracking

1. In the integration's **Configure** dialog, enable **Track network clients (Wi-Fi and LAN)**.
2. After discovery, open **Settings > Devices & services > Entities**, filter by
   this integration and include disabled entities. Enable the trackers you want.
3. Add those `device_tracker` entities to a dashboard, an automation, or a person
   under **Settings > People**. New trackers are disabled by default; your later
   enable/disable choices are preserved.

Tracking is off by default and adds no requests while off. When enabled, client
lists are read during slow/full polling, not fast polling. UBUS routers exposing
`router_wireless_access_list` and `router_lan_access_list` are supported; no GoForm
client API is guessed. Both active WLAN and wired LAN clients are tracked, not
offline/DHCP lease lists. Guest/mesh/switch coverage depends on what the router reports.
The LAN call shares the client batch with WLAN pages and the final count check,
so it does not add another HTTP request to that slow-poll cycle.

Each tracker is identified by the router entry and normalized MAC, so changing
IP addresses or hostnames do not create duplicate entities. It exposes hostname,
IPv4, IPv6 (when supplied), raw `interface_type`, and UTC `last_seen`. No band/SSID
mapping is invented. `connection_type` is `wifi`, `lan`, or `wifi+lan` if a MAC
appears in both lists; `connection_types` also exposes these as a list. The same
MAC retains one tracker when switching connection type. Separate wired/wireless
MACs remain separate trackers, since their physical identity cannot be inferred.
IP addresses on disconnected trackers are last-known values.
MAC/IP/hostnames from the client list are not dumped into raw polling logs.

`home` means seen on this router's WLAN or LAN, not proof that a person is physically
home. A return is reported on the next successful poll. Absence is reported only
after the **Client absence grace period** (default 180 seconds, configurable
0-3600), starting with the first complete snapshot missing that client. With the
default slow interval, departure detection therefore takes roughly 3-4 minutes.
All pages and the final device counts must agree before absence is confirmed.
If one client list fails, sightings from the other remain usable, but missing
clients become unavailable instead of being reported away. Changing counts or
failure of both lists makes all trackers unavailable; unrelated sensors remain
usable. Polling pauses freeze the last state and reset the absence
grace period. Restarts restore existing tracker identities and enabled trackers'
last-seen metadata, but do not restore an assumed presence state. Offline clients
can remain unknown until the grace period has been confirmed after restart.

Phones using rotating private MAC addresses can appear as new clients. This is
read-only tracking: it never blocks, disconnects or changes any client/router.

### Firmware and GNSS

Firmware metadata and GNSS are read during normal full polling, not fast polling.
Reading firmware status does not search for updates or start downloads. Use
**Check Firmware Update** to ask the router to search; later polls show its result.
**Start Firmware Update** is available only when the reported state offers an
update or a downloaded package is ready. It rechecks that state before approving
the download or starting installation. Depending on firmware, approving a download
may also initiate installation and reboot the router, interrupting Internet access.
No firmware update is started automatically by this integration. These controls
use the UBUS methods defined by the router WebUI; unsupported APIs are not guessed.
Installation has not been live-tested, to avoid disrupting the connection.

GNSS coordinates can be a saved position rather than a current fix. Check
**GNSS Fix** and the `fix_time` attribute before treating them as current.
Coordinates are not included in raw polling debug logs. Daily traffic uses the
router's day boundary, not a separately calculated Home Assistant midnight reset.
Optional firmware/GNSS read failures do not prevent other sensors from updating.

### Data Limits

Normal full polling also reads `get_wwandst_monthlimit` and
`get_wwandst_clearday` in the existing monthly batch. Sensors show whether the
limit is enabled, its type and configured value, the warning percentage, exceeded
status, automatic counter reset and the monthly reset day (1-31).
Disabled limits retain their configured values. Missing/unsupported fields are
unknown, not assumed to be zero or off. These sensors never change settings.

**Data Limit Value** preserves the router's integer value with no statistics or
assumed byte/GB conversion. Its `value_unit` attribute is `s` for a connection-time
limit (as defined by the WebUI service) and `router_native` for a volume limit;
the volume unit has not been verified. The reset day is a monthly day number,
not a timestamp.

## Authentication

Leave **Router username** blank unless your router's web interface requires it.
For the Vodafone Italy G5 Max (MC7520, firmware B09), a user reported that
`User` is required alongside the web interface password ([issue #26](https://github.com/rosenrot00/ha-zte-ng-router/issues/26)).
The username is sent only with UBUS login. You can change or clear it under
**Configure**. Existing password-only setups need no changes.

The integration verifies the login during setup. If the router rejects the
stored credentials, polling pauses and Home Assistant asks you to sign in
again. Connection errors or ambiguous replies do not trigger reauthentication.

## Requirements

- Local network connectivity between Home Assistant and the router IP

## HTTP and HTTPS

Use the router URL with the protocol its firmware supports. HTTP continues to
work without an additional consent switch. HTTPS is already supported, and
**Verify TLS certificate** retains its existing behavior.

For a self-signed HTTPS certificate, optionally enter its **SHA-256 fingerprint**
in setup or the integration options. Verify that fingerprint through a trusted,
independent source before entering it. The field accepts 64 hexadecimal
characters, with optional colons and upper/lowercase letters.

A fingerprint takes precedence over **Verify TLS certificate** and checks the
exact server certificate instead of its CA chain. It applies to the login check,
reauthentication, UBUS, and GoForm. Pinned connections do not follow redirects;
use the router's direct HTTPS URL. A certificate change is refused until you
verify and update the fingerprint. No insecure retry or HTTP downgrade is made.

Leave the fingerprint empty to use the existing verification setting; clearing
it restores that setting. HTTP has no certificate, so clear any fingerprint when
switching to HTTP. Existing entries need no migration or changes.

## Received SMS

By default, the `Latest SMS` sensor shows the newest message timestamp and inbox
metadata, without sender numbers or message text. Existing automations that use
`latest_number`, `latest_text`, `recent_messages`, or the previous sensor state can
still work: enable **Restore the SMS preview in the Latest SMS sensor** in the
integration options to get the old behavior back.

Newly observed incoming messages trigger `zte_ng_router_sms_received`. The event
contains `entry_id`, `name`, `id`, and `date`. The first successful inbox read
after startup or reload establishes the baseline without triggering events. To
include `number` and `text`, enable **Include sender and text in received SMS
events**. This option is independent of the sensor preview:

```yaml
triggers:
  - trigger: event
    event_type: zte_ng_router_sms_received
actions:
  - action: notify.notify
    data:
      message: "SMS from {{ trigger.event.data.number }}: {{ trigger.event.data.text }}"
```

Opted-in content may be visible to other Home Assistant users and stored in the
recorder. To keep future event payloads out of the database, add
`zte_ng_router_sms_received` to
[the recorder's excluded event types](https://www.home-assistant.io/integrations/recorder/#event_types).
Disabling either option does not erase data already recorded.

## Delete an SMS

`zte_ng_router.delete_sms` permanently deletes **one** message on a router
that supports the UBUS SMS delete command. Nothing is deleted automatically.
In **Developer Tools > Actions**, select **ZTE NG Router: Delete SMS**, choose
the router and enter the message ID, not the sender's number. The `Latest SMS`
sensor shows the newest message's ID in its `latest_id` attribute.

For an automation triggered by `zte_ng_router_sms_received`, add the following
step **after** successfully processing or archiving the message. Both fields
come from the event even when private SMS content is disabled:

```yaml
- action: zte_ng_router.delete_sms
  data:
    entry_id: "{{ trigger.event.data.entry_id }}"
    id: "{{ trigger.event.data.id }}"
```

The action is available to administrators and automations. It accepts a single
positive decimal ID, not a list. GoForm is not supported. If the router does
not confirm deletion, check its inbox before retrying. Deleting from the router
does not remove events or history already recorded by Home Assistant.

## SMS encryption

Some firmware, including the G51F / MC7510 reported in [issue #8](https://github.com/rosenrot00/ha-zte-ng-router/issues/8),
requires AES-GCM encryption for SMS recipients and message bodies. The integration
automatically uses firmware/model identifiers from normal polling and the SMS
format actually returned by the router. AES-GCM fields are recognized only after
successful authenticated decryption; existing plain-field routers such as G5TC
retain their handling. The G51F / MC7510 model hint is based on the issue report
and has not been tested live on a G51F.

No manual router-model or encryption selection is needed. Existing installations
keep working without reconfiguration; old stored model selections are ignored.
If neither metadata nor inbox messages identify the SMS format (for example, an
unknown model with an empty inbox), sending is blocked with an explanatory error
rather than guessing or sending a test SMS. SMS reads remain batched. Failed
sends are not retried with a different encryption mode.

The SMS format on the Vodafone Italy MC7520 B09 has not been confirmed. The
MC7520 model number alone does not select an SMS format.
